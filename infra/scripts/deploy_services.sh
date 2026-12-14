#!/usr/bin/env bash
# DeployServices stage (ruling R6): move each service to exactly the revision and desired count in DbOpsApp's
# outputs (what this run registered), one at a time, the executor last. After each wait, the service's PRIMARY
# deployment must be that revision with rollout COMPLETED: services-stable also succeeds after a circuit-breaker
# rollback, on the old revision. ECS marks a healthy rollout COMPLETED a little after services-stable returns, so an
# IN_PROGRESS rollout is polled (ROLLOUT_TIMEOUT_SECONDS, default 300) until it completes or fails.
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
  deadline=$((SECONDS + ${ROLLOUT_TIMEOUT_SECONDS:-300}))
  while :; do
    desc=$(aws ecs describe-services --cluster "$cluster" --services "$name" --output json)
    primary=$(jq -r '.services[0].deployments[]? | select(.status == "PRIMARY")
      | "\(.taskDefinition) \(.rolloutState // "")"' <<<"$desc")
    if [[ $primary != "$task_def IN_PROGRESS" ]] || ((SECONDS >= deadline)); then
      break
    fi
    sleep "${POLL_SECONDS:-15}"
  done
  if [[ $primary != "$task_def COMPLETED" ]]; then
    echo "$name did not reach $task_def (primary deployment: ${primary:-none})." >&2
    if [[ $primary == "$task_def IN_PROGRESS" ]]; then
      echo "The rollout was still in progress after ${ROLLOUT_TIMEOUT_SECONDS:-300}s." >&2
    else
      echo "The deployment failed or the circuit breaker rolled it back." >&2
    fi
    echo "Recent service events:" >&2
    jq -r '.services[0].events[:10][]? | "  \(.createdAt // "") \(.message)"' <<<"$desc" >&2
    exit 1
  fi
  echo "$name is stable on $task_def"
done
