#!/usr/bin/env bash
# The same immutable revision is released by CI and by an operator using their SSH config.
# F29 / F32 / T43: Operator SSH deploys MUST verify GitHub Actions `Backend Pytest & Frontend Build`
# succeeded for `$revision` before touching production, and record workflow entrypoint + CI run provenance.
set -euo pipefail
revision=${1:-$(git rev-parse HEAD)}
[[ "$revision" =~ ^[a-f0-9]{40}$ ]]
target=${DEPLOY_TARGET:-quant-cloud}
repo=${GITHUB_REPOSITORY:-leslielee0722/trade_system}
caller_host=$(hostname -s 2>/dev/null | tr -cd 'a-zA-Z0-9._-' || echo "unknown")

if [[ "${GITHUB_ACTIONS:-false}" == "true" ]]; then
    release_entrypoint="github_actions_cd"
    ci_run_id="${GITHUB_RUN_ID:-actions}"
    ci_run_url="https://github.com/${repo}/actions/runs/${GITHUB_RUN_ID:-0}"
else
    release_entrypoint="deploy_revision_ssh"
    if [[ -n "${ALLOW_UNVERIFIED_DEPLOY_REASON:-}" ]]; then
        echo "WARNING: Deploying $revision with explicit emergency CI override: $ALLOW_UNVERIFIED_DEPLOY_REASON" >&2
        ci_run_id="EMERGENCY_OVERRIDE"
        ci_run_url="override:${ALLOW_UNVERIFIED_DEPLOY_REASON// /_}"
    else
        ci_json=$(curl -fsSL --retry 2 -H "Accept: application/vnd.github+json" -H "User-Agent: yc-trading-deploy-gate" \
            "https://api.github.com/repos/${repo}/commits/${revision}/check-runs")
        ci_meta=$(CI_JSON="$ci_json" python3 - "$revision" <<'PY'
import json, os, sys

sha = sys.argv[1]
data = json.loads(os.environ["CI_JSON"])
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
print(f"{latest.get('id')}|{latest.get('html_url')}")
PY
)
        ci_run_id="${ci_meta%%|*}"
        ci_run_url="${ci_meta#*|}"
        echo "Verified GitHub CI green for ${revision:0:12}: ${ci_run_url} (check_run_id=${ci_run_id})"
    fi
fi

ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 "$target" \
    "bash -se -- '$revision' '$release_entrypoint' '$caller_host' '$ci_run_id' '$ci_run_url'" <<'REMOTE'
set -euo pipefail
cd ~/quant-system
git fetch -q origin main
[[ "$(git rev-parse FETCH_HEAD)" == "$1" ]]
export RELEASE_ENTRYPOINT="$2"
export RELEASE_CALLER_HOST="$3"
export RELEASE_CI_CHECK_ID="$4"
export RELEASE_CI_CHECK_URL="$5"
git show "$1:scripts/release.sh" | bash -s -- "$1"
REMOTE
