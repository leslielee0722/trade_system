"""Financial policy sentiment analyzer: market-specific weighted lexicons, negation flipping, and recency decay."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timezone
from typing import Any

from quant_system.core.models import Market
from quant_system.policy.models import MarketPolicyAssessment, PolicyItem, PolicyPolarity

# Relevance keywords to filter out non-financial / unrelated news from broad flash feeds
RELEVANCE_TERMS: dict[Market, tuple[str, ...]] = {
    Market.A_SHARE: (
        "央行", "人民银行", "证监会", "金融监管", "财政部", "发改委", "国务院", "政治局", "国常会",
        "A股", "沪深", "股市", "降准", "降息", "LPR", "国债", "汇金", "社保基金", "平准", "资本市场",
        "货币政策", "财政政策", "流动性", "逆回购", "MLF", "社融", "PMI", "CPI", "GDP", "印花税",
        "IPO", "减持", "回购", "分红", "关税", "贸易", "化债", "房地产政策", "消费刺激", "扩内需",
    ),
    Market.US_STOCK: (
        "fed", "federal reserve", "fomc", "powell", "interest rate", "rate cut", "rate hike",
        "inflation", "cpi", "pce", "payroll", "treasury", "yield", "tariff", "trade", "fiscal",
        "stimulus", "tax", "recession", "wall street", "s&p", "nasdaq", "stock", "sec", "antitrust",
        "monetary policy", "liquidity", "gdp", "quantitative", "banking", "credit", "白宫", "美联储", "美股",
    ),
    Market.BTC: (
        "bitcoin", "btc", "crypto", "sec", "etf", "stablecoin", "regulation", "reserve", "digital asset",
        "binance", "coinbase", "blackrock", "ibit", "fed", "liquidity", "rate cut", "rate hike",
        "halving", "treasury", "cftc", "lawsuit", "approval", "ban", "crackdown", "adoption", "比特币", "加密",
    ),
    Market.COMMODITY: (
        "gold", "silver", "platinum", "palladium", "copper", "crude oil", "wti", "brent", "natural gas",
        "opec", "commodity", "bullion", "central bank gold", "safe haven", "inflation", "fed", "dollar",
        "geopolitical", "tariff", "sanction", "supply cut", "黄金", "白银", "原油", "天然气", "铜", "大宗商品",
    ),
}

# Market-specific weighted financial policy lexicons: (keyword, weight)
POSITIVE_LEXICON: dict[Market, list[tuple[str, float]]] = {
    Market.A_SHARE: [
        ("降准", 1.4), ("降息", 1.4), ("下调lpr", 1.3), ("lpr下调", 1.3), ("降息降准", 1.5),
        ("特别国债", 1.2), ("超长期特别国债", 1.3), ("活跃资本市场", 1.4), ("提振资本市场", 1.4),
        ("平准基金", 1.5), ("汇金增持", 1.4), ("中央汇金", 1.1), ("国家队", 1.0),
        ("互换便利", 1.3), ("回购增持再贷款", 1.4), ("印花税下调", 1.5), ("下调印花税", 1.5),
        ("更加积极的财政", 1.3), ("适度宽松", 1.3), ("宽松货币", 1.2), ("稳增长", 1.0),
        ("扩大内需", 0.9), ("消费刺激", 1.0), ("以旧换新", 0.8), ("化债", 0.9), ("增量政策", 1.1),
        ("鼓励回购", 1.0), ("鼓励分红", 0.9), ("中长期资金入市", 1.3), ("耐心资本", 0.9),
        ("并购重组", 0.8), ("支持民营经济", 0.9), ("减税降费", 1.0), ("净投放", 0.8),
        ("超预期", 0.9), ("重大利好", 1.2), ("利好", 0.7), ("企稳回升", 0.8), ("增持", 0.7),
        ("暂停ipo", 1.0), ("放缓ipo", 0.9), ("关税下调", 1.2), ("关税豁免", 1.1), ("贸易缓和", 1.1),
    ],
    Market.US_STOCK: [
        ("rate cut", 1.4), ("cuts rate", 1.4), ("cutting rates", 1.3), ("dovish", 1.2),
        ("quantitative easing", 1.4), ("soft landing", 1.1), ("cooling inflation", 1.2),
        ("inflation cools", 1.2), ("inflation eases", 1.1), ("cpi cools", 1.2), ("lower than expected", 0.8),
        ("tariff pause", 1.3), ("tariff delay", 1.2), ("tariff exemption", 1.2), ("trade deal", 1.3),
        ("tax cut", 1.1), ("stimulus", 1.1), ("deregulation", 0.9), ("liquidity boost", 1.2),
        ("strong earnings", 0.8), ("beats expectations", 0.8), ("rally", 0.6), ("rebound", 0.6),
        ("accommodative", 1.0), ("easing cycle", 1.2), ("upgrade", 0.7), ("expansion", 0.6),
    ],
    Market.BTC: [
        ("spot etf inflow", 1.4), ("etf inflows", 1.3), ("record inflow", 1.4), ("net inflow", 1.1),
        ("etf approved", 1.5), ("etf approval", 1.4), ("strategic bitcoin reserve", 1.5), ("bitcoin reserve", 1.4),
        ("pro-crypto", 1.2), ("regulatory clarity", 1.2), ("sec drops", 1.3), ("dismisses lawsuit", 1.3),
        ("institutional adoption", 1.1), ("sovereign", 1.0), ("stablecoin bill", 1.0),
        ("rate cut", 1.2), ("dovish", 1.1), ("liquidity", 0.7), ("bullish", 0.7), ("accumulation", 0.8),
        ("treasury buys", 1.1), ("legal tender", 1.2), ("support crypto", 1.1), ("friendly regulation", 1.2),
    ],
    Market.COMMODITY: [
        ("opec cut", 1.4), ("production cut", 1.3), ("supply shortage", 1.3), ("supply disruption", 1.2),
        ("central bank gold", 1.4), ("gold buying", 1.2), ("safe haven", 1.1), ("rate cut", 1.2),
        ("dovish", 1.1), ("weaker dollar", 1.1), ("stimulus", 1.1), ("inventory draw", 1.1),
        ("央行增持黄金", 1.4), ("减产", 1.3), ("避险买盘", 1.1), ("库存下降", 1.0),
    ],
}

NEGATIVE_LEXICON: dict[Market, list[tuple[str, float]]] = {
    Market.A_SHARE: [
        ("加息", 1.4), ("缩表", 1.4), ("收紧流动性", 1.4), ("货币收紧", 1.3),
        ("加征关税", 1.4), ("提高关税", 1.3), ("贸易摩擦升级", 1.3), ("贸易战", 1.3), ("制裁", 1.2),
        ("严查配资", 1.3), ("严打杠杆", 1.3), ("监管重罚", 1.2), ("立案调查", 1.1), ("处罚决定", 0.9),
        ("退市风险", 1.1), ("大幅减持", 1.1), ("清仓式减持", 1.2), ("ipo扩容", 1.0), ("加速ipo", 1.0),
        ("净回笼", 0.8), ("暴雷", 1.3), ("债务违约", 1.3), ("违约风险", 1.1), ("通缩", 1.0),
        ("不及预期", 0.9), ("低于预期", 0.9), ("重大利空", 1.3), ("利空", 0.8), ("外资大幅流出", 1.1),
        ("下调评级", 1.1), ("地缘冲突", 1.1), ("承压下行", 0.7), ("风险警示", 0.9),
    ],
    Market.US_STOCK: [
        ("rate hike", 1.5), ("raises rates", 1.4), ("hawkish", 1.3), ("higher for longer", 1.2),
        ("quantitative tightening", 1.3), ("hot inflation", 1.3), ("inflation surges", 1.3), ("cpi hotter", 1.3),
        ("new tariff", 1.3), ("tariff hike", 1.4), ("tariffs on", 1.1), ("trade war", 1.4),
        ("recession", 1.2), ("stagflation", 1.4), ("government shutdown", 1.1), ("debt ceiling", 1.0),
        ("credit downgrade", 1.3), ("downgrade", 0.8), ("antitrust", 0.9), ("crackdown", 1.0),
        ("banking crisis", 1.4), ("bank failure", 1.4), ("default risk", 1.3), ("sell-off", 0.8),
        ("slump", 0.7), ("tightening", 1.0), ("enforcement action", 0.9), ("warning", 0.6),
    ],
    Market.BTC: [
        ("etf outflow", 1.3), ("etf outflows", 1.3), ("record outflow", 1.4), ("net outflow", 1.1),
        ("sec sues", 1.4), ("sec lawsuit", 1.3), ("enforcement action", 1.2), ("charges", 1.0),
        ("crypto ban", 1.5), ("bans bitcoin", 1.5), ("crackdown", 1.3), ("restrict crypto", 1.3),
        ("exchange hack", 1.4), ("hacked", 1.2), ("insolvency", 1.4), ("bankruptcy", 1.3),
        ("hawkish", 1.1), ("rate hike", 1.3), ("higher for longer", 1.0), ("depeg", 1.3),
        ("liquidation cascade", 1.1), ("sell-off", 0.8), ("tariff", 0.8), ("tax hike", 1.1),
        ("sanction", 1.1), ("mt. gox", 0.9), ("warning", 0.6), ("delay etf", 1.0),
    ],
    Market.COMMODITY: [
        ("opec hike", 1.3), ("output increase", 1.3), ("oversupply", 1.3), ("demand slump", 1.3),
        ("recession fear", 1.2), ("strong dollar", 1.1), ("rate hike", 1.2), ("hawkish", 1.1),
        ("inventory build", 1.1), ("ceasefire", 0.9), ("增产", 1.3), ("需求疲软", 1.2), ("库存大增", 1.1),
    ],
}

ZH_NEGATIONS = ("未", "不", "无", "否", "否认", "推迟", "延迟", "放弃", "暂停", "取消", "难", "暂无", "落空", "辟谣")
EN_NEGATIONS = ("no ", "not ", "never ", "delay", "delays", "delayed", "reject", "rejects", "denies", "deny", "unlikely", "pause", "halt", "fails to", "without ")

AUTHORITY_SOURCES = (
    "federal reserve", "sec", "reuters", "bloomberg", "wall street journal", "financial times",
    "财联社", "新华社", "央视", "证券时报", "上海证券报", "中国证券报", "第一财经", "央行", "证监会", "coindesk", "cointelegraph",
)


def _has_negation_before(text_lower: str, match_start: int, is_zh: bool) -> bool:
    window_len = 8 if is_zh else 24
    prefix = text_lower[max(0, match_start - window_len) : match_start]
    terms = ZH_NEGATIONS if is_zh else EN_NEGATIONS
    return any(t in prefix for t in terms)


def _recency_weight(published_at: str) -> float:
    """Exponential decay with ~72h half-life so fresh policy shifts dominate stale news."""
    if not published_at:
        return 0.65
    try:
        dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_hours = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
        return max(0.20, math.exp(-age_hours / 72.0))
    except Exception:
        return 0.70


def _authority_weight(source: str) -> float:
    s_low = (source or "").lower()
    if any(a in s_low for a in AUTHORITY_SOURCES):
        return 1.30
    return 1.0


class PolicySentimentAnalyzer:
    """Scores individual policy news items and aggregates them into POSITIVE / NEUTRAL / NEGATIVE."""

    def __init__(self, pos_threshold: float = 0.18, neg_threshold: float = -0.18) -> None:
        self.pos_threshold = pos_threshold
        self.neg_threshold = neg_threshold

    def compute_relevance(self, market: Market, text: str) -> float:
        text_low = text.lower()
        terms = RELEVANCE_TERMS[market]
        hits = sum(1 for t in terms if t.lower() in text_low)
        if hits == 0:
            return 0.0
        return min(1.0, 0.35 + 0.22 * hits)

    def analyze_item(
        self,
        market: Market,
        title: str,
        summary: str,
        source: str,
        published_at: str,
        url: str,
    ) -> PolicyItem:
        full_text = f"{title} {summary}".strip()
        text_low = full_text.lower()
        is_zh = market == Market.A_SHARE or bool(re.search(r"[\u4e00-\u9fff]", full_text))

        pos_score = 0.0
        neg_score = 0.0
        matched_pos: list[str] = []
        matched_neg: list[str] = []

        # Title matches carry 1.35x weight over body matches
        title_low = title.lower()

        for kw, weight in POSITIVE_LEXICON[market]:
            kw_low = kw.lower()
            idx = text_low.find(kw_low)
            if idx != -1:
                w = weight * (1.35 if kw_low in title_low else 1.0)
                if _has_negation_before(text_low, idx, is_zh=is_zh):
                    neg_score += w * 0.85
                    matched_neg.append(f"非/延:{kw}")
                else:
                    pos_score += w
                    matched_pos.append(kw)

        for kw, weight in NEGATIVE_LEXICON[market]:
            kw_low = kw.lower()
            idx = text_low.find(kw_low)
            if idx != -1:
                w = weight * (1.35 if kw_low in title_low else 1.0)
                if _has_negation_before(text_low, idx, is_zh=is_zh):
                    pos_score += w * 0.70
                    matched_pos.append(f"缓/免:{kw}")
                else:
                    neg_score += w
                    matched_neg.append(kw)

        raw = pos_score - neg_score
        # Smooth saturation into [-1.0, +1.0] via tanh
        norm_score = round(math.tanh(raw / 2.2), 3) if abs(raw) > 1e-6 else 0.0

        if norm_score >= self.pos_threshold:
            polarity = PolicyPolarity.POSITIVE
        elif norm_score <= self.neg_threshold:
            polarity = PolicyPolarity.NEGATIVE
        else:
            polarity = PolicyPolarity.NEUTRAL

        relevance = round(self.compute_relevance(market, full_text), 2)
        rationale_parts: list[str] = []
        if matched_pos:
            rationale_parts.append(f"正面因子: {', '.join(matched_pos[:4])}")
        if matched_neg:
            rationale_parts.append(f"负面因子: {', '.join(matched_neg[:4])}")
        rationale = " | ".join(rationale_parts) if rationale_parts else "中性政策/常规资讯，无显著单边偏向"

        item_id = hashlib.md5(f"{market.value}:{title[:80]}".encode("utf-8")).hexdigest()[:12]
        return PolicyItem(
            item_id=item_id,
            market=market,
            title=title.strip(),
            summary=summary.strip()[:260],
            source=source.strip() or "Web",
            published_at=published_at,
            url=url.strip(),
            polarity=polarity,
            score=norm_score,
            relevance=relevance,
            matched_positive=matched_pos,
            matched_negative=matched_neg,
            rationale=rationale,
        )

    def aggregate(self, market: Market, items: list[PolicyItem], sources_used: list[str]) -> MarketPolicyAssessment:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not items:
            return MarketPolicyAssessment(
                market=market,
                polarity=PolicyPolarity.NEUTRAL,
                polarity_zh=PolicyPolarity.NEUTRAL.zh_label,
                stance=PolicyPolarity.NEUTRAL.to_stance(),
                score=0.0,
                confidence=0.0,
                positive_count=0,
                neutral_count=0,
                negative_count=0,
                total_items=0,
                summary_reason="暂未检索到高相关政策变动，维持中性观望",
                fetched_at=now_iso,
                sources_used=sources_used,
                items=[],
            )

        weighted_sum = 0.0
        total_weight = 0.0
        pos_c = neu_c = neg_c = 0

        for it in items:
            if it.polarity == PolicyPolarity.POSITIVE:
                pos_c += 1
            elif it.polarity == PolicyPolarity.NEGATIVE:
                neg_c += 1
            else:
                neu_c += 1

            # Non-neutral items with stronger relevance & recency carry more weight
            signal_boost = 1.4 if it.polarity != PolicyPolarity.NEUTRAL else 0.5
            w = _recency_weight(it.published_at) * _authority_weight(it.source) * max(0.35, it.relevance) * signal_boost
            weighted_sum += it.score * w
            total_weight += w

        agg_score = round(weighted_sum / max(total_weight, 1e-6), 3)
        if agg_score >= self.pos_threshold:
            polarity = PolicyPolarity.POSITIVE
        elif agg_score <= self.neg_threshold:
            polarity = PolicyPolarity.NEGATIVE
        else:
            polarity = PolicyPolarity.NEUTRAL

        # Confidence scales with sample size & consensus strength
        directional = pos_c + neg_c
        consensus = abs(pos_c - neg_c) / max(1, directional) if directional > 0 else 0.0
        sample_factor = min(1.0, len(items) / 8.0)
        confidence = round(min(1.0, 0.30 * sample_factor + 0.70 * consensus * sample_factor), 2)

        top_pos = [kw for it in items for kw in it.matched_positive][:4]
        top_neg = [kw for it in items for kw in it.matched_negative][:4]
        reason_bits = [f"共采纳 {len(items)} 条高相关政策资讯（正{pos_c}/中{neu_c}/负{neg_c}），加权得分 {agg_score:+.2f}"]
        if top_pos:
            reason_bits.append(f"主要利好: {', '.join(dict.fromkeys(top_pos))}")
        if top_neg:
            reason_bits.append(f"主要利空: {', '.join(dict.fromkeys(top_neg))}")

        # Sort items by |score| * relevance desc so most impactful policy items appear first
        sorted_items = sorted(items, key=lambda x: (abs(x.score) * max(0.3, x.relevance), x.published_at), reverse=True)
        return MarketPolicyAssessment(
            market=market,
            polarity=polarity,
            polarity_zh=polarity.zh_label,
            stance=polarity.to_stance(),
            score=agg_score,
            confidence=confidence,
            positive_count=pos_c,
            neutral_count=neu_c,
            negative_count=neg_c,
            total_items=len(items),
            summary_reason="；".join(reason_bits),
            fetched_at=now_iso,
            sources_used=sorted(set(sources_used)),
            items=sorted_items[:25],
        )
