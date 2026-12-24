#!/usr/bin/env bash
# Run from the production checkout, via bash with the verified origin/main SHA.
# F29 / F32 / T43: Dual-service (`quant-system` + `quant-worker`) identity verification,
# drain-then-stop-then-clear ordering (eliminates DRAIN_ACTIVE startup race), workflow provenance audit,
# and dual-service + ledger + protection rollback verification.
set -euo pipefail
umask 077
exec 9>"$HOME/.quant-release.lock"
flock -w 900 9
target=${1:?expected Git commit}
[[ "$target" =~ ^[a-f0-9]{40}$ ]]
release_entrypoint=${RELEASE_ENTRYPOINT:-manual_host_cli}
caller_host=${RELEASE_CALLER_HOST:-$(hostname -s 2>/dev/null || echo "host")}
ci_check_id=${RELEASE_CI_CHECK_ID:-unrecorded}
ci_check_url=${RELEASE_CI_CHECK_URL:-unrecorded}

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
mkdir -p "$HOME/backups" "$HOME/backups/releases"
snapshot="$HOME/backups/pre-$stamp-${old:0:7}.db"
git show "$target:scripts/backup_ledger.py" | python3 - --target "$snapshot"
docker compose config --quiet

# Record pre-existing unfinished market scan gaps from $snapshot so release gate blocks ANY new regression
# while not misinterpreting pre-existing upstream market calendar/refresh waits as container rollout failure.
preexisting_gaps=$(python3 - "$snapshot" <<'PY'
import json, sqlite3, sys
snap_path = sys.argv[1]
gaps = []
with sqlite3.connect(f"file:{snap_path}?mode=ro", uri=True) as db:
    tbls = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "scan_jobs" in tbls:
        rows = db.execute(
            """
            SELECT market, target_close_date, status, is_complete_coverage, end_reason
            FROM (
                SELECT market, target_close_date, status, is_complete_coverage, end_reason,
                       ROW_NUMBER() OVER (PARTITION BY market ORDER BY target_close_date DESC, updated_at DESC) AS rn
                FROM scan_jobs
            ) WHERE rn = 1
            """
        ).fetchall()
        for m, dt, st, comp, er in rows:
            if str(st).upper() != "COMPLETED" or not int(comp or 0):
                gaps.append(f"{m}:{dt}")
print(json.dumps(sorted(set(gaps))))
PY
)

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

# T02 / F32: Drain active scan jobs on the running worker, stop old worker, then CLEAR drain BEFORE
# starting the new worker so `startup_recovery` NEVER races against an active release drain!
drain_container=""
if [[ -n "$worker_running" ]]; then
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

# Stop old worker after drain completes, then clear drain flag in ledger.db prior to launching new worker
docker compose stop -t 20 quant-worker >/dev/null 2>&1 || true
docker run --rm --network none \
    -u "$(id -u):$(id -g)" \
    -v "$PWD/data_store:/app/data_store" \
    -v "$PWD/config:/app/config:ro" \
    --entrypoint /app/.venv/bin/qsys \
    "$image:$DEPLOYMENT_COMMIT" release-drain --action clear >/dev/null

git merge --ff-only "$target"
docker tag "$image:$DEPLOYMENT_COMMIT" "$image:latest"

