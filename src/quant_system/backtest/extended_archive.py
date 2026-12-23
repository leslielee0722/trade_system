"""Extended Offline Reproducibility Archive & Integrity Verifier (T13).

Supports BOTH:
- Legacy v2.9 baseline replay bundles (delegating to `quant_system.backtest.archive.replay`)
- Extended v3.0 experiment bundles binding rules, dependency versions, universe, fees, clock,
  RNG seed, E1–E5 validation reports, parameter grid, and per-day decisions to `run_id`,
  protected by ZIP safety checks (`validate_zip_bundle`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import sys
from typing import Any
import zipfile

from quant_system.api.security import validate_zip_bundle
from quant_system.backtest.archive import replay as replay_legacy_bundle


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_extended_bundle(
    *,
    output_zip: Path,
    run_id: str,
    rule_version: str,
    config_hash: str,
    seed: int,
    universe_manifest: dict[str, Any],
    market_validations: dict[str, Any],
    decisions: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    margin_stress: dict[str, Any] | None = None,
    parameter_grid: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a self-contained, SHA-256-sealed extended research archive."""
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    payloads: dict[str, bytes] = {
        "universe_manifest.json": json.dumps(universe_manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
        "market_validations.json": json.dumps(market_validations, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
        "decisions.json": json.dumps(decisions, sort_keys=True, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        "trades.json": json.dumps(trades, sort_keys=True, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        "margin_stress.json": json.dumps(margin_stress or {}, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
        "parameter_grid.json": json.dumps(parameter_grid or [], sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
    }
    checksums = {name: _sha256_bytes(blob) for name, blob in payloads.items()}
    manifest = {
        "bundle_format": "v3.0-extended",
        "run_id": run_id,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rule_version": rule_version,
        "config_hash": config_hash,
        "seed": seed,
        "runtime": {"python": sys.version.split()[0], "platform": platform.platform()},
        "checksums": checksums,
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("extended_manifest.json", manifest_bytes)
        for name, blob in payloads.items():
            zf.writestr(name, blob)
    return manifest


def verify_bundle_offline(bundle_path: Path) -> dict[str, Any]:
    """Verify either a legacy v2.9 replay.zip OR an extended v3.0 experiment archive offline."""
    validate_zip_bundle(bundle_path)
    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
        if "extended_manifest.json" not in names:
            # Delegate cleanly to legacy v2.9 replay verifier
            res = replay_legacy_bundle(bundle_path)
            return {"bundle_format": "v2.9-legacy", **res}

        manifest = json.loads(zf.read("extended_manifest.json").decode("utf-8"))
        checksums = manifest.get("checksums", {})
        mismatches: list[str] = []
        missing: list[str] = []
        for fname, expected_sha in checksums.items():
            if fname not in names:
                missing.append(fname)
                continue
            actual_sha = _sha256_bytes(zf.read(fname))
            if actual_sha != expected_sha:
                mismatches.append(fname)
        if missing or mismatches:
            return {
                "bundle_format": "v3.0-extended",
                "verified": False,
                "run_id": manifest.get("run_id"),
                "missing_files": missing,
                "corrupted_files": mismatches,
            }
        trades = json.loads(zf.read("trades.json").decode("utf-8"))
        decisions = json.loads(zf.read("decisions.json").decode("utf-8"))
        validations = json.loads(zf.read("market_validations.json").decode("utf-8"))
        return {
            "bundle_format": "v3.0-extended",
            "verified": True,
            "run_id": manifest.get("run_id"),
            "rule_version": manifest.get("rule_version"),
            "config_hash": manifest.get("config_hash"),
            "seed": manifest.get("seed"),
            "trades_count": len(trades),
            "decisions_count": len(decisions),
            "markets_validated": sorted(validations.keys()),
        }
