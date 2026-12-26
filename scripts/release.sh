#!/usr/bin/env bash
# Run from the production checkout, via bash with the verified origin/main SHA.
# F29 / F32 / F34 / T32 / T40 / T43:
# - Independent pre-release verification of commit, config_identity, fresh heartbeat & account protection
#   (`protection_effective == True` whenever OKX is configured/reconciled, NEVER exempted by scan gaps).
# - Pre-existing scan gap exemptions restricted strictly to exact `MARKET:TARGET_CLOSE_DATE:END_REASON` triplets.
# - Unified rollback recovery across post-stop drain-clear failure, container switch failure & health gate failure,
#   verifying rolled-back commit, config_identity, drain cleared, fresh heartbeat, first protection round,
#   SQLite integrity_check, and zero order/intent delta.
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
old_commit=${old:0:12}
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

old_ident=""
if [[ -n "$web_running" ]]; then
    old_ident=$(docker exec quant-system /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))' 2>/dev/null || true)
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

# F34: Record exact pre-existing `MARKET:TARGET_CLOSE_DATE:END_REASON` scan gap triplets AND pre-release order/intent counts
snapshot_meta=$(python3 - "$snapshot" <<'PY'
import json, sqlite3, sys
snap_path = sys.argv[1]
gaps = []
o_cnt = 0
i_cnt = 0
with sqlite3.connect(f"file:{snap_path}?mode=ro", uri=True) as db:
    tbls = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "oms_orders" in tbls:
        o_cnt = int(db.execute("SELECT COUNT(*) FROM oms_orders").fetchone()[0])
    if "strategy_intents" in tbls:
        i_cnt = int(db.execute("SELECT COUNT(*) FROM strategy_intents").fetchone()[0])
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
            st_up = str(st or "").upper()
            if st_up != "COMPLETED" or not int(comp or 0):
                reason = str(er or st_up or "INCOMPLETE").strip()
                if m and dt and reason:
                    gaps.append(f"{m}:{dt}:{reason}")
print(json.dumps({"gaps": sorted(set(gaps)), "pre_counts": [o_cnt, i_cnt]}))
PY
)
preexisting_gaps=$(SNAPSHOT_META="$snapshot_meta" python3 -c 'import json, os; print(json.dumps(json.loads(os.environ["SNAPSHOT_META"])["gaps"]))')
pre_counts_json=$(SNAPSHOT_META="$snapshot_meta" python3 -c 'import json, os; print(json.dumps(json.loads(os.environ["SNAPSHOT_META"])["pre_counts"]))')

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

rollback_and_verify_previous_worker() {
    local failure_stage="$1"
    echo "CRITICAL ($failure_stage): Reverting quant-system + quant-worker to $old_commit and verifying commit, first protection round, SQLite integrity & zero order delta." >&2
    docker compose stop -t 15 quant-worker >/dev/null 2>&1 || true
    if [[ -n "$web_running" ]]; then
        docker tag "$web_running" "$image:latest"
    fi
    git reset --keep "$old"
    if [[ -n "$web_running" ]]; then
        docker run --rm --network none \
            -u "$(id -u):$(id -g)" \
            -v "$PWD/data_store:/app/data_store" \
            -v "$PWD/config:/app/config:ro" \
            --entrypoint /app/.venv/bin/qsys \
            "$image:latest" release-drain --action clear >/dev/null 2>&1 || true
    fi
    DEPLOYMENT_COMMIT="$old_commit" docker compose up -d --no-deps --no-build quant-system quant-worker
    docker exec quant-system /app/.venv/bin/qsys release-drain --action clear >/dev/null 2>&1 || true

    if [[ -n "${manual_before:-}" ]]; then
        local rb_manual
        if ! rb_manual=$(manual_snapshot) || [[ "$manual_before" != "$rb_manual" ]]; then
            echo "FATAL ROLLBACK: Manual OKX ledger changed or could not be verified." >&2
            exit 1
        fi
    fi
    local rb_attempt=0
    local rb_verified=0
    while (( rb_attempt < 45 )); do
        rb_attempt=$((rb_attempt + 1))
        local rb_web_st
        rb_web_st=$(docker inspect --format '{{.State.Health.Status}}' quant-system 2>/dev/null || echo "starting")
        if [[ "$rb_web_st" == "healthy" ]] &&
           [[ "$(docker inspect --format '{{.State.Running}}' quant-worker 2>/dev/null || echo false)" == "true" ]] &&
           [[ "$(docker exec quant-system printenv DEPLOYMENT_COMMIT 2>/dev/null || true)" == "$old_commit" ]] &&
           [[ "$(docker exec quant-worker printenv DEPLOYMENT_COMMIT 2>/dev/null || true)" == "$old_commit" ]] &&
           curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1; then

            if [[ -n "$old_ident" ]]; then
                local rb_web_id rb_worker_id
                rb_web_id=$(docker exec quant-system /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))')
                rb_worker_id=$(docker exec quant-worker /app/.venv/bin/python -c 'import json; from quant_system.core.config import load_config; print(json.dumps(load_config().config_identity(), ensure_ascii=False, sort_keys=True))')
                if [[ "$rb_web_id" != "$old_ident" || "$rb_worker_id" != "$old_ident" ]]; then
                    echo "FATAL ROLLBACK: Restored config_identity mismatch!" >&2
                    exit 1
                fi
            fi

            local rb_eval
            if rb_eval=$(docker exec -i quant-worker /app/.venv/bin/python - "$old_commit" "$pre_counts_json" <<'PY'
import json, os, pathlib, sqlite3, sys
from quant_system.core.config import load_config
from quant_system.execution.okx_adapter import EnvSecretStore
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.worker import read_worker_heartbeat

exp_old_commit = sys.argv[1]
pre_o, pre_i = json.loads(sys.argv[2])
cfg = load_config("config/default.yaml")
d_dir = pathlib.Path(cfg.system.data_dir)
db_path = d_dir / "ledger.db"
with sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True) as db:
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "ledger.db integrity_check failed"
    cur_o = int(db.execute("SELECT COUNT(*) FROM oms_orders").fetchone()[0])
    cur_i = int(db.execute("SELECT COUNT(*) FROM strategy_intents").fetchone()[0])
