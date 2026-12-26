"""API Security Boundaries: RBAC (READONLY vs OPERATOR), CSRF Origin Guard, Secret Redaction & Safe Archive/Path Checks (T07)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse
import zipfile

ROLE_OPERATOR = "OPERATOR"
ROLE_READONLY = "READONLY"

_SECRET_PATTERNS = [
    re.compile(
        r"""(?<![\w-])["']?(?:OKX_(?:LIVE_)?(?:API_KEY|API_SECRET|PASSPHRASE)|"""
        r"""OK-ACCESS-(?:KEY|SIGN|PASSPHRASE)|DASHBOARD_(?:READONLY_)?PASSWORD|"""
        r"""QUANT_BACKUP_FERNET_KEY|qsys_session|ticket|api_key|api_secret|passphrase|password)"""
        r"""["']?\s*[:=]\s*(?:"(?:\\.|[^"\\\n\r])*(?:"|$)|'(?:\\.|[^'\\\n\r])*(?:'|$)|[^\s,;}\]]+)""",
        re.IGNORECASE | re.MULTILINE,
    ),
    re.compile(r"""(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+""", re.IGNORECASE),
    re.compile(r"(?:sk-|ghp_|github_pat_)[A-Za-z0-9_\-]{12,}"),
]


def redact_secrets(text: str) -> str:
    """Scrub API keys, secrets, passphrases and bearer tokens from logs and exported reports."""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def is_mutating_method(method: str) -> bool:
    return method.upper() in {"POST", "PUT", "PATCH", "DELETE"}


def check_role_permission(role: str, method: str, path: str) -> tuple[bool, str]:
    """Enforce strict READONLY vs OPERATOR boundary on mutating endpoints."""
    if not is_mutating_method(method):
        return True, ""
    if path in {"/api/auth/login", "/api/auth/logout"}:
        return True, ""
    if role.upper() != ROLE_OPERATOR:
        return False, f"只读角色 ({role}) 禁止调用写入/交易接口 {method.upper()} {path}"
    return True, ""


def check_csrf_origin(
    *,
    method: str,
    origin: str | None,
    referer: str | None,
    host: str | None,
) -> tuple[bool, str]:
    """Reject cross-site browser write requests when Origin or Referer disagrees with Host."""
    if not is_mutating_method(method):
        return True, ""
    if not host:
        return True, ""
    expected_host = host.strip().lower()
    for header_name, raw_val in (("Origin", origin), ("Referer", referer)):
        if not raw_val:
            continue
        parsed = urlparse(raw_val)
        hdr_host = (parsed.netloc or "").strip().lower()
        if hdr_host and hdr_host != expected_host:
            return False, f"跨站写请求拦截：{header_name} ({hdr_host}) 与目标主机 ({expected_host}) 不一致"
    return True, ""


def safe_resolve_under(base_dir: Path, relative_target: str | Path) -> Path:
    """Resolve download path strictly under base_dir; reject directory traversal & symlink escape."""
    base = base_dir.resolve()
    cand = (base / relative_target).resolve()
    if cand != base and base not in cand.parents:
        raise PermissionError(f"越权路径访问被拦截: {relative_target}")
    return cand


def validate_zip_bundle(
    zip_path: Path,
    *,
    max_files: int = 500,
    max_total_uncompressed_bytes: int = 200 * 1024 * 1024,
    max_compression_ratio: float = 100.0,
) -> dict[str, Any]:
    """Validate a research bundle ZIP against path traversal, file-count exhaustion, and zip bombs."""
    if not zip_path.exists() or not zip_path.is_file():
        raise ValueError("研究包文件不存在")
    if zip_path.stat().st_size > max_total_uncompressed_bytes:
        raise ValueError("研究包压缩体积超出安全上限")

    total_uncompressed = 0
    total_compressed = 0
    members: list[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise ValueError(f"研究包文件数 ({len(infos)}) 超出上限 ({max_files})")
        for info in infos:
            name = info.filename
            if name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts:
                raise PermissionError(f"研究包包含越权路径成员: {name}")
            total_uncompressed += int(info.file_size)
            total_compressed += max(int(info.compress_size), 1)
            if total_uncompressed > max_total_uncompressed_bytes:
                raise ValueError("研究包解压后总字节数超出安全上限（防解压炸弹）")
            members.append(name)
    ratio = total_uncompressed / max(total_compressed, 1)
    if total_uncompressed > 10 * 1024 * 1024 and ratio > max_compression_ratio:
        raise ValueError(f"研究包异常压缩比 ({ratio:.1f}x > {max_compression_ratio:.0f}x)，已拦截")
    return {
        "valid": True,
        "member_count": len(members),
        "total_uncompressed_bytes": total_uncompressed,
        "compression_ratio": round(ratio, 2),
    }
