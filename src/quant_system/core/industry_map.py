"""Deterministic industry & sector classification for concentration risk control across A-Share, US Stock, Commodity, and BTC."""

from __future__ import annotations

from quant_system.core.models import Market

# Curated mapping for configured US_STOCK 60 universe
US_STOCK_INDUSTRY_MAP: dict[str, str] = {
    # Broad & Sector ETFs
    "SPY": "美股宽基ETF",
    "QQQ": "美股宽基ETF",
    "IWM": "美股宽基ETF",
    "TLT": "美债宏观ETF",
    "SMH": "半导体与芯片",
    "SOXX": "半导体与芯片",
    "XLE": "能源与核电",
    "XLF": "金融与支付",
    "XLV": "医药与医疗",
    # Mega-cap Tech & AI Platform
    "AAPL": "科技平台巨头",
    "MSFT": "科技平台巨头",
    "GOOGL": "科技平台巨头",
    "AMZN": "科技平台巨头",
    "META": "科技平台巨头",
    "TSLA": "智能汽车与新能源",
    # Semiconductors, Memory & AI Hardware
    "NVDA": "半导体与芯片",
    "AVGO": "半导体与芯片",
    "AMD": "半导体与芯片",
    "TSM": "半导体与芯片",
    "ASML": "半导体与芯片",
    "ARM": "半导体与芯片",
    "MU": "存储与算力硬件",
    "AMAT": "半导体设备",
    "LRCX": "半导体设备",
    "KLAC": "半导体设备",
    "QCOM": "半导体与芯片",
    "MRVL": "半导体与芯片",
    "INTC": "半导体与芯片",
    "SNDK": "存储与算力硬件",
    "WDC": "存储与算力硬件",
    "DELL": "存储与算力硬件",
    "SMCI": "存储与算力硬件",
    "VRT": "存储与算力硬件",
    # Cloud, Enterprise Software & Cybersecurity
    "ORCL": "云计算与企业软件",
    "CRM": "云计算与企业软件",
    "ADBE": "云计算与企业软件",
    "NOW": "云计算与企业软件",
    "PLTR": "云计算与企业软件",
    "SNOW": "云计算与企业软件",
    "DDOG": "云计算与企业软件",
    "SHOP": "云计算与企业软件",
    "CRWD": "网络安全",
    "PANW": "网络安全",
    "NET": "网络安全",
    # Crypto / Fintech
    "COIN": "加密与金融科技",
    "MSTR": "加密与金融科技",
    "HOOD": "加密与金融科技",
    # Consumer & Media
    "NFLX": "互联网与传媒消费",
    "COST": "零售与必选消费",
    "WMT": "零售与必选消费",
    "DIS": "互联网与传媒消费",
    # Financials, Healthcare, Energy & Nuclear
    "JPM": "金融与支付",
    "GS": "金融与支付",
    "V": "金融与支付",
    "BRKB": "金融与支付",
    "LLY": "医药与医疗",
    "UNH": "医药与医疗",
    "CEG": "能源与核电",
    "VST": "能源与核电",
    "XOM": "能源与核电",
}

COMMODITY_INDUSTRY_MAP: dict[str, str] = {
    "XAU": "贵金属",
    "XAG": "贵金属",
    "XPT": "铂族金属",
    "XPD": "铂族金属",
    "XCU": "工业有色",
    "CL": "原油与能源",
    "BZ": "原油与能源",
    "NG": "原油与能源",
}

# Curated core A-share benchmarks, ETFs, and flagship blue-chips
A_SHARE_CURATED_MAP: dict[str, str] = {
    "510300.SH": "宽基ETF",
    "510500.SH": "宽基ETF",
    "159915.SZ": "宽基ETF",
    "512010.SH": "医药生物",
    "512480.SH": "半导体与芯片",
    "600519.SH": "白酒与食品饮料",
    "000858.SZ": "白酒与食品饮料",
    "000568.SZ": "白酒与食品饮料",
    "600809.SH": "白酒与食品饮料",
    "300750.SZ": "新能源与锂电",
    "002594.SZ": "汽车与智驾",
    "601012.SH": "新能源与锂电",
    "601318.SH": "保险与券商",
    "600030.SH": "保险与券商",
    "300059.SZ": "保险与券商",
    "600036.SH": "银行",
    "601398.SH": "银行",
    "601288.SH": "银行",
    "000001.SZ": "银行",
    "601166.SH": "银行",
    "688981.SH": "半导体与芯片",
    "688041.SH": "半导体与芯片",
    "688256.SH": "半导体与芯片",
    "002371.SZ": "半导体与芯片",
    "603501.SH": "半导体与芯片",
    "300308.SZ": "算力与光通信",
    "300502.SZ": "算力与光通信",
    "601138.SH": "算力与光通信",
    "000977.SZ": "算力与光通信",
    "603019.SH": "算力与光通信",
    "002230.SZ": "计算机与AI软件",
    "600276.SH": "医药生物",
    "300760.SZ": "医药生物",
    "603259.SH": "医药生物",
    "601899.SH": "有色金属与黄金",
    "600547.SH": "有色金属与黄金",
    "601088.SH": "煤炭与石油石化",
    "601857.SH": "煤炭与石油石化",
    "600900.SH": "电力与公用事业",
    "000333.SZ": "家电与消费",
    "000651.SZ": "家电与消费",
}

