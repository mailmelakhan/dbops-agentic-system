#!/usr/bin/env bash
# Ruling R6: print the -c context DbOpsApp needs, from the services as they run now.
#   all four services ACTIVE          -> serviceTaskDefinitionArns={"frontend": "<arn>", ...} (their current revisions)
#   none exists (missing or INACTIVE) -> bootstrap=true (first deploy: services are created with 0 tasks)
#   anything else                     -> fail; bootstrap is never passed against existing services
# --require-pins (RePin, ruling R7) fails instead of printing bootstrap=true.
# Usage: PIN_CONTEXT=$(scripts/service_pins.sh [--require-pins]); cdk ... -c "$PIN_CONTEXT"
set -euo pipefail

CLUSTER=${DBOPS_CLUSTER:-dbops}
SERVICES=(frontend agent-api executor health-analytics)
require_pins=false
if [[ ${1:-} == --require-pins ]]; then
  require_pins=true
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

if ((active == ${#SERVICES[@]})); then
  pins=$(jq -c '[.services[] | select(.status == "ACTIVE") | {(.serviceName): .taskDefinition}] | add' <<<"$described")
  echo "pinning the running revisions: $pins" >&2
  echo "serviceTaskDefinitionArns=$pins"
elif ((active == 0)); then
  if [[ $require_pins == true ]]; then
    echo "no DB Ops service exists in $CLUSTER, so there is nothing to pin" >&2
    exit 1
  fi
  echo "no DB Ops service exists yet: first deploy, services are created with 0 tasks" >&2
  echo "bootstrap=true"
else
  echo "refusing to deploy: some DB Ops services exist and some don't (${report[*]})." \
    "bootstrap=true is only for a cluster with none of them, and pins need all four." \
    "Fix the cluster by hand (recreate or delete the odd ones), then retry the stage." >&2
  exit 1
fi
