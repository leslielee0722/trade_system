#!/usr/bin/env bash
# Test HEAD with tracked local Python changes and the paper acceptance cases.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
root="$PWD"
revision="$(git rev-parse HEAD)"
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
git diff --no-ext-diff --no-color "$revision" -- 'src/quant_system/*.py' 'tests/*.py' \
    'web/src/*.ts' 'web/src/*.tsx' 'web/tests/*.mjs' docker-compose.yml > "$run/source.patch"
if [[ -s "$run/source.patch" ]]; then
    (cd "$run/source" && git apply "$run/source.patch")
fi
for file in tests/test_paper_e2e.py tests/test_round3_reliability.py tests/paper_ui_check.py web/tests/paper-records.mjs; do
    cp "$file" "$run/source/$file"
    git hash-object "$file" | awk -v name="$file" '{print $1, name}' >> "$run/cases"
done
ln -s "$root/web/node_modules" "$run/source/web/node_modules"
cd "$run/source"
[[ ! -e .env && ! -e data_store && ! -e reports ]] || exit 1
isolated() {
    env -i HOME="$HOME" PATH="$root/.venv/bin:$PATH" TMPDIR="$run/tmp" \
        LANG=en_US.UTF-8 QUANT_E2E_CHROME=1 "$@"
}
isolated python -m ruff check --select F821 src tests 2>&1 | tee "$run/run.log"
isolated npm --prefix web run build 2>&1 | tee -a "$run/run.log"
isolated npm --prefix web run test:ui 2>&1 | tee -a "$run/run.log"
isolated python -m pytest -qs tests/test_paper_e2e.py tests/test_round3_reliability.py --junitxml="$run/paper.xml" 2>&1 | tee -a "$run/run.log"
grep -q 'Chrome verified login, AS01 closed position' "$run/run.log" || {
    echo "No confirmation that Chrome checked the actual trading records." >&2
    exit 1
}
