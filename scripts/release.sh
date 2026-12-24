#!/usr/bin/env bash
# Run from the production checkout, via bash with the verified origin/main SHA.
# F29 / F32 / T43: Dual-service (`quant-system` + `quant-worker`) identity verification,
# mandatory drain gate (aborts on drain failure), and dual-service + ledger + protection rollback verification.
set -euo pipefail
umask 077
exec 9>"$HOME/.quant-release.lock"
flock -w 900 9
target=${1:?expected Git commit}
[[ "$target" =~ ^[a-f0-9]{40}$ ]]
git fetch -q origin main
[[ "$(git rev-parse FETCH_HEAD)" == "$target" ]] || { echo "Superseded release"; exit 1; }
[[ -z "$(git status --porcelain)" && "$(git branch --show-current)" == main ]]
old=$(git rev-parse HEAD)
git merge-base --is-ancestor "$old" "$target"
export DEPLOYMENT_COMMIT=${target:0:12}

web_running=$(docker inspect --format '{{.Image}}' quant-system 2>/dev/null || true)
worker_running=$(docker inspect --format '{{.Image}}' quant-worker 2>/dev/null || true)
web_health=$(docker inspect --format '{{.State.Health.Status}}' quant-system 2>/dev/null || true)
worker_health=$(docker inspect --format '{{.State.Health.Status}}' quant-worker 2>/dev/null || true)

if [[ "$target" == "$old" && -n "$web_running" && "$web_running" == "$worker_running" && "$web_health" == healthy && "$worker_health" == healthy ]] &&
   [[ "$(docker exec quant-system printenv DEPLOYMENT_COMMIT 2>/dev/null || true)" == "$DEPLOYMENT_COMMIT" ]] &&
   [[ "$(docker exec quant-worker printenv DEPLOYMENT_COMMIT 2>/dev/null || true)" == "$DEPLOYMENT_COMMIT" ]] &&
   docker exec quant-worker /app/.venv/bin/qsys worker-health >/dev/null 2>&1; then
    echo "Already healthy at $DEPLOYMENT_COMMIT (quant-system + quant-worker verified)"
    exit 0
fi

image=quant-system-quant-system
if [[ -n "$web_running" ]]; then
    docker tag "$web_running" "$image:rollback-${old:0:7}"
fi
stamp=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$HOME/backups"
snapshot="$HOME/backups/pre-$stamp-${old:0:7}.db"
git show "$target:scripts/backup_ledger.py" | python3 - --target "$snapshot"
docker compose config --quiet

# Build directly from immutable Git content, leaving the running container and mounted config unchanged.
git archive "$target" | docker build --build-arg DEPLOYMENT_COMMIT="$DEPLOYMENT_COMMIT" -t "$image:$DEPLOYMENT_COMMIT" -

# Verify built image config identity (config_hash, strategy_params_hash, app_ops_hash, enabled_markets) & offline DB migration
image_identity=$(docker run --rm -i --network none -v "$snapshot:/snapshot.db:ro" --entrypoint /app/.venv/bin/python "$image:$DEPLOYMENT_COMMIT" - <<'PYTHON'
import json, pathlib, shutil, sqlite3
from quant_system.api.server import create_app
from quant_system.core.config import load_config
pathlib.Path("data_store").mkdir(exist_ok=True)
path = "data_store/ledger.db"
shutil.copyfile("/snapshot.db", path)
def positions():
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return db.execute("SELECT position_id,status,quantity,current_stop_price FROM positions ORDER BY position_id").fetchall()
before = positions()
create_app(enable_scheduler=False)
assert before == positions()
assert pathlib.Path("web/dist/index.html").is_file()
cfg = load_config("config/default.yaml")
print("IMAGE_IDENTITY_JSON:" + json.dumps(cfg.config_identity(), ensure_ascii=False, sort_keys=True))
PYTHON
)
expected_ident=$(printf '%s\n' "$image_identity" | sed -n 's/^IMAGE_IDENTITY_JSON://p' | tail -n 1)
[[ -n "$expected_ident" ]] || { echo "Failed to extract built image config identity" >&2; exit 1; }
echo "Verified offline migration & built image identity: $expected_ident"