shadow_path = d_dir / "shadow_ledger.db"
if shadow_path.exists():
    with sqlite3.connect(f"file:{shadow_path.resolve()}?mode=ro", uri=True) as sdb:
        assert sdb.execute("PRAGMA integrity_check").fetchone() == ("ok",), "shadow_ledger.db integrity_check failed"
if (cur_o - pre_o) != 0 or (cur_i - pre_i) != 0:
    sys.stderr.write(f"FATAL ROLLBACK: Non-zero order/intent delta ({cur_o - pre_o}, {cur_i - pre_i})\n")
    sys.exit(1)

ld = PortfolioLedger(db_path, cfg)
if ld.get_scan_drain().get("active"):
    ld.set_scan_drain(False, "ROLLBACK_RECOVERY")
hb = read_worker_heartbeat(
    ld,
    expected_config_hash=cfg.config_hash(),
    expected_commit=exp_old_commit,
    expected_markets=cfg.enabled_markets_list(),
)
axes = hb.get("axes") or {}
if not hb.get("present") or not axes.get("process_running") or hb.get("deployment_commit") != exp_old_commit:
    sys.exit(2)
pr = (hb.get("latest_jobs") or {}).get("protect")
if not pr or pr.get("deployment_commit") != exp_old_commit:
    sys.exit(2)
if str(pr.get("status") or "").upper() != "COMPLETED":
    sys.stderr.write(f"FATAL ROLLBACK: protect job status={pr.get('status')}\n")
    sys.exit(1)
creds = EnvSecretStore(pathlib.Path(os.environ.get("QUANT_ENV_FILE") or ".env")).load_okx()
if (creds.is_configured or ld.get_last_reconcile_report() is not None) and not axes.get("protection_effective"):
    sys.stderr.write(f"FATAL ROLLBACK: protection ineffective ({axes.get('protection_reason')})\n")
    sys.exit(1)
print(json.dumps({
    "rolled_back_commit": exp_old_commit,
    "protection_effective": axes.get("protection_effective"),
    "protection_reason": axes.get("protection_reason"),
    "orders_delta": cur_o - pre_o,
    "intents_delta": cur_i - pre_i,
    "ledger_integrity": "ok",
}, ensure_ascii=False))
PY
            ); then
                echo "Rollback verified cleanly: $rb_eval" >&2
                rb_verified=1
                break
            else
                local rb_rc=$?
                if [[ "$rb_rc" -eq 1 ]]; then
                    exit 1
                fi
            fi
        fi
        sleep 2
    done
    if [[ "$rb_verified" -ne 1 ]]; then
        echo "FATAL ROLLBACK: Timed out waiting for rolled-back worker first protection check on $old_commit" >&2
    fi
    exit 1
}

# Keep manual order submission outside the entire service handoff. The read-only
# live supervisor is independent, including its boot-time reconciliation.
exec 8>>"$PWD/data_store/.manual-live-release.lock"
flock -w 30 8 || { echo "Manual confirmation still in progress. Release deferred." >&2; exit 1; }
manual_snapshot() {
    docker run --rm --network none -u "$(id -u):$(id -g)" \
        -v "$PWD/data_store:/app/data_store" --entrypoint /app/.venv/bin/python \
        "$image:$DEPLOYMENT_COMMIT" -c 'from quant_system.ops.live_backup import release_snapshot; print(release_snapshot("/app/data_store"))'
}
manual_before=$(manual_snapshot) || { echo "Manual account not flat or not verifiable. Services unchanged." >&2; exit 1; }
[[ "$manual_before" =~ ^[a-f0-9]{64}$ ]] || exit 1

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

