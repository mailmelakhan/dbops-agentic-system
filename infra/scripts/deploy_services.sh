#!/usr/bin/env bash
# DeployServices stage (ruling R6): move each service to exactly the revision and desired count in DbOpsApp's
# outputs (what this run registered), one at a time, the executor last. After each wait, the service's PRIMARY
# deployment must be that revision with rollout COMPLETED: services-stable also succeeds after a circuit-breaker
# rollback, on the old revision.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

load_outputs
cluster=$(output ClusterName)

for svc in frontend agent-api health-analytics executor; do
  key=$(camel "$svc")
  name=$(output "${key}ServiceName")
  task_def=$(output "${key}TaskDefinitionArn")
  count=$(output "${key}DesiredCount")
  echo "deploying $name: $task_def, $count task(s)"
  aws ecs update-service --cluster "$cluster" --service "$name" --task-definition "$task_def" \
    --desired-count "$count" --output json >/dev/null
  aws ecs wait services-stable --cluster "$cluster" --services "$name"
  primary=$(aws ecs describe-services --cluster "$cluster" --services "$name" --output json \
    | jq -r '.services[0].deployments[]? | select(.status == "PRIMARY") | "\(.taskDefinition) \(.rolloutState // "")"')
  if [[ $primary != "$task_def COMPLETED" ]]; then
    echo "$name did not reach $task_def (primary deployment: ${primary:-none});" \
      "the deployment circuit breaker probably rolled it back. See the service's events." >&2
    exit 1
  fi
  echo "$name is stable on $task_def"
done