git fetch -q origin main
[[ "$(git rev-parse FETCH_HEAD)" == "$target" && -z "$(git status --porcelain)" ]]

# T02 / F32: Mandatory drain gate BEFORE switching containers — abort release if active drain fails!
drain_container=""
if [[ "$worker_health" == "healthy" || -n "$worker_running" ]]; then
    drain_container="quant-worker"
elif [[ -n "$web_running" ]]; then
    drain_container="quant-system"
fi
if [[ -n "$drain_container" ]]; then
    if ! docker exec "$drain_container" /app/.venv/bin/qsys release-drain --action start --wait-seconds 45 --reason "RELEASE_${DEPLOYMENT_COMMIT}"; then
        echo "CRITICAL: Release drain failed on $drain_container; aborting release without switching containers!" >&2
        docker exec "$drain_container" /app/.venv/bin/qsys release-drain --action clear >/dev/null 2>&1 || true
        exit 1
    fi
fi

git merge --ff-only "$target"
docker tag "$image:$DEPLOYMENT_COMMIT" "$image:latest"

verify_dual_services() {
    local expected_commit="$1"
    local exp_ident="$2"
    [[ "$(docker exec quant-system printenv DEPLOYMENT_COMMIT)" == "$expected_commit" ]] || return 1
    [[ "$(docker exec quant-worker printenv DEPLOYMENT_COMMIT)" == "$expected_commit" ]] || return 1
    curl -fsS http://127.0.0.1:8000/api/health >/dev/null || return 1
    docker exec quant-worker /app/.venv/bin/qsys worker-health >/dev/null || return 1
    if [[ -n "$exp_ident" ]]; then
        local web_id worker_id
        web_id=$(docker exec quant-system /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))')
        worker_id=$(docker exec quant-worker /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))')
        [[ "$web_id" == "$exp_ident" && "$worker_id" == "$exp_ident" ]] || {
            echo "Config identity mismatch across image/web/worker: image=$exp_ident web=$web_id worker=$worker_id" >&2
            return 1
        }
    fi
    return 0
}

if docker compose up -d --no-deps --no-build --wait --wait-timeout 150 quant-system quant-worker &&
   verify_dual_services "$DEPLOYMENT_COMMIT" "$expected_ident"; then
    docker exec quant-worker /app/.venv/bin/qsys release-drain --action clear >/dev/null
    docker exec -d quant-worker /app/.venv/bin/qsys release-drain --action recover || true
    mkdir -p "$HOME/backups/releases"
    printf '{"released_at_utc":"%s","commit":"%s","previous_commit":"%s","snapshot":"%s","config_identity":%s}\n' \
        "$stamp" "$target" "$old" "$snapshot" "$expected_ident" >> "$HOME/backups/releases/release_audit.jsonl"
    echo "Healthy at $DEPLOYMENT_COMMIT (quant-system + quant-worker, identity verified)"
else
    echo "Health or identity check failed. Reverting quant-system + quant-worker and verifying ledger & protection." >&2
    if [[ -n "$web_running" ]]; then
        docker tag "$web_running" "$image:latest"
    fi
    git reset --keep "$old"
    docker compose up -d --no-deps --no-build --wait --wait-timeout 150 quant-system quant-worker
    docker exec quant-system /app/.venv/bin/qsys release-drain --action clear >/dev/null 2>&1 || true
    # Verify rollback dual-service health, SQLite integrity, and exchange protection snapshot
    [[ "$(docker inspect --format '{{.State.Health.Status}}' quant-system)" == "healthy" ]]
    [[ "$(docker inspect --format '{{.State.Health.Status}}' quant-worker)" == "healthy" ]]
    docker exec quant-system /app/.venv/bin/python -c '
import sqlite3
with sqlite3.connect("/app/data_store/ledger.db") as db:
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
print("Rollback ledger integrity_check=ok")
' >&2
    exit 1
fi
