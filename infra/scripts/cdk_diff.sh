#!/usr/bin/env bash
# Build stage (fix I3): diff the synthesized app (cdk.out) against each stack's deployed template, fetched with the
# Build project's own read-only rights (cloudformation:GetTemplate on the five stacks). No CDK bootstrap role is
# assumed before approval. A stack that doesn't exist yet is diffed against an empty template.
# Run in infra/ after `cdk synth`. Usage: cdk_diff.sh <output-file>
set -euo pipefail

out=${1:?usage: cdk_diff.sh <output-file>}
STACKS=(DbOpsEcr DbOpsData DbOpsAuth DbOpsApp DbOpsPipeline)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
: >"$out"

for stack in "${STACKS[@]}"; do
  template="$tmp/$stack.json"
  echo "== $stack" >>"$out"
  if ! aws cloudformation get-template --stack-name "$stack" --template-stage Original --query TemplateBody \
    --output json >"$template" 2>"$tmp/err"; then
    if grep -q "does not exist" "$tmp/err"; then
      echo '{}' >"$template"
      echo "(not deployed yet)" >>"$out"
    else
      cat "$tmp/err" >&2
      echo "cdk_diff: could not read the deployed template of $stack" >&2
      exit 1
    fi
  fi
  # --exclusively: a fixed template fits one stack, and without it cdk also selects the stack's dependencies.
  if ! cdk diff --app cdk.out --template "$template" --exclusively "$stack" >"$tmp/diff" 2>&1; then
    cat "$tmp/diff" >&2
    echo "cdk_diff: cdk diff failed for $stack" >&2
    exit 1
  fi
  cat "$tmp/diff" >>"$out"
done
