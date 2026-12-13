#!/usr/bin/env bash
# Migrate stage: run dbops-migrate (the revision this run registered, from DbOpsApp's outputs) as a one-off Fargate
# task in the app subnets, wait for it to stop and exit with the container's exit code. A non-zero or missing exit
# code fails the stage, so no service rolls onto an unmigrated database.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

load_outputs
cluster=$(output ClusterName)
task_def=$(output MigrateTaskDefinitionArn)
sg=$(output MigrateSecurityGroupId)
subnets=$(output AppSubnetIds)

run_task_and_wait "$cluster" "$task_def" migrate "$sg" "$subnets"
