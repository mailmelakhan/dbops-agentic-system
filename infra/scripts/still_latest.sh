#!/usr/bin/env bash
# StillLatest stage (deployment design §6.1): fail unless this run's commit is still the head of main, so approving
# an older queued run never deploys stale code. Usage: still_latest.sh <commit-sha>
set -euo pipefail

REPO_URL=https://github.com/mailmelakhan/dbops-agentic-system
sha=${1:?usage: still_latest.sh <commit-sha>}

head=$(git ls-remote "$REPO_URL" refs/heads/main | awk '$2 == "refs/heads/main" { print $1 }')
if [[ -z $head ]]; then
  echo "could not read the head of main from $REPO_URL" >&2
  exit 1
fi
if [[ $head != "$sha" ]]; then
  echo "superseded by $head (this run is $sha); the newer run comes up for approval next" >&2
  exit 1
fi
echo "still latest: $sha is the head of main"