# Stop old worker after drain completes, then clear drain flag in ledger.db prior to launching new worker.
# F34: If post-stop drain clear fails, trigger full rollback restoring old worker & verifying protection!
docker compose stop -t 20 quant-worker >/dev/null 2>&1 || true
if ! docker run --rm --network none \
    -u "$(id -u):$(id -g)" \
    -v "$PWD/data_store:/app/data_store" \
    -v "$PWD/config:/app/config:ro" \
    --entrypoint /app/.venv/bin/qsys \
    "$image:$DEPLOYMENT_COMMIT" release-drain --action clear >/dev/null; then
    rollback_and_verify_previous_worker "POST_STOP_DRAIN_CLEAR_FAILED"
fi

if ! git merge --ff-only "$target" || ! docker tag "$image:$DEPLOYMENT_COMMIT" "$image:latest"; then
    rollback_and_verify_previous_worker "GIT_MERGE_OR_IMAGE_TAG_FAILED"
fi

verify_dual_services() {
    local expected_commit="$1"
    local exp_ident="$2"
    local allowed_gaps_json="$3"
    local pre_cnt_json="$4"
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

            local worker_eval
            if worker_eval=$(docker exec -i quant-worker /app/.venv/bin/python - "$expected_commit" "$exp_ident" "$web_id" "$worker_id" "$allowed_gaps_json" "$pre_cnt_json" <<'PY'
import json, os, pathlib, sys
from quant_system.core.config import load_config
from quant_system.execution.okx_adapter import EnvSecretStore
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.worker import read_worker_heartbeat
from quant_system.execution.live_account import live_credentials
from quant_system.ops.release_guard import (
    evaluate_release_worker_gate,
    read_order_and_intent_counts_readonly,
)

exp_commit = sys.argv[1]
exp_ident = json.loads(sys.argv[2])
web_ident = json.loads(sys.argv[3])
worker_ident = json.loads(sys.argv[4])
allowed_triplets = json.loads(sys.argv[5])
pre_counts = tuple(json.loads(sys.argv[6]))

cfg = load_config("config/default.yaml")
db_path = pathlib.Path(cfg.system.data_dir) / "ledger.db"
ld = PortfolioLedger(db_path, cfg)
store = EnvSecretStore(pathlib.Path(os.environ.get("QUANT_ENV_FILE") or ".env"))
creds = store.load_okx()
live_configured = live_credentials(store) is not None
hb = read_worker_heartbeat(
    ld,
    expected_config_hash=cfg.config_hash(),
    expected_commit=exp_commit,
    manual_live_configured=live_configured,
    expected_markets=cfg.enabled_markets_list(),
)
sr_rec_st = str((((hb.get("latest_jobs") or {}).get("startup_recovery") or {}).get("detail") or {}).get("recovery_status") or "")
if sr_rec_st == "DRAIN_ACTIVE":
    sys.stderr.write("FATAL: startup_recovery hit DRAIN_ACTIVE race during release!\n")
    sys.exit(1)
post_counts = read_order_and_intent_counts_readonly(db_path)
verdict = evaluate_release_worker_gate(
    hb,
    expected_commit=exp_commit,
    expected_config_identity=exp_ident,
    actual_web_config_identity=web_ident,
    actual_worker_config_identity=worker_ident,
    preexisting_gap_triplets=allowed_triplets,
    okx_configured=bool(creds.is_configured),
    manual_live_configured=live_configured,
    safe_mode=ld.get_safe_mode(),
    pre_counts=pre_counts,
    post_counts=post_counts,
)
rc = int(verdict.get("exit_code", 1))
if rc != 0:
    if rc == 1:
        sys.stderr.write(f"FATAL RELEASE GATE ({verdict.get('block_code')}): {verdict.get('detail')}\n")
    sys.exit(rc)
print(json.dumps(verdict, ensure_ascii=False))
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
   verify_dual_services "$DEPLOYMENT_COMMIT" "$expected_ident" "$preexisting_gaps" "$pre_counts_json" &&
   manual_after=$(manual_snapshot) && [[ "$manual_before" == "$manual_after" ]]; then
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
    "manual_live_records_unchanged": True,
    "config_identity": json.loads(ident_s),
    "preexisting_scan_gaps": json.loads(gaps_s),
    "worker_health_at_release": json.loads(wh_s) if wh_s.strip() else {},
}, ensure_ascii=False))
PY
)
    printf '%s\n' "$audit_line" >> "$HOME/backups/releases/release_audit.jsonl"
    echo "Verified release at $DEPLOYMENT_COMMIT (entrypoint=$release_entrypoint, worker=$WORKER_RELEASE_SUMMARY)"
else
    rollback_and_verify_previous_worker "CONTAINER_SWITCH_OR_GATE_VERIFICATION_FAILED"
fi
