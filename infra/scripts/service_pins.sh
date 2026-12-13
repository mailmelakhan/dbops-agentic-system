#!/usr/bin/env bash
# Ruling R6 (+ fix C1): the -c context DbOpsApp needs, from the services as they run now.
#   all four services ACTIVE          -> serviceTaskDefinitionArns={"frontend": "<arn>", ...} (current revisions)
#                                        serviceDesiredCounts={"frontend": <n>, ...}         (current counts)
#   none exists (missing or INACTIVE) -> bootstrap=true (first deploy: services are created with 0 tasks)
#   anything else                     -> fail; bootstrap is never passed against existing services
# --require-pins (RePin, ruling R7) fails instead of choosing bootstrap.
# Usage: service_pins.sh [--require-pins]                  prints one context assignment per line
#        service_pins.sh [--require-pins] -- CMD [ARGS...] runs CMD ARGS -c <assignment> ... (only on success)
set -euo pipefail

CLUSTER=${DBOPS_CLUSTER:-dbops}
SERVICES=(frontend agent-api executor health-analytics)
require_pins=false
if [[ ${1:-} == --require-pins ]]; then
  require_pins=true
  shift
fi
command=()
if [[ ${1:-} == -- ]]; then
  shift
  command=("$@")
fi

err=$(mktemp)
trap 'rm -f "$err"' EXIT
if ! described=$(aws ecs describe-services --cluster "$CLUSTER" --services "${SERVICES[@]}" --output json 2>"$err");
then
  if grep -q ClusterNotFoundException "$err"; then
    described='{"services": [], "failures": []}'
  else
    cat "$err" >&2
    echo "service_pins: could not describe the services in cluster $CLUSTER" >&2
    exit 1
  fi
fi

active=0
report=()
for svc in "${SERVICES[@]}"; do
  status=$(jq -r --arg s "$svc" '[.services[]? | select(.serviceName == $s) | .status][0] // "MISSING"' <<<"$described")
  report+=("$svc=$status")
  if [[ $status == ACTIVE ]]; then
    active=$((active + 1))
  elif [[ $status != MISSING && $status != INACTIVE ]]; then
    active=-99  # DRAINING and the like: neither running nor gone
  fi
done
echo "services in $CLUSTER: ${report[*]}" >&2

context=()
if ((active == ${#SERVICES[@]})); then
  active_services='[.services[] | select(.status == "ACTIVE")]'
  pins=$(jq -c "$active_services | map({(.serviceName): .taskDefinition}) | add" <<<"$described")
  counts=$(jq -c "$active_services | map({(.serviceName): .desiredCount}) | add" <<<"$described")
  echo "pinning the running revisions $pins at their current counts $counts" >&2
  context=("serviceTaskDefinitionArns=$pins" "serviceDesiredCounts=$counts")
elif ((active == 0)); then
  if [[ $require_pins == true ]]; then
    echo "no DB Ops service exists in $CLUSTER, so there is nothing to pin" >&2
    exit 1
  fi
  echo "no DB Ops service exists yet: first deploy, services are created with 0 tasks" >&2
  context=("bootstrap=true")
else
  echo "refusing to deploy: some DB Ops services exist and some don't (${report[*]})." \
    "bootstrap=true is only for a cluster with none of them, and pins need all four." \
    "Fix the cluster by hand (recreate or delete the odd ones), then retry the stage." >&2
  exit 1
fi

if ((${#command[@]} == 0)); then
  printf '%s\n' "${context[@]}"
  exit 0
fi
args=()
for assignment in "${context[@]}"; do
  args+=(-c "$assignment")
done
rm -f "$err"
trap - EXIT
exec "${command[@]}" "${args[@]}"
