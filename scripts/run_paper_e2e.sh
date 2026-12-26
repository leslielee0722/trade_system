#!/usr/bin/env bash
# Test the current sources, including new components, in an isolated paper workspace.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
root="$PWD"
revision="$(git rev-parse HEAD)"
cases=(tests/test_paper_e2e.py tests/test_round3_reliability.py tests/test_credit_paper.py tests/test_manual_live.py tests/test_live_safety.py tests/test_live_calendar.py tests/test_recovery_safety.py)
case "${1:-}" in
    --full) cases=(tests) ;;
    "") ;;
    *) echo "Usage: $0 [--full]" >&2; exit 2 ;;
esac
if [[ ! -x .venv/bin/python || ! -d web/node_modules ]]; then
    echo "Missing .venv or web/node_modules. Install dev/web and frontend dependencies first." >&2
    exit 1
fi
run="$(mktemp -d "${TMPDIR:-/tmp}/quant-paper-e2e.XXXXXXXX")"
run="$(cd "$run" && pwd -P)"
echo "Results: $run"
printf '%s\n' "$revision" > "$run/revision"
mkdir "$run/source" "$run/tmp"
trap 'rm -rf -- "$run/source" "$run/tmp"' EXIT
git archive "$revision" | tar -xf - -C "$run/source"
sources=('src/quant_system/*.py' 'tests/*.py' 'scripts/*.py' web/package.json web/package-lock.json
    'web/src/*.ts' 'web/src/*.tsx' 'web/src/*.css' 'web/tests/*.mjs' web/index.html
    config/default.yaml config/swing_v33.yaml config/swing_v33/{frozen,review}.json
    config/long_history_v34/{contract_specs,frozen,combined,review}.json
    config/long_history_v34/{a_share_static.txt,us_mergers.csv} docker-compose.yml)
git diff --binary --no-ext-diff --no-color "$revision" -- "${sources[@]}" > "$run/source.patch"
if [[ -s "$run/source.patch" ]]; then
    (cd "$run/source" && git apply "$run/source.patch")
fi
git ls-files --others --exclude-standard -z -- "${sources[@]}" > "$run/tmp/new-files"
while IFS= read -r -d '' file; do
    [[ -f "$file" && ! -L "$file" ]] || exit 1
    mkdir -p "$run/source/$(dirname "$file")"
    cp "$file" "$run/source/$file"
done < "$run/tmp/new-files"
git ls-files --cached --others --exclude-standard -z -- "${sources[@]}" | \
    (cd "$run/source" && while IFS= read -r -d '' file; do
        if [[ -f "$file" ]]; then printf '%s\0' "$file"; fi
    done | xargs -0 shasum -a 256) > "$run/cases"
ln -s "$root/web/node_modules" "$run/source/web/node_modules"
cd "$run/source"
[[ ! -e .env && ! -e data_store && ! -e reports ]] || exit 1
isolated() {
    env -i HOME="$HOME" PATH="$root/.venv/bin:$PATH" TMPDIR="$run/tmp" PYTHONPATH="$run/source/src" \
        LANG=en_US.UTF-8 QUANT_E2E_CHROME=1 "$@"
}
isolated python -m ruff check --select F821 src tests 2>&1 | tee "$run/run.log"
isolated npm --prefix web run build 2>&1 | tee -a "$run/run.log"
isolated UI_CAPTURE="$run/screens" npm --prefix web run test:ui 2>&1 | tee -a "$run/run.log"
if [[ "${1:-}" == "--full" ]]; then
    isolated npm --prefix web run --if-present test:swing 2>&1 | tee -a "$run/run.log"
    if [[ -f config/long_history_v34/review.json ]]; then
        isolated npm --prefix web run --if-present test:long-history 2>&1 | tee -a "$run/run.log"
    elif [[ -f web/tests/long-history-ui.mjs ]]; then
        echo "Long-history UI: no local archived review.json to verify." | tee -a "$run/run.log"
    fi
fi
isolated UI_CAPTURE="$run/screens" python -m pytest -qs "${cases[@]}" --junitxml="$run/paper.xml" 2>&1 | tee -a "$run/run.log"
grep -q 'Chrome verified login, AS01 closed position' "$run/run.log" || {
    echo "No confirmation that Chrome checked the actual trading records." >&2
    exit 1
}
grep -q 'Chrome verified live manual confirmation' "$run/run.log" || {
    echo "No confirmation that the live manual UI ran on the fake gateway." >&2
    exit 1
}
