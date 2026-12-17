"""Tests for automated policy sentiment classification, negation flipping, and AUTO/MANUAL ledger sync."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from quant_system.core.config import load_config
from quant_system.core.models import Market, PolicyStance
from quant_system.live.ledger import PortfolioLedger
from quant_system.policy.analyzer import PolicySentimentAnalyzer
from quant_system.policy.models import PolicyPolarity


def test_policy_analyzer_positive_negative_neutral_and_negation() -> None:
    analyzer = PolicySentimentAnalyzer()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Strong positive A-share policy
    pos = analyzer.analyze_item(
        Market.A_SHARE,
        title="央行宣布降准并下调LPR，政治局会议强调活跃资本市场",
        summary="同步推出回购增持再贷款与特别国债支持稳增长。",
        source="财联社电报",
        published_at=now,
        url="https://example.com/1",
    )
    assert pos.polarity == PolicyPolarity.POSITIVE
    assert pos.score > 0.5
    assert pos.relevance > 0.5

    # 2. Negation flips positive keyword -> negative!
    negated = analyzer.analyze_item(
        Market.A_SHARE,
        title="央行辟谣：暂无降准降息计划，短期维持货币收紧",
        summary="市场流动性预期落空。",
        source="财联社电报",
        published_at=now,
        url="https://example.com/2",
    )
    assert negated.polarity == PolicyPolarity.NEGATIVE
    assert negated.score < -0.2

    # 3. Unrelated non-financial news -> relevance == 0.0
    irrelevant = analyzer.analyze_item(
        Market.A_SHARE,
        title="北京、上海考研规定考生须摘眼镜检查",
        summary="全国硕士研究生招生考试本周末进行。",
        source="财联社电报",
        published_at=now,
        url="https://example.com/3",
    )
    assert irrelevant.relevance == 0.0

    # 4. US Fed hawkish vs dovish & BTC ETF inflow
    us_neg = analyzer.analyze_item(
        Market.US_STOCK,
        title="Federal Reserve signals hawkish higher for longer stance amid hot inflation",
        summary="Markets brace for possible rate hike and new tariff risks.",
        source="Federal Reserve Official",
        published_at=now,
        url="https://example.com/4",
    )
    assert us_neg.polarity == PolicyPolarity.NEGATIVE

    btc_pos = analyzer.analyze_item(
        Market.BTC,
        title="Bitcoin spot ETF inflows hit record high as SEC drops crypto lawsuit",
        summary="Institutional adoption and strategic bitcoin reserve talks gain momentum.",
        source="Cointelegraph",
        published_at=now,
        url="https://example.com/5",
    )
    assert btc_pos.polarity == PolicyPolarity.POSITIVE


def test_ledger_auto_vs_manual_policy_sync(tmp_path: Path) -> None:
    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    analyzer = PolicySentimentAnalyzer()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    pos_item = analyzer.analyze_item(
        Market.A_SHARE,
        "央行降准降息叠加平准基金入市，全面活跃资本市场",
        "财政部发布超长期特别国债稳增长。",
        "财联社电报",
        now,
        "https://example.com/pos",
    )
    ass = analyzer.aggregate(Market.A_SHARE, [pos_item], ["财联社电报"])
    assert ass.polarity == PolicyPolarity.POSITIVE
    assert ass.stance == PolicyStance.TAILWIND

    # Default mode is AUTO -> saving assessment auto-updates policy_switch to TAILWIND
    prev_s, new_s, changed = ledger.save_policy_assessment(ass)
    assert new_s == "TAILWIND"
    assert changed is True
    assert ledger.get_policy_stance(Market.A_SHARE) == PolicyStance.TAILWIND

    # Manual override locks policy to HEADWIND and ignores subsequent AUTO updates
    ledger.set_policy_stance(Market.A_SHARE, PolicyStance.HEADWIND, mode="MANUAL")
    assert ledger.get_policy_mode(Market.A_SHARE) == "MANUAL"
    _, _, changed2 = ledger.save_policy_assessment(ass)
    assert changed2 is False
    assert ledger.get_policy_stance(Market.A_SHARE) == PolicyStance.HEADWIND

    # Switching back to AUTO restores assessment stance immediately
    ledger.set_policy_mode_auto(Market.A_SHARE)
    assert ledger.get_policy_mode(Market.A_SHARE) == "AUTO"
    assert ledger.get_policy_stance(Market.A_SHARE) == PolicyStance.TAILWIND
