"""Domain models for retrieved policy intelligence and sentiment classification."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from quant_system.core.models import Market, PolicyStance


class PolicyPolarity(str, Enum):
    POSITIVE = "POSITIVE"   # 正面（利好/顺风）
    NEUTRAL = "NEUTRAL"     # 中性
    NEGATIVE = "NEGATIVE"   # 负面（利空/逆风）

    @property
    def zh_label(self) -> str:
        return {
            PolicyPolarity.POSITIVE: "正面",
            PolicyPolarity.NEUTRAL: "中性",
            PolicyPolarity.NEGATIVE: "负面",
        }[self]

    def to_stance(self) -> PolicyStance:
        return {
            PolicyPolarity.POSITIVE: PolicyStance.TAILWIND,
            PolicyPolarity.NEUTRAL: PolicyStance.NEUTRAL,
            PolicyPolarity.NEGATIVE: PolicyStance.HEADWIND,
        }[self]


@dataclass
class PolicyItem:
    item_id: str
    market: Market
    title: str
    summary: str
    source: str
    published_at: str
    url: str
    polarity: PolicyPolarity
    score: float  # -1.0 .. +1.0
    relevance: float  # 0.0 .. 1.0
    matched_positive: list[str] = field(default_factory=list)
    matched_negative: list[str] = field(default_factory=list)
    rationale: str = ""


@dataclass
class MarketPolicyAssessment:
    market: Market
    polarity: PolicyPolarity
    polarity_zh: str
    stance: PolicyStance
    score: float  # -1.0 .. +1.0
    confidence: float  # 0.0 .. 1.0
    positive_count: int
    neutral_count: int
    negative_count: int
    total_items: int
    summary_reason: str
    fetched_at: str
    sources_used: list[str] = field(default_factory=list)
    items: list[PolicyItem] = field(default_factory=list)
