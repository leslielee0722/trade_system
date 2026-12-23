"""Multi-source online policy intelligence retriever for A-share, US Stock, and BTC."""

from __future__ import annotations

import email.utils
import html
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

import requests

from quant_system.core.models import Market
from quant_system.policy.analyzer import PolicySentimentAnalyzer
from quant_system.policy.models import MarketPolicyAssessment, PolicyItem

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
}


def _strip_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    return re.sub(r"<[^>]+>", " ", txt).strip()


def _parse_pub_date(raw: str) -> str:
    if not raw:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch_rss(url: str, default_source: str, limit: int = 20, timeout: int = 7) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        if resp.status_code != 200 or "<item" not in resp.text:
            return rows
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:limit]:
            title = _strip_html(item.findtext("title") or "")
            desc = _strip_html(item.findtext("description") or "")
            link = (item.findtext("link") or "").strip()
            pub = _parse_pub_date(item.findtext("pubDate") or "")
            src_el = item.find("source")
            src = (src_el.text.strip() if src_el is not None and src_el.text else default_source)
            if title:
                rows.append({"title": title, "summary": desc, "url": link, "published_at": pub, "source": src})
    except Exception as exc:
        logger.debug("RSS fetch failed for %s: %s", default_source, exc)
    return rows


def _fetch_yfinance_news(ticker: str, limit: int = 12) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    try:
        import yfinance as yf

        raw_list = yf.Ticker(ticker).news or []
        for entry in raw_list[:limit]:
            content = entry.get("content") if isinstance(entry.get("content"), dict) else entry
            title = str(content.get("title") or "").strip()
            summary = str(content.get("summary") or content.get("description") or "").strip()
            pub_raw = str(content.get("pubDate") or "")
            provider = content.get("provider", {})
            src = str(provider.get("displayName") if isinstance(provider, dict) else "Yahoo Finance")
            canonical = content.get("canonicalUrl", {})
            url = str(canonical.get("url") if isinstance(canonical, dict) else content.get("link") or "")
            if title:
                rows.append(
                    {
                        "title": title,
                        "summary": _strip_html(summary),
                        "url": url,
                        "published_at": _parse_pub_date(pub_raw),
                        "source": src or "Yahoo Finance",
                    }
                )
    except Exception as exc:
        logger.debug("yfinance news failed for %s: %s", ticker, exc)
    return rows


def _fetch_akshare_cn_flashes() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    try:
        import akshare as ak

        # 1. Cailian Press (财联社全球电报)
        try:
            df_cls = ak.stock_news_global_cls()
            if df_cls is not None and not df_cls.empty:
                for _, r in df_cls.head(30).iterrows():
                    title = str(r.get("标题") or "").strip()
                    body = str(r.get("内容") or "").strip()
                    d_str = str(r.get("发布日期") or "")
                    t_str = str(r.get("发布时间") or "")
                    pub = f"{d_str}T{t_str}+08:00" if d_str and t_str else ""
                    rows.append(
                        {
                            "title": title or body[:60],
                            "summary": body,
                            "url": "https://www.cls.cn/telegraph",
                            "published_at": _parse_pub_date(pub),
                            "source": "财联社电报",
                        }
                    )
        except Exception as exc:
            logger.debug("AkShare CLS failed: %s", exc)

        # 2. Sina Finance Flash (新浪财经快讯)
        try:
            df_sina = ak.stock_news_global_sina()
            if df_sina is not None and not df_sina.empty:
                for _, r in df_sina.head(25).iterrows():
                    body = str(r.get("内容") or "").strip()
                    t_raw = str(r.get("时间") or "")
                    pub = t_raw.replace(" ", "T") + "+08:00" if t_raw else ""
                    if body:
                        rows.append(
                            {
                                "title": body[:65],
                                "summary": body,
                                "url": "https://finance.sina.com.cn/7x24/",
                                "published_at": _parse_pub_date(pub),
                                "source": "新浪财经7x24",
                            }
                        )
        except Exception as exc:
            logger.debug("AkShare Sina flash failed: %s", exc)
    except Exception as exc:
        logger.warning("AkShare news unavailable: %s", exc)
    return rows


