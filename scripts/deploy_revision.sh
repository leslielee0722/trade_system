#!/usr/bin/env bash
# The same immutable revision is released by CI and by an operator using their SSH config.
# F29 / T43: Operator SSH deploys MUST verify GitHub Actions `Backend Pytest & Frontend Build`
# succeeded for `$revision` before touching production, preventing CI-failing commits from deploying.
set -euo pipefail
revision=${1:-$(git rev-parse HEAD)}
[[ "$revision" =~ ^[a-f0-9]{40}$ ]]
target=${DEPLOY_TARGET:-quant-cloud}
repo=${GITHUB_REPOSITORY:-leslielee0722/trade_system}

if [[ "${GITHUB_ACTIONS:-false}" != "true" ]]; then
    if [[ -n "${ALLOW_UNVERIFIED_DEPLOY_REASON:-}" ]]; then
        echo "WARNING: Deploying $revision with explicit emergency CI override: $ALLOW_UNVERIFIED_DEPLOY_REASON" >&2
    else
        python3 - "$repo" "$revision" <<'PY'
import json, sys, urllib.request

repo, sha = sys.argv[1], sys.argv[2]
url = f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs"
req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "yc-trading-deploy-gate"})
data = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
runs = [r for r in data.get("check_runs", []) if r.get("name") == "Backend Pytest & Frontend Build"]
if not runs:
    sys.stderr.write(f"ABORT: No 'Backend Pytest & Frontend Build' GitHub CI check-run found for {sha[:12]}.\n")
    sys.exit(1)
latest = sorted(runs, key=lambda r: int(r.get("id") or 0))[-1]
if latest.get("status") != "completed" or latest.get("conclusion") != "success":
    sys.stderr.write(
        f"ABORT: GitHub CI 'Backend Pytest & Frontend Build' for {sha[:12]} is "
        f"status={latest.get('status')} conclusion={latest.get('conclusion')} ({latest.get('html_url')}).\n"
    )
    sys.exit(1)
print(f"Verified GitHub CI green for {sha[:12]}: {latest.get('html_url')}")
PY
    fi
fi

ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 "$target" "bash -se -- $revision" <<'REMOTE'
set -euo pipefail
cd ~/quant-system
git fetch -q origin main
[[ "$(git rev-parse FETCH_HEAD)" == "$1" ]]
git show "$1:scripts/release.sh" | bash -s -- "$1"
REMOTE
