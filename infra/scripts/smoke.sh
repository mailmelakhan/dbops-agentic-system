#!/usr/bin/env bash
# Smoke stage (deployment design §6):
#  1. a one-off dbops-smoke task in the app subnets probes http://<task ip>:8000/healthz for every running task of
#     agent-api, executor and health-analytics. Service Connect names (http://<name>:8000) only resolve inside ECS
#     services, never in a one-off task, so the task IPs come from ECS;
#  2. https://$DBOPS_PUBLIC_HOST/ must answer 302 to https://$COGNITO_HOST/ (skipped, with a log line, while no
#     certificate is configured).
# Any failure, or an unexpected error, publishes to $OPS_TOPIC_ARN (dbops-ops-alerts) and exits non-zero.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

: "${OPS_TOPIC_ARN:?OPS_TOPIC_ARN is required}"
alerted=false

alert() {
  local message="DB Ops pipeline smoke test failed for commit ${COMMIT_SHA:-unknown}:"$'\n'"$1"
  echo "$message" >&2
  alerted=true
  aws sns publish --topic-arn "$OPS_TOPIC_ARN" --subject "DB Ops smoke test failed" --message "$message" \
    --output json >/dev/null || echo "could not publish the alert to $OPS_TOPIC_ARN" >&2
}

on_exit() {
  local rc=$?
  if ((rc != 0)) && [[ $alerted == false ]]; then
    alert "smoke.sh stopped unexpectedly (exit $rc); see the CodeBuild log of the Smoke stage"
  fi
  exit "$rc"
}
trap on_exit EXIT

failures=()

load_outputs
cluster=$(output ClusterName)
task_def=$(output SmokeTaskDefinitionArn)
sg=$(output SmokeSecurityGroupId)
subnets=$(output AppSubnetIds)

urls=()
for svc in agent-api executor health-analytics; do
  name=$(output "$(camel "$svc")ServiceName")
  arns=$(aws ecs list-tasks --cluster "$cluster" --service-name "$name" --desired-status RUNNING --output json \
    | jq -r '.taskArns[]?')
  if [[ -z $arns ]]; then
    failures+=("$svc: no running tasks")
    continue
  fi
  # shellcheck disable=SC2086  # one argument per task ARN
  ips=$(aws ecs describe-tasks --cluster "$cluster" --tasks $arns --output json \
    | jq -r '.tasks[].attachments[]? | .details[]? | select(.name == "privateIPv4Address") | .value')
  if [[ -z $ips ]]; then
    failures+=("$svc: running tasks have no private IP")
    continue
  fi
  for ip in $ips; do
    urls+=("$svc=http://$ip:8000/healthz")
  done
done

if ((${#urls[@]} > 0)); then
  echo "probing: ${urls[*]}"
  overrides=$(jq -cn --arg urls "${urls[*]}" \
    '{containerOverrides: [{name: "smoke", environment: [{name: "SMOKE_URLS", value: $urls}]}]}')
  set +e
  (set -e; run_task_and_wait "$cluster" "$task_def" smoke "$sg" "$subnets" "$overrides")
  rc=$?
  set -e
  if ((rc != 0)); then
    failures+=("a /healthz probe failed (exit $rc); see the dbops-smoke task's log for which")
  fi
fi

if [[ -z ${DBOPS_PUBLIC_HOST:-} ]]; then
  echo "no certificate configured: skipping the load balancer check (port 80 only answers 503 Not ready)"
else
  : "${COGNITO_HOST:?COGNITO_HOST is required}"
  # -k only for the self-signed step's certificate (DBOPS_SELF_SIGNED=true); with domainName, TLS is verified
  insecure=()
  if [[ ${DBOPS_SELF_SIGNED:-false} == true ]]; then
    insecure=(-k)
  fi
  result=$(curl ${insecure[@]+"${insecure[@]}"} -s -o /dev/null --max-time 20 -w '%{http_code} %{redirect_url}' \
    "https://$DBOPS_PUBLIC_HOST/") \
    || result="curl failed ($?)"
  code=${result%% *}
  location=${result#* }
  if [[ $code == 302 && $location == "https://$COGNITO_HOST/"* ]]; then
    echo "https://$DBOPS_PUBLIC_HOST/ redirects to Cognito"
  else
    failures+=("https://$DBOPS_PUBLIC_HOST/ answered '$result'; expected a 302 to https://$COGNITO_HOST/")
  fi
fi

if ((${#failures[@]} > 0)); then
  alert "$(printf -- '- %s\n' "${failures[@]}")"
  exit 1
fi
echo "smoke test passed"
