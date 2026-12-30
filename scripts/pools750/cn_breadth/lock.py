from pathlib import Path
import hashlib, json

doc = Path("交易思路/回测报告/2026-12-30-继续探索50/A股过滤")
paths = [
    Path(p)
    for p in [
        "scripts/pools745/cn/screen.py",
        "scripts/pools739/cnactive/study.py",
        "scripts/pools736/cnreuse/engine.py",
        "scripts/pools735/cnportfolio/engine.py",
        "scripts/pools734/cntime/engine.py",
        "reports/pools739/cnactive/fit/daily.parquet",
        "reports/pools745/cn/训练候选持仓.csv",
        "交易思路/回测报告/2026-12-30-继续探索47/A股过滤/事前约定.md",
        "交易思路/回测报告/2026-12-30-新仓与增量回报/沪深有效资金/训练输入.json",
    ]
]
for directory in [
    doc,
    Path("scripts/pools750/cn_breadth"),
    Path("reports/pools750/cn_breadth"),
]:
    paths.extend(
        p
        for p in directory.rglob("*")
        if p.is_file() and p.suffix in {".md", ".csv", ".parquet", ".py"}
    )
(doc / "sha256.json").write_text(
    json.dumps(
        {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)},
        ensure_ascii=False,
        indent=2,
    )
)