A_SHARE_NAME_KEYWORDS: list[tuple[tuple[str, ...], str]] = [
    (("半导体", "芯片", "微电", "集成", "晶圆", "光刻", "存储", "封测", "硅"), "半导体与芯片"),
    (("光迅", "新易盛", "际旭创", "通信", "光纤", "服务器", "算力", "电信", "联通", "移动"), "算力与光通信"),
    (("软件", "信息", "科技", "网络", "数据", "智能", "云", "计算机", "网安"), "计算机与AI软件"),
    (("银行",), "银行"),
    (("证券", "保险", "期货", "信托", "金融"), "保险与券商"),
    (("药", "生物", "医疗", "诊断", "健康", "眼科", "牙", "疫苗"), "医药生物"),
    (("酒", "乳", "食品", "饮料", "味", "牧", "猪", "粮"), "白酒与食品饮料"),
    (("锂", "光伏", "风电", "储能", "电池", "电源", "太阳能", "新能"), "新能源与锂电"),
    (("汽车", "客车", "重汽", "轮胎", "汽配", "智驾"), "汽车与智驾"),
    (("黄金", "铜", "铝", "钨", "钼", "稀土", "钴", "镍", "矿", "有色", "锡"), "有色金属与黄金"),
    (("煤", "石油", "石化", "燃气", "油服", "海油"), "煤炭与石油石化"),
    (("电力", "水电", "核电", "火电", "电网", "能源", "环保", "水务"), "电力与公用事业"),
    (("航空", "航天", "军工", "船舶", "防务", "兵器", "雷达"), "军工与高端制造"),
    (("机械", "重工", "机器人", "装备", "电机", "轴承", "自动化", "激光"), "高端装备制造"),
    (("化工", "化学", "新材", "材料", "玻纤", "氟", "钛", "塑料", "化纤"), "化工与新材料"),
    (("电子", "光电", "精密", "面板", "显示", "声学", "连接器"), "消费电子"),
    (("家电", "电器", "家居", "服装", "纺织", "商贸", "零售", "百货", "免税", "旅游"), "家电与消费"),
    (("传媒", "影视", "游戏", "出版", "文化", "广告"), "传媒与游戏"),
    (("建筑", "工程", "路桥", "水利", "铁建", "交建", "中铁"), "建筑与基建"),
    (("地产", "置业", "城投", "水泥", "玻璃", "建材"), "地产与建材"),
    (("港口", "航运", "高速", "铁路", "物流", "机场", "快递"), "交通运输"),
]


def resolve_symbol_industry(
    market: Market | str,
    symbol: str,
    *,
    name: str = "",
    raw_industry: str = "",
) -> str:
    """Return a clean, deterministic industry/sector bucket for concentration checks and UI display."""
    raw = (raw_industry or "").strip()
    if raw and raw.lower() not in {"", "nan", "none", "unknown", "-"}:
        return raw

    m_key = market.value if isinstance(market, Market) else str(market).upper()
    sym = symbol.strip().upper()

    if m_key == Market.BTC.value:
        return "加密核心资产"
    if m_key == Market.COMMODITY.value:
        base = sym.split("-")[0].split("/")[0]
        return COMMODITY_INDUSTRY_MAP.get(base, "大宗商品")
    if m_key == Market.US_STOCK.value:
        base = sym.split("-")[0].split("/")[0]
        return US_STOCK_INDUSTRY_MAP.get(base, "美股龙头")

    # A_SHARE classification
    if sym in A_SHARE_CURATED_MAP:
        return A_SHARE_CURATED_MAP[sym]

    code = sym.split(".")[0]
    nm = (name or "").strip()
    if code.startswith(("51", "56", "58", "15", "16")):
        for kws, label in A_SHARE_NAME_KEYWORDS:
            if any(k in nm for k in kws):
                return label
        return "ETF基金"

    if nm:
        for kws, label in A_SHARE_NAME_KEYWORDS:
            if any(k in nm for k in kws):
                return label

    # When neither raw_industry, curated map, nor stock name is provided (e.g. unnamed synthetic test tickers),
    # keep distinct per-symbol bucket to avoid spurious collisions; real stocks carry `name` in universe.parquet.
    return f"A股未标注({sym})"
