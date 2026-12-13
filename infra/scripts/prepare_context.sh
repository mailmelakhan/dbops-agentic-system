#!/usr/bin/env bash
# Run in infra/ before any pipeline `cdk` command. The operator's context values (vpcId, subnets, certificateArn,
# lbDnsName, domainName, ...) come from the committed infra/cdk.context.json, which also caches the VPC lookup.
# The per-run keys are removed from it: the pipeline passes imageTag and either serviceTaskDefinitionArns plus
# serviceDesiredCounts or bootstrap=true itself (ruling R6), and a stale pin map in the file would win over bootstrap.
set -euo pipefail

file=cdk.context.json
if [[ ! -f $file ]]; then
  echo "infra/$file is missing: commit it with the operator's context values (see cdk.context.example.json);" \
    "the pipeline reads vpcId, subnets, certificateArn and the rest from it" >&2
  exit 1
fi
tmp=$(mktemp)
jq 'del(.imageTag, .serviceTaskDefinitionArns, .serviceDesiredCounts, .bootstrap, .skipNetworkChecks)' "$file" >"$tmp"
mv "$tmp" "$file"
echo "using infra/$file: $(jq -r 'keys | map(select(startswith("vpc-provider:") | not)) | join(", ")' "$file")" >&2