class PolicyRetriever:
    """Fetches online policy news per market, filters relevance, and computes automated sentiment."""

    def __init__(self, analyzer: PolicySentimentAnalyzer | None = None) -> None:
        self.analyzer = analyzer or PolicySentimentAnalyzer()

    def fetch_market_policy(self, market: Market) -> MarketPolicyAssessment:
        raw_items: list[dict[str, str]] = []
        sources_used: list[str] = []

        if market == Market.A_SHARE:
            cn_rss = _fetch_rss(
                "https://news.google.com/rss/search?q=央行+OR+证监会+OR+降准+OR+降息+OR+财政部+OR+A股+政策&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
                default_source="Google News 中文政策",
                limit=22,
            )
            if cn_rss:
                raw_items.extend(cn_rss)
                sources_used.append("Google News 中文政策")

            flashes = _fetch_akshare_cn_flashes()
            if flashes:
                raw_items.extend(flashes)
                sources_used.extend(["财联社电报", "新浪财经7x24"])

        elif market == Market.US_STOCK:
            fed_rss = _fetch_rss(
                "https://www.federalreserve.gov/feeds/press_all.xml",
                default_source="Federal Reserve Official",
                limit=15,
            )
            if fed_rss:
                raw_items.extend(fed_rss)
                sources_used.append("Federal Reserve Official")

            us_rss = _fetch_rss(
                "https://news.google.com/rss/search?q=Federal+Reserve+rate+OR+US+tariff+OR+inflation+stock+market&hl=en-US&gl=US&ceid=US:en",
                default_source="Google News US Policy",
                limit=18,
            )
            if us_rss:
                raw_items.extend(us_rss)
                sources_used.append("Google News US Policy")

            for tk in ("SPY", "^GSPC"):
                yf_rows = _fetch_yfinance_news(tk, limit=10)
                if yf_rows:
                    raw_items.extend(yf_rows)
                    sources_used.append(f"Yahoo Finance ({tk})")

        elif market == Market.BTC:
            btc_rss = _fetch_rss(
                "https://news.google.com/rss/search?q=Bitcoin+ETF+OR+SEC+crypto+regulation+OR+strategic+reserve&hl=en-US&gl=US&ceid=US:en",
                default_source="Google News BTC Policy",
                limit=20,
            )
            if btc_rss:
                raw_items.extend(btc_rss)
                sources_used.append("Google News BTC Policy")

            ct_rss = _fetch_rss(
                "https://cointelegraph.com/rss",
                default_source="Cointelegraph",
                limit=18,
            )
            if ct_rss:
                raw_items.extend(ct_rss)
                sources_used.append("Cointelegraph")

            yf_btc = _fetch_yfinance_news("BTC-USD", limit=10)
            if yf_btc:
                raw_items.extend(yf_btc)
                sources_used.append("Yahoo Finance (BTC-USD)")

        elif market == Market.COMMODITY:
            cm_rss = _fetch_rss(
                "https://news.google.com/rss/search?q=Gold+price+OR+WTI+crude+oil+OR+OPEC+OR+silver+copper+commodities&hl=en-US&gl=US&ceid=US:en",
                default_source="Google News Commodities",
                limit=20,
            )
            if cm_rss:
                raw_items.extend(cm_rss)
                sources_used.append("Google News Commodities")
            for tk in ("GC=F", "CL=F"):
                yf_cm = _fetch_yfinance_news(tk, limit=8)
                if yf_cm:
                    raw_items.extend(yf_cm)
                    sources_used.append(f"Yahoo Finance ({tk})")

        # Deduplicate & keep only policy/market-relevant items
        seen_titles: set[str] = set()
        scored_items: list[PolicyItem] = []
        for raw in raw_items:
            norm_key = re.sub(r"\s+", "", raw["title"].lower())[:45]
            if not norm_key or norm_key in seen_titles:
                continue
            seen_titles.add(norm_key)

            item = self.analyzer.analyze_item(
                market=market,
                title=raw["title"],
                summary=raw["summary"],
                source=raw["source"],
                published_at=raw["published_at"],
                url=raw["url"],
            )
            if item.relevance > 0.0:
                scored_items.append(item)

        return self.analyzer.aggregate(market, scored_items, sources_used)

    def fetch_all_markets(self, markets: list[Market] | None = None) -> dict[Market, MarketPolicyAssessment]:
        targets = markets or [Market.A_SHARE, Market.US_STOCK, Market.COMMODITY, Market.BTC]
        return {m: self.fetch_market_policy(m) for m in targets}
