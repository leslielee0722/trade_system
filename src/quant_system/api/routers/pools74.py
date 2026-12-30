"""Read-only endpoints for the independent dual-pool forward run and archived comparison."""

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from quant_system.core.config import AppConfig
from quant_system.live.pools74 import snapshot

ROOT = Path(__file__).resolve().parents[4] / "交易思路/回测报告/2026-12-29-双池云端发布"
RESEARCH_751 = ROOT.parent / "2026-12-30-继续探索51"
RESEARCH_752 = ROOT.parent / "2026-12-30-继续探索52"
FILES = frozenset(
    (
        "README.md",
        "双池同日起算.csv",
        "境外分段.csv",
        "年度.csv",
        "分级滚仓归因.csv",
        "执行一致性.csv",
    )
)


def build_pools74_router(cfg: AppConfig) -> APIRouter:
    router = APIRouter(prefix="/api/strategy/pools74")

    @router.get("")
    def pools74_status():
        return snapshot(cfg)

    @router.get("/report")
    def pools74_report():
        page = ROOT / "双池研究看板.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.4 研究看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report75")
    def pools75_report():
        page = ROOT.parent / "2026-12-29-美股前向对照" / "双池研究看板.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.5 研究看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report76")
    def pools76_report():
        page = ROOT.parent / "2026-12-29-成交容量核查" / "双池成交容量.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.6 成交容量看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report77")
    def pools77_report():
        page = ROOT.parent / "2026-12-29-限量前向与退出对照" / "双池退出对照.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.7 退出对照看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report78")
    def pools78_report():
        page = ROOT.parent / "2026-12-29-首仓与商品前向对照" / "双池联合对照.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.8 联合对照看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report79")
    def pools79_report():
        page = ROOT.parent / "2026-12-29-滚仓与资金效率" / "双池滚仓归因.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.9 滚仓归因看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report710")
    def pools710_report():
        page = ROOT.parent / "2026-12-29-首级预算与成交步长" / "双池首级预算.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.10 首级预算看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report711")
    def pools711_report():
        page = ROOT.parent / "2026-12-29-成交时点与资金占用" / "双池成交时点.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.11 成交时点看板")
        return FileResponse(page, media_type="text/html")

    @router.get("/report713")
    def pools713_report():
        page = ROOT.parent / "2026-12-29-共池与分账对照" / "双池收益对照.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.13 共池与分账对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/report715")
    def pools715_report():
        page = ROOT.parent / "2026-12-29-滚仓与首仓敏感性" / "滚仓与首仓敏感性.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.15 滚仓与首仓对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/report718")
    def pools718_report():
        page = ROOT.parent / "2026-12-29-风险预算与滚仓归因" / "风险预算与滚仓归因.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.18 预算对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/report723")
    def pools723_report():
        page = ROOT.parent / "2026-12-29-趋势启动和确认" / "趋势启动和确认.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.23 入场对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/report727")
    def pools727_report():
        page = ROOT.parent / "2026-12-29-保护成交与日内风险" / "盈利追加与成交压力.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.27 成交对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/report731")
    def pools731_report():
        page = ROOT.parent / "2026-12-30-分钟执行与盈利滚仓" / "分钟执行与盈利滚仓.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.31 分钟执行对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/report736")
    def pools736_report():
        page = ROOT.parent / "2026-12-30-被动超限与新仓准入" / "被动超限与新仓准入.html"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.36 新仓准入对照")
        return FileResponse(page, media_type="text/html")

    @router.get("/archive751")
    def pools751_archive():
        page = RESEARCH_751 / "README.md"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.51 研究总览")
        return FileResponse(page, media_type="text/plain; charset=utf-8")

    @router.get("/archive752")
    def pools752_archive():
        page = RESEARCH_752 / "README.md"
        if not page.is_file():
            raise HTTPException(404, "未找到 7.52 研究总览")
        return FileResponse(page, media_type="text/plain; charset=utf-8")

    @router.get("/{filename}")
    def pools74_download(filename: str):
        if filename not in FILES or not (ROOT / filename).is_file():
            raise HTTPException(404, "未收录此文件")
        if filename == "README.md":
            return FileResponse(ROOT / filename, media_type="text/plain")
        return FileResponse(ROOT / filename, media_type="text/csv", filename=filename)

    return router