verify_dual_services() {
    local expected_commit="$1"
    local exp_ident="$2"
    local allowed_gaps_json="$3"
    local attempt=0

    while (( attempt < 60 )); do
        attempt=$((attempt + 1))
        local web_st
        web_st=$(docker inspect --format '{{.State.Health.Status}}' quant-system 2>/dev/null || echo "starting")
        if [[ "$web_st" == "healthy" ]] &&
           [[ "$(docker exec quant-system printenv DEPLOYMENT_COMMIT 2>/dev/null || true)" == "$expected_commit" ]] &&
           [[ "$(docker exec quant-worker printenv DEPLOYMENT_COMMIT 2>/dev/null || true)" == "$expected_commit" ]] &&
           curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1; then

            local web_id worker_id
            web_id=$(docker exec quant-system /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))')
            worker_id=$(docker exec quant-worker /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))')
            if [[ "$web_id" != "$exp_ident" || "$worker_id" != "$exp_ident" ]]; then
                echo "Config identity mismatch across image/web/worker: image=$exp_ident web=$web_id worker=$worker_id" >&2
                return 1
            fi

            local worker_eval
            if worker_eval=$(docker exec -i quant-worker /app/.venv/bin/python - "$expected_commit" "$allowed_gaps_json" <<'PY'
import json, pathlib, sys
from quant_system.core.config import load_config
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.worker import read_worker_heartbeat

exp_commit = sys.argv[1]
allowed_gaps = set(json.loads(sys.argv[2]))
cfg = load_config("config/default.yaml")
ld = PortfolioLedger(pathlib.Path(cfg.system.data_dir) / "ledger.db", cfg)
hb = read_worker_heartbeat(
    ld,
    expected_config_hash=cfg.config_hash(),
    expected_commit=exp_commit,
    expected_markets=cfg.enabled_markets_list(),
)
if not hb.get("present") or not hb.get("axes", {}).get("process_running"):
    sys.exit(2)  # Still starting
lj = hb.get("latest_jobs") or {}
sr = lj.get("startup_recovery")
pr = lj.get("protect")
if not sr or sr.get("deployment_commit") != exp_commit or not pr or pr.get("deployment_commit") != exp_commit:
    sys.exit(2)  # Wait for initial startup_recovery & protect runs on new commit

sr_rec_st = str((sr.get("detail") or {}).get("recovery_status") or "")
if sr_rec_st == "DRAIN_ACTIVE":
    sys.stderr.write("FATAL: startup_recovery hit DRAIN_ACTIVE race during release!\n")
    sys.exit(1)
if hb.get("failed_critical_jobs") or hb.get("timed_out_lease_jobs") or pr.get("status") != "COMPLETED":
    sys.stderr.write(f"FATAL: Worker critical job failure: {hb.get('health_reason')}\n")
    sys.exit(1)

if not hb.get("healthy"):
    # Allow ONLY pre-existing market scan gaps already recorded in pre-release snapshot
    deg_jobs = set(hb.get("degraded_critical_jobs") or [])
    if not deg_jobs.issubset({"startup_recovery", "live_scan"}):
        sys.stderr.write(f"FATAL: Non-scan critical degradation: {hb.get('health_reason')}\n")
        sys.exit(1)
    cur_gaps = {":".join(g.split(":")[:2]) for g in (hb.get("scan_gap_markets") or [])}
    new_gaps = cur_gaps - allowed_gaps
    if new_gaps or not cur_gaps:
        sys.stderr.write(f"FATAL: Unexpected new worker degradation: reason={hb.get('health_reason')} new_gaps={sorted(new_gaps)}\n")
        sys.exit(1)

print(json.dumps({
    "healthy": hb.get("healthy"),
    "health_grade": hb.get("health_grade"),
    "health_reason": hb.get("health_reason"),
    "axes": hb.get("axes"),
    "startup_recovery_status": sr.get("status"),
    "startup_recovery_detail": sr.get("detail"),
    "ws_authenticated": bool((hb.get("ws_monitor") or {}).get("authenticated")),
}, ensure_ascii=False))
PY
            ); then
                [[ -n "${worker_eval// /}" ]] || {
                    echo "FATAL: Empty worker_eval output from quant-worker health check" >&2
                    return 1
                }
                WORKER_RELEASE_SUMMARY="$worker_eval"
                return 0
            else
                local rc=$?
                if [[ "$rc" -eq 1 ]]; then
                    return 1
                fi
            fi
        fi
        sleep 2
    done
    echo "Timed out waiting for dual services (quant-system + quant-worker) verification." >&2
    return 1
}

WORKER_RELEASE_SUMMARY="{}"
if docker compose up -d --no-deps --no-build quant-system quant-worker &&
   verify_dual_services "$DEPLOYMENT_COMMIT" "$expected_ident" "$preexisting_gaps"; then
    audit_line=$(python3 - "$stamp" "$target" "$old" "$release_entrypoint" "$caller_host" "$ci_check_id" "$ci_check_url" "$snapshot" "$expected_ident" "$preexisting_gaps" "$WORKER_RELEASE_SUMMARY" <<'PY'
import json, sys
stamp, commit, prev, entry, host, ci_id, ci_url, snap, ident_s, gaps_s, wh_s = sys.argv[1:12]
print(json.dumps({
    "released_at_utc": stamp,
    "commit": commit,
    "previous_commit": prev,
    "release_entrypoint": entry,
    "caller_host": host,
    "ci_check_run_id": ci_id,
    "ci_check_url": ci_url,
    "snapshot": snap,
    "config_identity": json.loads(ident_s),
    "preexisting_scan_gaps": json.loads(gaps_s),
    "worker_health_at_release": json.loads(wh_s) if wh_s.strip() else {},
}, ensure_ascii=False))
PY
)
    printf '%s\n' "$audit_line" >> "$HOME/backups/releases/release_audit.jsonl"
    echo "Verified release at $DEPLOYMENT_COMMIT (entrypoint=$release_entrypoint, worker=$WORKER_RELEASE_SUMMARY)"
else
    echo "Health or identity check failed. Reverting quant-system + quant-worker and verifying ledger & protection." >&2
    docker compose stop -t 15 quant-worker >/dev/null 2>&1 || true
    if [[ -n "$web_running" ]]; then
        docker tag "$web_running" "$image:latest"
    fi
    git reset --keep "$old"
    docker compose up -d --no-deps --no-build quant-system quant-worker
    docker exec quant-system /app/.venv/bin/qsys release-drain --action clear >/dev/null 2>&1 || true
    for _ in $(seq 1 30); do
        [[ "$(docker inspect --format '{{.State.Health.Status}}' quant-system 2>/dev/null || true)" == "healthy" ]] && break
        sleep 2
    done
    [[ "$(docker inspect --format '{{.State.Health.Status}}' quant-system)" == "healthy" ]]
    [[ "$(docker inspect --format '{{.State.Running}}' quant-worker)" == "true" ]]
    docker exec quant-system /app/.venv/bin/python -c '
import sqlite3
with sqlite3.connect("/app/data_store/ledger.db") as db:
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
print("Rollback ledger integrity_check=ok")
' >&2
    exit 1
fi
