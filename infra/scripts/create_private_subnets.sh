#!/usr/bin/env bash
# Adds DB Ops' private subnets to an existing VPC that has only public subnets:
#   - 2 app subnets (ECS tasks) in 2 AZs, routed 0.0.0.0/0 through one new NAT gateway (in a public subnet);
#   - 2 DB subnets (DB Ops' Postgres) in the same AZs, with no internet route.
# Free CIDR blocks are picked inside the VPC's CIDR. Without --apply it only prints the plan.
#
# Usage: AWS_PROFILE=<profile> infra/scripts/create_private_subnets.sh <vpc-id> [--apply]
# Cost: the NAT gateway is about $32/month plus $0.045/GB processed; the subnets and route tables are free.
set -euo pipefail

VPC=${1:?usage: create_private_subnets.sh <vpc-id> [--apply]}
APPLY=${2:-}
REGION=${AWS_REGION:-us-east-2}
aws_() { aws --region "$REGION" --output json "$@"; }

echo "account: $(aws_ sts get-caller-identity --query Account --output text), region: $REGION, vpc: $VPC" >&2

vpc_cidrs=$(aws_ ec2 describe-vpcs --vpc-ids "$VPC" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlockState.State=='associated'].CidrBlock")
subnets=$(aws_ ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC")
tables=$(aws_ ec2 describe-route-tables --filters "Name=vpc-id,Values=$VPC")

plan=$(python3 - "$vpc_cidrs" "$subnets" "$tables" <<'EOF'
import ipaddress, json, sys
vpc_cidrs = [ipaddress.ip_network(c) for c in json.loads(sys.argv[1])]
subnets = json.loads(sys.argv[2])["Subnets"]
tables = json.loads(sys.argv[3])["RouteTables"]

main = next((t for t in tables if any(a.get("Main") for a in t.get("Associations", []))), None)
table_of = {a["SubnetId"]: t for t in tables for a in t.get("Associations", []) if a.get("SubnetId")}
def igw(t):
    return t and any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and str(r.get("GatewayId", "")).startswith("igw-")
                     for r in t.get("Routes", []))
public = [s for s in subnets if igw(table_of.get(s["SubnetId"], main))]
if not public:
    sys.exit("no public subnet (0.0.0.0/0 -> igw-...) in this VPC: attach an internet gateway first")

azs = []
for s in sorted(public, key=lambda s: s["AvailabilityZone"]):
    if s["AvailabilityZone"] not in azs:
        azs.append(s["AvailabilityZone"])
if len(azs) < 2:
    sys.exit(f"public subnets cover only {azs}; DB Ops needs 2 availability zones")
azs = azs[:2]

used = [ipaddress.ip_network(s["CidrBlock"]) for s in subnets]
picked = []
for prefix in (24, 25, 26, 27):
    picked = []
    for vpc in vpc_cidrs:
        for cand in vpc.subnets(new_prefix=prefix) if vpc.prefixlen <= prefix else []:
            if not any(cand.overlaps(u) for u in used + picked):
                picked.append(cand)
            if len(picked) == 4:
                break
        if len(picked) == 4:
            break
    if len(picked) == 4:
        break
if len(picked) < 4:
    sys.exit(f"no room for 4 more subnets in {[str(c) for c in vpc_cidrs]}: add a secondary CIDR to the VPC")

nat_subnet = next(s["SubnetId"] for s in public if s["AvailabilityZone"] == azs[0])
print(json.dumps({"azs": azs, "nat_subnet": nat_subnet,
                  "app": [[azs[0], str(picked[0])], [azs[1], str(picked[1])]],
                  "db": [[azs[0], str(picked[2])], [azs[1], str(picked[3])]],
                  "public": [s["SubnetId"] for s in public]}))
EOF
)

echo "public subnets found in $VPC: $(jq -r '.public | join(", ")' <<<"$plan")" >&2
echo "plan:" >&2
jq -r '"  NAT gateway in \(.nat_subnet) (\(.azs[0]))",
       (.app[] | "  app subnet \(.[1]) in \(.[0]), 0.0.0.0/0 -> NAT"),
       (.db[]  | "  db subnet  \(.[1]) in \(.[0]), no internet route")' <<<"$plan" >&2

if [[ $APPLY != --apply ]]; then
  echo "dry run: nothing created. Re-run with --apply to create these." >&2
  exit 0
fi

tag() { echo "ResourceType=$1,Tags=[{Key=Name,Value=$2},{Key=dbops:purpose,Value=dbops-network}]"; }

mk_subnet() {  # az cidr name
  aws_ ec2 create-subnet --vpc-id "$VPC" --availability-zone "$1" --cidr-block "$2" \
    --tag-specifications "$(tag subnet "$3")" --query Subnet.SubnetId --output text
}

app_ids=() db_ids=()
while read -r az cidr; do
  app_ids+=("$(mk_subnet "$az" "$cidr" "dbops-app-${az: -1}")")
done < <(jq -r '.app[] | "\(.[0]) \(.[1])"' <<<"$plan")
while read -r az cidr; do
  db_ids+=("$(mk_subnet "$az" "$cidr" "dbops-db-${az: -1}")")
done < <(jq -r '.db[] | "\(.[0]) \(.[1])"' <<<"$plan")
echo "created app subnets: ${app_ids[*]}; db subnets: ${db_ids[*]}" >&2

eip=$(aws_ ec2 allocate-address --domain vpc --tag-specifications "$(tag elastic-ip dbops-nat)" \
  --query AllocationId --output text)
nat=$(aws_ ec2 create-nat-gateway --subnet-id "$(jq -r .nat_subnet <<<"$plan")" --allocation-id "$eip" \
  --tag-specifications "$(tag natgateway dbops-nat)" --query NatGateway.NatGatewayId --output text)
echo "waiting for NAT gateway $nat to become available (1-3 minutes)..." >&2
aws_ ec2 wait nat-gateway-available --nat-gateway-ids "$nat"

app_rt=$(aws_ ec2 create-route-table --vpc-id "$VPC" --tag-specifications "$(tag route-table dbops-app)" \
  --query RouteTable.RouteTableId --output text)
aws_ ec2 create-route --route-table-id "$app_rt" --destination-cidr-block 0.0.0.0/0 --nat-gateway-id "$nat" >/dev/null
for s in "${app_ids[@]}"; do aws_ ec2 associate-route-table --route-table-id "$app_rt" --subnet-id "$s" >/dev/null; done

db_rt=$(aws_ ec2 create-route-table --vpc-id "$VPC" --tag-specifications "$(tag route-table dbops-db)" \
  --query RouteTable.RouteTableId --output text)
for s in "${db_ids[@]}"; do aws_ ec2 associate-route-table --route-table-id "$db_rt" --subnet-id "$s" >/dev/null; done

echo "done. Put these in infra/cdk.context.json:" >&2
jq -n --argjson pub "$(jq .public <<<"$plan")" --arg a1 "${app_ids[0]}" --arg a2 "${app_ids[1]}" \
  --arg d1 "${db_ids[0]}" --arg d2 "${db_ids[1]}" \
  '{publicSubnetIds: $pub, appSubnetIds: [$a1, $a2], dbSubnetIds: [$d1, $d2]}'
