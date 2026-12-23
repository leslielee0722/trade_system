#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -x "$ROOT_DIR/.venv/bin/node" ]]; then
  export PATH="$ROOT_DIR/.venv/bin:$PATH"
fi

if [ ! -d "web/dist" ]; then
  echo "[quant-system] Building frontend bundle..."
  npm --prefix web ci --no-audit --no-fund
  npm --prefix web run build
fi

echo "[quant-system] Launching Quant System Dashboard at http://127.0.0.1:8000"
exec uv run --frozen --extra web qsys serve --host 127.0.0.1 --port 8000
