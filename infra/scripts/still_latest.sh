#!/usr/bin/env bash
# StillLatest stage (deployment design §6.1, fix I4): fail unless this run is still the newest. Repo-agnostic: it
# asks CodePipeline, not GitHub. Every push to main starts an execution (QUEUED mode queues it behind Approve), so
# an execution that started after this one means a newer commit; approving an old run never deploys stale code.
# Usage: PIPELINE_EXECUTION_ID=<#{codepipeline.PipelineExecutionId}> still_latest.sh <commit-sha>
set -euo pipefail

sha=${1:?usage: still_latest.sh <commit-sha>}
execution=${PIPELINE_EXECUTION_ID:?PIPELINE_EXECUTION_ID is required}
pipeline=${PIPELINE_NAME:-dbops}

executions=$(aws codepipeline list-pipeline-executions --pipeline-name "$pipeline" --max-items 100 --output json)
# Seconds since the epoch, fractions kept (two pushes can start in the same second). The CLI prints UTC times.
verdict=$(jq -c --arg id "$execution" '
  def ts: .startTime as $t
    | ($t | sub("\\.[0-9]+"; "") | sub("(\\+00:00|Z)$"; "Z") | fromdateiso8601)
      + ("0." + (($t | capture("\\.(?<f>[0-9]+)").f) // "0") | tonumber);
  def rev: [.sourceRevisions[]? | .revisionId][0] // "";
  [.pipelineExecutionSummaries[] | {id: .pipelineExecutionId, t: ts, rev: rev}] as $all
  | ([$all[] | select(.id == $id)][0]) as $mine
  | if $mine == null then {found: false}
    else {found: true, rev: $mine.rev,
          newer: ([$all[] | select(.t > $mine.t and .id != $id)] | sort_by(.t) | reverse)}
    end' <<<"$executions")

if [[ $(jq -r .found <<<"$verdict") != true ]]; then
  echo "execution $execution is not among the latest executions of pipeline $pipeline" >&2
  exit 1
fi
newest=$(jq -r '.newer[0] // empty | "\(.rev) (execution \(.id))"' <<<"$verdict")
if [[ -n $newest ]]; then
  echo "superseded by $newest; this run is $sha. The newer run comes up for approval next." >&2
  exit 1
fi
mine=$(jq -r .rev <<<"$verdict")
if [[ $mine != "$sha" ]]; then
  echo "execution $execution is for revision ${mine:-unknown}, not $sha" >&2
  exit 1
fi
echo "still latest: $sha (execution $execution) is the newest run of $pipeline"
