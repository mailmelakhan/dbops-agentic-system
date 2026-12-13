#!/usr/bin/env bash
# Shared helpers for the pipeline scripts (sourced, never run). Needs the AWS CLI and jq.
set -euo pipefail

DBOPS_APP_STACK=${DBOPS_APP_STACK:-DbOpsApp}

# load_outputs: read DbOpsApp's stack outputs once into OUTPUTS_JSON ({"Key": "Value", ...}).
load_outputs() {
  OUTPUTS_JSON=$(aws cloudformation describe-stacks --stack-name "$DBOPS_APP_STACK" --output json \
    | jq -c '[.Stacks[0].Outputs[]? | {(.OutputKey): .OutputValue}] | add // {}')
}

# output KEY: print one output; fail naming it when DbOpsApp doesn't have it. Use as `var=$(output Key)`.
output() {
  local value
  value=$(jq -r --arg k "$1" '.[$k] // empty' <<<"$OUTPUTS_JSON")
  if [[ -z $value ]]; then
    echo "$DBOPS_APP_STACK has no output $1" >&2
    return 1
  fi
  printf '%s\n' "$value"
}

# camel SERVICE: frontend -> Frontend, agent-api -> AgentApi (the DbOpsApp output prefix).
camel() {
  case $1 in
    frontend) echo Frontend ;;
    agent-api) echo AgentApi ;;
    executor) echo Executor ;;
    health-analytics) echo HealthAnalytics ;;
    *) echo "unknown service $1" >&2; return 1 ;;
  esac
}

# stop_and_wait CLUSTER TASK: stop a task and wait until ECS reports it STOPPED (STOP_TIMEOUT_SECONDS, default 300).
stop_and_wait() {
  local cluster=$1 task=$2 status
  aws ecs stop-task --cluster "$cluster" --task "$task" --reason "dbops pipeline: timed out" --output json >/dev/null
  local deadline=$((SECONDS + ${STOP_TIMEOUT_SECONDS:-300}))
  while :; do
    status=$(aws ecs describe-tasks --cluster "$cluster" --tasks "$task" --output json \
      | jq -r '.tasks[0].lastStatus // "MISSING"')
    if [[ $status == STOPPED || $status == MISSING ]]; then
      echo "$task is $status" >&2
      return 0
    fi
    if ((SECONDS >= deadline)); then
      echo "$task did not stop within ${STOP_TIMEOUT_SECONDS:-300}s (last status $status); stop it by hand" \
        "before retrying the stage" >&2
      return 1
    fi
    sleep "${POLL_SECONDS:-10}"
  done
}

# run_task_and_wait CLUSTER TASK_DEF CONTAINER SECURITY_GROUP SUBNETS_CSV [OVERRIDES_JSON]
# Runs a one-off Fargate task in the given subnets (no public IP), waits until it stops and returns the
# container's exit code; returns 1 when another task of the same family is running, the task never started, it
# timed out (TASK_TIMEOUT_SECONDS, default 1800; then it is stopped) or the container has no exit code.
run_task_and_wait() {
  local cluster=$1 task_def=$2 container=$3 sg=$4 subnets=$5 overrides=${6:-}
  local network out task failures desc status code running family
  # Fix I5: never two at once (a retried stage while the first task still runs); dbops-migrate also takes a
  # Postgres advisory lock, this check keeps a second task from even starting.
  family=${task_def##*/}
  family=${family%%:*}
  running=$(aws ecs list-tasks --cluster "$cluster" --family "$family" --desired-status RUNNING --output json \
    | jq -r '.taskArns[]?')
  if [[ -n $running ]]; then
    echo "another $family task is still running: $running. Wait for it to stop (or stop it) and retry." >&2
    return 1
  fi
  network=$(jq -cn --arg sg "$sg" --arg subnets "$subnets" \
    '{awsvpcConfiguration: {subnets: ($subnets | split(",")), securityGroups: [$sg], assignPublicIp: "DISABLED"}}')
  local args=(ecs run-task --cluster "$cluster" --launch-type FARGATE --task-definition "$task_def"
    --network-configuration "$network" --started-by dbops-pipeline --output json)
  if [[ -n $overrides ]]; then
    args+=(--overrides "$overrides")
  fi
  out=$(aws "${args[@]}")
  task=$(jq -r '.tasks[0].taskArn // empty' <<<"$out")
  if [[ -z $task ]]; then
    failures=$(jq -r '[.failures[]? | "\(.reason // "") \(.detail // "")"] | join("; ")' <<<"$out")
    echo "run-task started no $container task: ${failures:-no reason given}" >&2
    return 1
  fi
  echo "started $task ($task_def)"

  local deadline=$((SECONDS + ${TASK_TIMEOUT_SECONDS:-1800}))
  while :; do
    desc=$(aws ecs describe-tasks --cluster "$cluster" --tasks "$task" --output json)
    status=$(jq -r '.tasks[0].lastStatus // "MISSING"' <<<"$desc")
    if [[ $status == STOPPED ]]; then
      break
    fi
    if [[ $status == MISSING ]]; then
      echo "task $task disappeared" >&2
      return 1
    fi
    if ((SECONDS >= deadline)); then
      echo "timed out waiting for $task to stop (last status $status); stopping it" >&2
      stop_and_wait "$cluster" "$task"
      return 1
    fi
    sleep "${POLL_SECONDS:-10}"
  done

  code=$(jq -r --arg c "$container" '.tasks[0].containers[]? | select(.name == $c) | .exitCode // empty' <<<"$desc")
  if [[ -z $code ]]; then
    echo "$container has no exit code; task stopped: $(jq -r '.tasks[0].stoppedReason // ""' <<<"$desc");" \
      "container: $(jq -r --arg c "$container" '.tasks[0].containers[]? | select(.name == $c) | .reason // ""' \
      <<<"$desc")" >&2
    return 1
  fi
  echo "$container exited with $code"
  return "$code"
}
