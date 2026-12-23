#!/usr/bin/env bash
# Run from the production checkout, via bash with the verified origin/main SHA.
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
running=$(docker inspect --format '{{.Image}}' quant-system)
if [[ "$target" == "$old" && "$(docker inspect --format '{{.State.Health.Status}}' quant-system)" == healthy ]] &&
    [[ "$(docker exec quant-system printenv DEPLOYMENT_COMMIT)" == "$DEPLOYMENT_COMMIT" ]]; then
    echo "Already healthy at $DEPLOYMENT_COMMIT"
    exit 0
fi
image=quant-system-quant-system
docker tag "$running" "$image:rollback-${old:0:7}"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
snapshot="$HOME/backups/pre-$stamp-${old:0:7}.db"
git show "$target:scripts/backup_ledger.py" | python3 - --target "$snapshot"
docker compose config --quiet
# Build directly from immutable Git content, leaving the running container and mounted config unchanged.
git archive "$target" | docker build --build-arg DEPLOYMENT_COMMIT="$DEPLOYMENT_COMMIT" -t "$image:$DEPLOYMENT_COMMIT" -
# Rehearse the additive migration without a network, credentials, or access to the live DB.
docker run --rm -i --network none -v "$snapshot:/snapshot.db:ro" --entrypoint /app/.venv/bin/python "$image:$DEPLOYMENT_COMMIT" - <<'PYTHON'
import sqlite3, shutil, pathlib
from quant_system.api.server import create_app
pathlib.Path("data_store").mkdir(exist_ok=True)
path="data_store/ledger.db"
shutil.copyfile("/snapshot.db",path)
def positions():
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        return db.execute("SELECT position_id,status,quantity,current_stop_price FROM positions ORDER BY position_id").fetchall()
before=positions()
create_app(enable_scheduler=False)
assert before==positions()
assert pathlib.Path("web/dist/index.html").is_file()
print("Offline migration verified",len(before))
PYTHON
git fetch -q origin main
[[ "$(git rev-parse FETCH_HEAD)" == "$target" && -z "$(git status --porcelain)" ]]
git merge --ff-only "$target"
docker tag "$image:$DEPLOYMENT_COMMIT" "$image:latest"
# T02: Stop claiming new scans and wait for in-flight scans (or explicitly register INTERRUPTED) before container switch.
# Protection monitoring (ops.watch) stays independent and uninterrupted.
docker exec quant-system /app/.venv/bin/qsys release-drain --action start --wait-seconds 45 --reason "RELEASE_${DEPLOYMENT_COMMIT}" || true
if docker compose up -d --no-deps --no-build --wait --wait-timeout 150 quant-system quant-worker &&
   [[ "$(docker exec quant-system printenv DEPLOYMENT_COMMIT)" == "$DEPLOYMENT_COMMIT" ]] &&
   [[ "$(docker exec quant-worker printenv DEPLOYMENT_COMMIT)" == "$DEPLOYMENT_COMMIT" ]] &&
   curl -fsS http://127.0.0.1:8000/api/health; then
    docker exec quant-system /app/.venv/bin/qsys release-drain --action clear >/dev/null || true
    # P0-1: Trigger non-blocking zero-order post-drain recovery so newly deployed version backfills
    # any missing/degraded/old-config windows immediately after lifting drain!
    docker exec -d quant-worker /app/.venv/bin/qsys release-drain --action recover || true
    echo "Healthy at $DEPLOYMENT_COMMIT (quant-system + quant-worker)"
else
    echo "Health check failed. Reverting application. Retaining all ledger writes." >&2
    docker tag "$running" "$image:latest"
    git reset --keep "$old"
    docker compose up -d --no-deps --no-build --wait --wait-timeout 150 quant-system quant-worker
    docker exec quant-system /app/.venv/bin/qsys release-drain --action clear >/dev/null || true
    exit 1
fi
