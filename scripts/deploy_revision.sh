#!/usr/bin/env bash
# The same immutable revision is released by CI and by an operator using their SSH config.
set -euo pipefail
revision=${1:-$(git rev-parse HEAD)}
[[ "$revision" =~ ^[a-f0-9]{40}$ ]]
target=${DEPLOY_TARGET:-quant-cloud}
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 "$target" "bash -se -- $revision" <<'REMOTE'
set -euo pipefail
cd ~/quant-system
git fetch -q origin main
[[ "$(git rev-parse FETCH_HEAD)" == "$1" ]]
git show "$1:scripts/release.sh" | bash -s -- "$1"
REMOTE
