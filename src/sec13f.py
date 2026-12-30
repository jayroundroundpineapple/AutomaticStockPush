"""13F 全量季度画像：顶级机构「新建仓 / 加仓 / 本期未再出现」+ 多家同向共振。

设计说明（改代码前先读这几条，都是踩过的坑）：

1. CUSIP → Ticker 只对「要展示在卡片上的行」做映射，而不是全表。巴菲特的表几百行、
   桥水上千行，全表映射会让 OpenFIGI 免费档直接超限。映射结果按 CUSIP 落盘缓存，
   每季只补新增的那批；查不到就退化为发行人名，绝不静默丢行。
2. 拆股不能用「市值 / 单价」反推 —— value 是季末市值、shares 是季末股数，
   implied_price = value / shares，拆股后价格和股数同时变，两个未知一个方程，
   数学上分解不出来。这里用「跨机构股数一致性」判定：同一 CUSIP 上多数机构股数
   同时变成 k 倍、而市值基本没动 → 判定 k:1 拆股。只用 13F 自己的数据，无外部依赖。
3. 方向用股数（拆股校正后）判断，幅度用权重变化排序。用股数百分比排幅度会让
   「0.2% 仓位翻倍」排到「5% 仓位加仓 30%」前面。
4. 13F 里「消失」不等于清仓：可能转成掉期/CFD（13F 不覆盖）、提交 13F-NT（无持仓
   申报）、基金清盘、或换了个没映射上的 CUSIP。文案必须是「本期未再出现」。
5. 宽基 ETF / 指数类一律过滤。桥水那种千标的表，不过滤会吐出几百条「新建仓」，
   全是 IVV/VOO 这类，用户只会觉得在刷屏。
6. 13F 只覆盖美股多头（含 ADR），不含港股、A 股、空头、期货、外汇。这是硬边界，
   报告里必须写清楚，否则用户会以为能看到大佬的全部仓位。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable
from xml.etree import ElementTree as ET

from src.analyzer import SmartSignal
from src.http_utils import get_ssl_context
from src.sec_client import SecClient

CST = timezone(timedelta(hours=8))

# 常见拆股比例。只认这些整数倍，避免把「加仓 1.23 倍」误判成拆股。
SPLIT_FACTORS: tuple[float, ...] = (2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0, 15.0, 20.0, 25.0, 30.0)

# 宽基 / 指数 / 主题 ETF 关键词：命中即从个股卡片里剔除（只影响展示）。
# 只放「不会出现在任何上市公司名字里」的品牌词 —— 误杀一个真实持仓（比如把
# Charles Schwab、Northern Trust 当成 ETF 过滤掉）比漏掉一个 ETF 严重得多。
ETF_NAME_KWS: tuple[str, ...] = (
    "ETF",
    "EXCHANGE TRADED",
    "ISHARES",
    "SPDR",
    "PROSHARES",
    "WISDOMTREE",
    "GLOBAL X",
    "DIREXION",
    "XTRACKERS",
    "VANGUARD",
    "INDEX FUND",
    "TOTAL MARKET",
    "MONEY MARKET",
)

ETF_TICKERS: frozenset[str] = frozenset(
    {
        "SPY", "QQQ", "QQQM", "VOO", "IVV", "VTI", "IWM", "DIA", "MDY", "RSP",
        "EEM", "EFA", "VEA", "VWO", "IEFA", "IEMG", "ACWI", "VT",
        "TLT", "IEF", "SHY", "AGG", "BND", "LQD", "HYG", "JNK", "TIP",
        "GLD", "IAU", "SLV", "USO", "UNG", "DBC",
        "XLE", "XLK", "XLF", "XLV", "XLI", "XLP", "XLY", "XLU", "XLB", "XLRE", "XLC",
        "SMH", "SOXX", "XBI", "IBB", "GDX", "GDXJ", "ARKK", "ARKW", "ARKG", "ARKF",
        "TQQQ", "SQQQ", "SPXL", "SPXS", "UVXY", "VXX", "VIXY",
    }
)

_KIND_NEW = "new"
_KIND_ADD = "add"
_KIND_TRIM = "trim"
_KIND_EXIT = "exit"


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #


@dataclass
class Holding:
    """informationTable 的一行（普通股按 cusip|class 聚合，期权只进 options 池）。"""

    cusip: str
    issuer: str
    klass: str
    shares: float = 0.0
    value: float = 0.0


@dataclass
class Row:
    """一家机构在一个标的上的一次变动。"""

    cusip: str
    klass: str
    issuer: str
    kind: str
    weight_now: float = 0.0
    weight_prev: float = 0.0
    value_now: float = 0.0
    value_prev: float = 0.0
    shares_now: float = 0.0
    shares_prev: float = 0.0
    shares_pct: float | None = None
    flow_value: float = 0.0
    flow_pct: float = 0.0
    suspect_split: bool = False
    option_value: float = 0.0
    ticker: str = ""
    display: str = ""

    @property
    def dweight(self) -> float:
        return self.weight_now - self.weight_prev


@dataclass
class FundDiff:
    """一家机构的季度变动。"""

    cik: str
    name: str
    layer: str
    period: str = ""
    prev_period: str = ""
    filed: str = ""
    url: str = ""
    total: float = 0.0
    new: list[Row] = field(default_factory=list)
    add: list[Row] = field(default_factory=list)
    trim: list[Row] = field(default_factory=list)
    exit: list[Row] = field(default_factory=list)
    top_now: list[Row] = field(default_factory=list)
    note: str = ""
    error: str = ""
    stale: bool = False
    filing_versions: list[str] = field(default_factory=list)


@dataclass
class ResonanceRow:
    """同一标的被多家机构同向操作。"""

    cusip: str
    ticker: str
    display: str
    buyers: list[str] = field(default_factory=list)
    sellers: list[str] = field(default_factory=list)
    value_buy: float = 0.0
    value_sell: float = 0.0
    dweight_buy: float = 0.0
    weight_buy: float = 0.0
    option_value: float = 0.0


@dataclass
class ThirteenFProfile:
    period: str = ""
    prev_period: str = ""
    generated_at: str = ""
    funds: list[FundDiff] = field(default_factory=list)
    resonance: list[ResonanceRow] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    ai_lines: list[str] = field(default_factory=list)
    signals: list[SmartSignal] = field(default_factory=list)
    fresh_ciks: list[str] = field(default_factory=list)
    resonance_min: int = 3
    max_detail_funds: int = 8

    @property
    def rendered_funds(self) -> list[FundDiff]:
        return [f for f in self.funds if f.layer == "a"]

    @property
    def empty(self) -> bool:
        return not any(f.period for f in self.funds)


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


def now_cst() -> datetime:
    return datetime.now(CST)


def _money(value: float) -> str:
    v = float(value or 0.0)
    if abs(v) >= 1e9:
        return f"${v / 1e9:.2f}B"
    if abs(v) >= 1e7:
        return f"${v / 1e6:.0f}M"
    if abs(v) >= 1e6:
        return f"${v / 1e6:.1f}M"
    return f"${v / 1e3:.0f}K"


def _pct(value: float) -> str:
    return f"{value:+.2f}pct"


def _quarter_label(period: str) -> str:
    try:
        d = datetime.fromisoformat(period).date()
    except ValueError:
        return period
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def quarter_label(period: str) -> str:
    """对外暴露的季度标签，如 2026Q3。"""
    return _quarter_label(period)


def _quarter_window(period: str) -> tuple[str, str]:
    """返回报告期所属季度的起止日，如 ('2026-07-01', '2026-09-30')。"""
    try:
        end = datetime.fromisoformat(period).date()
    except ValueError:
        return "", ""
    q_start_month = ((end.month - 1) // 3) * 3 + 1
    start = end.replace(month=q_start_month, day=1)
    return start.isoformat(), end.isoformat()


def _display_ticker(ticker: str, issuer: str) -> str:
    if ticker:
        return ticker
    name = re.sub(r"\s+", " ", str(issuer or "")).strip()
    name = re.sub(r"\b(INC|CORP|CORPORATION|CO|LTD|PLC|NV|SA|AG|HOLDINGS?|GROUP|CL [A-Z])\b\.?$", "", name)
    clean = (name.strip() or "未映射").title()[:28]
    return f"{clean}（未映射美股代码）"


# --------------------------------------------------------------------------- #
# CUSIP → 股票代码（OpenFIGI + 本地缓存）
# --------------------------------------------------------------------------- #


_US_EXCH_CODES = frozenset({"US", "UN", "UW", "UQ", "UA", "UP", "UR", "UF"})
_CORP_SUFFIX_RE = re.compile(
    r"\b(INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|NV|LP|LLC|SA|AG|SE|"
    r"HOLDINGS?|GROUP|INDUSTRIES|ADR|ADS|SPON(?:SORED)?|SP|DEPOSITARY|THE|OF)\b\.?"
)


def _normalize_company_title(title: str) -> str:
    clean = re.sub(r"\s*/[A-Z0-9]+/?\s*$", "", str(title or "").upper())
    clean = re.sub(r"[^A-Z0-9 ]+", " ", clean)
    clean = _CORP_SUFFIX_RE.sub(" ", clean)
    return re.sub(r"\s+", " ", clean).strip()


def _build_sec_name_index(raw_tickers: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Build {normalized_company_name: canonical_us_ticker} preferring primary tickers over OTC variants."""
    candidates: dict[str, list[str]] = {}
    for row in raw_tickers.values():
        tk = re.sub(r"[^A-Z0-9.\-]", "", str(row.get("ticker") or "").upper())
        key = _normalize_company_title(str(row.get("title") or ""))
        if not tk or not key or len(key) < 3:
            continue
        # Skip 5-letter OTC/foreign ADR suffixes like BAMGF when ranking primary listings
        if len(tk) == 5 and tk.endswith(("F", "Y", "Q")):
            continue
        candidates.setdefault(key, []).append(tk)
    out: dict[str, str] = {}
    for key, tks in candidates.items():
        # Prefer shortest canonical symbol when multiple classes exist cleanly
        uniq = sorted(set(tks), key=lambda t: (len(t), t))
        if uniq:
            out[key] = uniq[0]
    return out


class CusipMapper:
    """OpenFIGI 免费档的批量映射器，带落盘缓存与失败降级。

    免费档限制：每分钟约 25 次请求、每次最多 10 个 CUSIP。把「只映射卡片行」
    和「缓存命中不重复查」两条做上之后，每季新增的查询量通常在一两百个以内。
    """

    ENDPOINT = "https://api.openfigi.com/v3/mapping"
    BATCH = 10
    BATCH_WITH_KEY = 50

    def __init__(
        self,
        cache: dict[str, Any] | None = None,
        api_key: str = "",
        min_interval_sec: float = 0.0,
        timeout: int = 25,
    ) -> None:
        self.cache: dict[str, Any] = cache if cache is not None else {}
        self.api_key = (api_key or "").strip()
        self.min_interval_sec = min_interval_sec if min_interval_sec > 0 else (0.35 if self.api_key else 2.6)
        self.timeout = timeout
        self._last_ts = 0.0
        self.requests = 0
        self.dirty = False

    @property
    def batch_size(self) -> int:
        return self.BATCH_WITH_KEY if self.api_key else self.BATCH

    def _throttle(self) -> None:
        gap = time.monotonic() - self._last_ts
        if gap < self.min_interval_sec:
            time.sleep(self.min_interval_sec - gap)
        self._last_ts = time.monotonic()

    def _post(self, payload: list[dict[str, str]]) -> list[dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["X-OPENFIGI-APIKEY"] = self.api_key
        req = urllib.request.Request(self.ENDPOINT, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout, context=get_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def map_many(self, cusips: list[str]) -> dict[str, dict[str, Any]]:
        """返回 {cusip: {"ticker","name","type"}}；未命中也会写入空值缓存，避免反复重查。"""
        wanted: list[str] = []
        for c in dict.fromkeys(cusips):
            if not c:
                continue
            cached = self.cache.get(c)
            if not isinstance(cached, dict):
                wanted.append(c)
            elif cached.get("ticker") and cached.get("exch") and cached.get("exch") not in _US_EXCH_CODES:
                wanted.append(c)
        step = max(1, self.batch_size)
        for start in range(0, len(wanted), step):
            chunk = wanted[start:start + step]
            self._throttle()
            self.requests += 1
            try:
                resp = self._post([{"idType": "ID_CUSIP", "idValue": c} for c in chunk])
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
                # 限流或网络异常：整批标记为待重试（不写缓存），报告继续，缺的行走发行人名。
                print(f"[13F] OpenFIGI 请求失败：{type(exc).__name__}: {exc}", file=sys.stderr)
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    time.sleep(12)
                continue
            for cusip, item in zip(chunk, resp or []):
                self.cache[cusip] = _pick_figi_entry(cusip, item)
                self.dirty = True
        out: dict[str, dict[str, Any]] = {}
        for cusip in cusips:
            entry = self.cache.get(cusip)
            if isinstance(entry, dict):
                if entry.get("exch") and entry.get("exch") not in _US_EXCH_CODES:
                    out[cusip] = {"ticker": "", "name": entry.get("name", ""), "type": entry.get("type", ""), "exch": "", "reason": "non_us_listing"}
                else:
                    out[cusip] = entry
        return out

    def unresolved(self) -> int:
        return sum(1 for v in self.cache.values() if isinstance(v, dict) and not v.get("ticker"))


def _pick_figi_entry(cusip: str, item: dict[str, Any]) -> dict[str, Any]:
    """一个 CUSIP 常返回多个挂牌地（本地 + ADR + 海外），严禁退回德国/伦敦等非美股代码。"""
    rows = item.get("data") if isinstance(item, dict) else None
    if not rows:
        return {"ticker": "", "name": "", "type": "", "exch": "", "reason": "not_found"}
    best: dict[str, Any] | None = None
    best_score = -1
    fallback_eq: dict[str, Any] | None = None
    for row in rows:
        if str(row.get("marketSector") or "") != "Equity":
            continue
        if fallback_eq is None:
            fallback_eq = row
        exch = str(row.get("exchCode") or "").upper()
        if exch not in _US_EXCH_CODES:
            continue
        sec_type = str(row.get("securityType2") or row.get("securityType") or "")
        score = 4 if exch == "US" else 2
        if sec_type in {"Common Stock", "ADR", "REIT", "Depositary Receipt"}:
            score += 2
        if str(row.get("ticker") or ""):
            score += 1
        if score > best_score:
            best, best_score = row, score
    if best is None:
        if fallback_eq is not None:
            return {
                "ticker": "",
                "name": str(fallback_eq.get("name") or ""),
                "type": str(fallback_eq.get("securityType2") or fallback_eq.get("securityType") or ""),
                "exch": "",
                "reason": "non_us_listing",
            }
        return {"ticker": "", "name": "", "type": "", "exch": "", "reason": "non_equity"}
    return {
        "ticker": re.sub(r"[^A-Z0-9.\-]", "", str(best.get("ticker") or "").upper()),
        "name": str(best.get("name") or ""),
        "type": str(best.get("securityType2") or best.get("securityType") or ""),
        "exch": str(best.get("exchCode") or "").upper(),
    }


def _name_mapper_fallback(cusips: list[str], table: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """OpenFIGI 不可用时的兜底：不猜，只标未映射，让卡片退回发行人名展示。"""
    return {c: table.get(c, {"ticker": "", "name": "", "type": ""}) for c in cusips}


# --------------------------------------------------------------------------- #
# 13F 解析
# --------------------------------------------------------------------------- #


def _tag(node: ET.Element) -> str:
    return node.tag.split("}")[-1]


def parse_information_table(
    client: SecClient, cik: str, accession: str
) -> tuple[dict[str, Holding], dict[str, float], float]:
    """解析一份 13F-HR 的 informationTable。

    返回 (普通股持仓 {cusip|class: Holding}, 期权名义敞口 {cusip: value}, 组合总市值)。
    期权行不进个股卡片，但计入 total，保证权重分母与 SEC 一致。
    """
    idx = client.fetch_filing_index_json(cik, accession)
    names = [
        str(i.get("name") or "")
        for i in idx.get("directory", {}).get("item", [])
        # 有的申报人把文件命名成 Q3202613F.XML（大写扩展名），大小写敏感会直接漏掉整份表
        if str(i.get("name") or "").lower().endswith(".xml") and "primary_doc" not in str(i.get("name") or "").lower()
    ]
    holdings: dict[str, Holding] = {}
    options: dict[str, float] = {}
    total = 0.0
    found = False
    for name in names:
        txt = client.get_text(client.build_archive_url(cik, accession, name))
        if "informationTable" not in txt and "infoTable" not in txt:
            continue
        found = True
        root = ET.fromstring(txt)
        for item in root:
            issuer = cusip = klass = share_type = put_call = ""
            value = shares = 0.0
            for child in item:
                tag = _tag(child)
                if tag == "nameOfIssuer":
                    issuer = (child.text or "").strip().upper()
                elif tag == "cusip":
                    cusip = (child.text or "").strip().upper()
                elif tag == "titleOfClass":
                    klass = (child.text or "").strip().upper()
                elif tag == "value":
                    value = _to_float(child.text)
                elif tag == "putCall":
                    put_call = (child.text or "").strip().upper()
                elif tag == "shrsOrPrnAmt":
                    for sub in child:
                        if _tag(sub) == "sshPrnamt":
                            shares = _to_float(sub.text)
                        elif _tag(sub) == "sshPrnamtType":
                            share_type = (sub.text or "").strip().upper()
            total += value
            if not cusip:
                continue
            if put_call:
                options[cusip] = options.get(cusip, 0.0) + value
                continue
            # PRN = 债券面值，SKIP 掉，避免把债的"股数"混进股数变动
            if share_type and share_type != "SH":
                continue
            key = f"{cusip}|{klass}"
            row = holdings.get(key)
            if row is None:
                holdings[key] = Holding(cusip=cusip, issuer=issuer, klass=klass, shares=shares, value=value)
            else:
                row.shares += shares
                row.value += value
    if not found:
        raise ValueError("13F 持仓表未取到")
    holdings, options, total = _normalize_units(holdings, options, total)
    return holdings, options, total


def _normalize_units(
    holdings: dict[str, Holding], options: dict[str, float], total: float
) -> tuple[dict[str, Holding], dict[str, float], float]:
    """少数申报人把 value 按「千美元」填报（SEC 规定是美元），会让组合市值变成 1/1000。

    判定不看总额（小家族办公室总额本来就小），而看隐含单价：13F 每行都有
    value 和 shares，value/shares 就是季末单价。中位单价低于 0.2 美元（美股主板
    几乎没有这个价位的票），而 ×1000 之后落在 1~5000 美元的合理区间，才认定是
    千美元口径。门槛压到 0.2 而不是 1，是为了不把真实持有仙股的小组合放大 1000 倍。
    """
    prices = sorted(
        h.value / h.shares for h in holdings.values() if h.shares > 0 and h.value > 0
    )
    if len(prices) < 3:
        return holdings, options, total
    mid = prices[len(prices) // 2]
    if mid >= 0.2 or not (1.0 <= mid * 1000 <= 5000):
        return holdings, options, total
    for hold in holdings.values():
        hold.value *= 1000
    for cusip in list(options):
        options[cusip] *= 1000
    return holdings, options, total * 1000


def _to_float(text: str | None) -> float:
    try:
        return float(str(text or "0").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def load_fund_periods(client: SecClient, cik: str) -> dict[str, list[tuple[str, str, str]]]:
    """按报告期归集 13F-HR / 13F-HR-A：{period: [(form, filing_date, accession)]}。"""
    sub = client.get_submissions(cik)
    recent = (sub.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    periods: dict[str, list[tuple[str, str, str]]] = {}
    for i, form in enumerate(forms):
        if str(form) not in {"13F-HR", "13F-HR/A"}:
            continue
        period = str(_col(recent, "reportDate", i) or "")[:10]
        if not period:
            continue
        periods.setdefault(period, []).append(
            (str(form), str(_col(recent, "filingDate", i) or "")[:10], str(_col(recent, "accessionNumber", i) or ""))
        )
    return periods


def _col(rec: dict[str, Any], key: str, i: int) -> Any:
    seq = rec.get(key) or []
    return seq[i] if i < len(seq) else ""


def _pick_entries(periods: dict[str, list[tuple[str, str, str]]]) -> tuple[tuple[str, str, str] | None, tuple[str, str, str] | None, str]:
    """挑最新一期与其上一期（只用 13F-HR 原始申报，修订件不能当完整基准）。

    返回 ((period, filed, accession) | None, 同左, 备注)。
    """
    originals: dict[str, tuple[str, str, str]] = {}
    notes: list[str] = []
    for period, rows in periods.items():
        plain = [r for r in rows if r[0] == "13F-HR"]
        if not plain:
            continue
        if len(plain) > 1:
            notes.append("同一报告期有多次原始申报")
        _, filed, accession = max(plain, key=lambda r: r[1])
        originals[period] = (period, filed, accession)
    if not originals:
        return None, None, "无 13F-HR 原始申报"
    ordered = sorted(originals, reverse=True)
    latest = originals[ordered[0]]
    prev = originals[ordered[1]] if len(ordered) > 1 else None
    # 更新的一期只有修订件（没有原始申报）时，只能退回上一期做完整基准，但必须说明。
    newer = [p for p in periods if p > ordered[0] and all(r[0] == "13F-HR/A" for r in periods[p])]
    if newer:
        notes.append(f"{max(newer)} 只有修订申报，完整基准待补，本期按 {ordered[0]} 口径出图")
    elif any(r[0] == "13F-HR/A" for r in periods.get(ordered[0], [])):
        notes.append("本期含修订申报，与上期的口径可能不完全一致")
    return latest, prev, "；".join(notes)


# --------------------------------------------------------------------------- #
# 拆股识别（跨机构股数一致性）
# --------------------------------------------------------------------------- #


def detect_splits(pairs: list[tuple[dict[str, Holding], dict[str, Holding]]]) -> dict[str, float]:
    """识别本期发生的拆股/并股，返回 {cusip: k}，k 表示「上期股数 × k = 本期股数」。

    判定：同一 CUSIP 上足够多的机构股数同时变成 k 倍（k 为常见拆股比例），
    而这些机构的市值合计基本不变（0.6~1.7 倍）。价格本身的涨跌只影响市值那一侧，
    不影响「股数整齐变成整数倍」这个特征。
    """
    samples: dict[str, list[tuple[float, float]]] = {}
    for cur, prev in pairs:
        for key, hold in cur.items():
            base = prev.get(key)
            if base is None or base.shares <= 0 or hold.shares <= 0 or base.value <= 0:
                continue
            samples.setdefault(hold.cusip, []).append((hold.shares / base.shares, hold.value / base.value))
    out: dict[str, float] = {}
    for cusip, rows in samples.items():
        if len(rows) < 2:
            continue
        share_ratio = median([r[0] for r in rows])
        value_ratio = median([r[1] for r in rows])
        if share_ratio <= 1.5 or not (0.6 <= value_ratio <= 1.7):
            continue
        for factor in SPLIT_FACTORS:
            if abs(share_ratio / factor - 1) <= 0.02:
                out[cusip] = factor
                break
    return out


def _looks_like_split(share_ratio: float, value_ratio: float) -> bool:
    """单机构样本的弱判据：股数像是整齐放大了，但市值没跟着放大。"""
    if share_ratio <= 1.5 or not (0.6 <= value_ratio <= 1.7):
        return False
    return any(abs(share_ratio / f - 1) <= 0.03 for f in SPLIT_FACTORS)


# --------------------------------------------------------------------------- #
# 机构池
# --------------------------------------------------------------------------- #


def resolve_funds(cfg: dict[str, Any], tcfg: dict[str, Any]) -> list[tuple[str, str, str, bool]]:
    """返回 [(cik, name, layer, track_13f_flag)]。

    A 层默认取 watchlist 里 `track_13f_holdings` 的机构（逐家出卡），
    B 层取 thirteen_f.json 的 `funds_b`（只进共振计数，不占篇幅）。
    """
    max_funds = int(tcfg.get("max_funds", 40) or 40)
    out: list[tuple[str, str, str, bool]] = []
    seen: set[str] = set()

    if str(tcfg.get("funds_a_mode") or "watchlist") == "explicit":
        for item in tcfg.get("funds_a") or []:
            cik = str(item.get("cik") or "").zfill(10)
            if cik.strip("0") and cik not in seen:
                seen.add(cik)
                out.append((cik, str(item.get("name") or cik), "a", True))
    else:
        for item in cfg.get("elite_ciks") or []:
            if not item.get("track_13f_holdings"):
                continue
            cik = str(item.get("cik") or "").zfill(10)
            if cik.strip("0") and cik not in seen:
                seen.add(cik)
                out.append((cik, str(item.get("name") or cik).split(" (")[0].strip(), "a", True))

    for item in tcfg.get("funds_b") or []:
        cik = str(item.get("cik") or "").zfill(10)
        if not cik.strip("0") or cik in seen:
            continue
        seen.add(cik)
        out.append((cik, str(item.get("name") or cik).split(" (")[0].strip(), "b", False))

    return out[:max_funds]


# --------------------------------------------------------------------------- #
# Diff
# --------------------------------------------------------------------------- #


def _is_fund_like(holding: Holding, mapped: dict[str, Any] | None) -> bool:
    ticker = str((mapped or {}).get("ticker") or "").upper()
    if ticker in ETF_TICKERS:
        return True
    sec_type = str((mapped or {}).get("type") or "")
    if sec_type in {"ETP", "Mutual Fund", "Closed-End Fund", "Unit Investment Trust"}:
        return True
    name = f"{holding.issuer} {str((mapped or {}).get('name') or '')}".upper()
    return any(kw in name for kw in ETF_NAME_KWS)


def diff_fund(
    cik: str,
    name: str,
    layer: str,
    current: dict[str, Holding],
    total: float,
    *,
    period: str,
    prev_period: str = "",
    filed: str = "",
    url: str = "",
    prev: dict[str, Holding] | None = None,
    prev_total: float = 0.0,
    splits: dict[str, float] | None = None,
    options: dict[str, float] | None = None,
    note: str = "",
) -> FundDiff:
    """把两份持仓表 diff 成 new / add / trim / exit 四桶（未排序、未过滤）。"""
    splits = splits or {}
    options = options or {}
    out = FundDiff(
        cik=cik,
        name=name,
        layer=layer,
        period=period,
        prev_period=prev_period,
        filed=filed,
        url=url,
        total=total,
        note=note,
    )
    if total <= 0:
        out.note = out.note or "组合总市值为 0，无法计算权重"
        return out

    # 没有上期基准：只给「本期持仓 Top」，绝不臆造「新建仓」
    if prev is None or prev_total <= 0:
        ranked = sorted(current.values(), key=lambda h: h.value, reverse=True)
        for hold in ranked:
            out.top_now.append(
                Row(
                    cusip=hold.cusip,
                    klass=hold.klass,
                    issuer=hold.issuer,
                    kind="hold",
                    weight_now=hold.value / total * 100,
                    value_now=hold.value,
                    shares_now=hold.shares,
                    option_value=options.get(hold.cusip, 0.0),
                )
            )
        out.note = out.note or "上期基准未取到，本期只展示持仓分布，不做增减判断"
        return out

    for key, hold in current.items():
        weight_now = hold.value / total * 100
        base = prev.get(key)
        option_value = options.get(hold.cusip, 0.0)
        if base is None:
            out.new.append(
                Row(
                    cusip=hold.cusip,
                    klass=hold.klass,
                    issuer=hold.issuer,
                    kind=_KIND_NEW,
                    weight_now=weight_now,
                    value_now=hold.value,
                    shares_now=hold.shares,
                    option_value=option_value,
                )
            )
            continue
        weight_prev = base.value / prev_total * 100
        factor = splits.get(hold.cusip, 1.0)
        prev_shares_adj = base.shares * factor
        share_ratio = (hold.shares / prev_shares_adj) if prev_shares_adj > 0 else 1.0
        value_ratio = (hold.value / base.value) if base.value > 0 else 1.0
        # 净买入金额 = 净增股数 × 本期单价。权重变化是零和的（全部行加起来恒为 0），
        # 拿它排幅度会系统性偏袒小仓位，所以排序用「占期初组合的比例」这个绝对量。
        price_now = (hold.value / hold.shares) if hold.shares > 0 else 0.0
        flow_value = (hold.shares - prev_shares_adj) * price_now
        row = Row(
            cusip=hold.cusip,
            klass=hold.klass,
            issuer=hold.issuer,
            kind=_KIND_ADD if share_ratio > 1.02 else (_KIND_TRIM if share_ratio < 0.98 else ""),
            weight_now=weight_now,
            weight_prev=weight_prev,
            value_now=hold.value,
            value_prev=base.value,
            shares_now=hold.shares,
            shares_prev=prev_shares_adj,
            shares_pct=(share_ratio - 1) * 100,
            flow_value=flow_value,
            flow_pct=flow_value / prev_total * 100,
            option_value=option_value,
        )
        # 没有跨机构共识、但股数整齐翻倍且市值没动 → 大概率也是拆股，只是这一期只有它持有。
        # 这种情况不给百分比，避免出现「+900% 加仓」这种假信号。
        if hold.cusip not in splits and _looks_like_split(share_ratio, value_ratio) and abs(row.dweight) < 1.5:
            row.suspect_split = True
            row.shares_pct = None
            row.kind = ""
        if not row.kind:
            continue
        (out.add if row.kind == _KIND_ADD else out.trim).append(row)

    for key, base in prev.items():
        if key in current or base.value <= 0:
            continue
        out.exit.append(
            Row(
                cusip=base.cusip,
                klass=base.klass,
                issuer=base.issuer,
                kind=_KIND_EXIT,
                weight_prev=base.value / prev_total * 100,
                value_prev=base.value,
                shares_prev=base.shares,
                option_value=options.get(base.cusip, 0.0),
            )
        )
    return out


# --------------------------------------------------------------------------- #
# 过滤 / 排序 / 共振
# --------------------------------------------------------------------------- #


def _passes_threshold(row: Row, tcfg: dict[str, Any], *, use_prev: bool = False) -> bool:
    min_weight = float(tcfg.get("min_weight_pct", 0.5) or 0.0)
    min_value = float(tcfg.get("min_value_usd", 25_000_000) or 0.0)
    weight = row.weight_prev if use_prev else row.weight_now
    value = row.value_prev if use_prev else row.value_now
    return weight >= min_weight or value >= min_value


def _finalize(
    diff: FundDiff,
    mapping: dict[str, dict[str, Any]],
    tcfg: dict[str, Any],
) -> FundDiff:
    top_n = int(tcfg.get("top_n", 5) or 5)

    def decorate(row: Row) -> Row:
        mapped = mapping.get(row.cusip) or {}
        row.ticker = str(mapped.get("ticker") or "")
        row.display = _display_ticker(row.ticker, row.issuer)
        return row

    def keep(rows: list[Row], *, use_prev: bool) -> list[Row]:
        out = []
        for row in rows:
            if _is_fund_like(Holding(cusip=row.cusip, issuer=row.issuer, klass=row.klass), mapping.get(row.cusip)):
                continue
            if not _passes_threshold(row, tcfg, use_prev=use_prev):
                continue
            out.append(decorate(row))
        return out

    diff.new = keep(diff.new, use_prev=False)
    diff.add = keep(diff.add, use_prev=False)
    diff.trim = keep(diff.trim, use_prev=False)
    diff.exit = keep(diff.exit, use_prev=True)

    diff.new.sort(key=lambda r: r.value_now, reverse=True)
    diff.add.sort(key=lambda r: r.flow_pct, reverse=True)
    diff.trim.sort(key=lambda r: r.flow_pct)
    diff.exit.sort(key=lambda r: r.value_prev, reverse=True)

    diff.new = diff.new[:top_n]
    diff.add = diff.add[:top_n]
    diff.trim = diff.trim[:top_n]
    diff.exit = diff.exit[:top_n]
    if diff.top_now:
        diff.top_now = [
            decorate(r) for r in diff.top_now
            if not _is_fund_like(Holding(cusip=r.cusip, issuer=r.issuer, klass=r.klass), mapping.get(r.cusip))
            and _passes_threshold(r, tcfg)
        ][:top_n]
    return diff


def build_resonance(
    diffs: list[FundDiff],
    tcfg: dict[str, Any],
    ref_period: str = "",
) -> list[ResonanceRow]:
    """按标的汇总「谁在买 / 谁在卖」，只保留 ≥N 家同向的。

    这是扩机构池唯一的真实收益：单个大佬可能是错的，「7 家同季新建」才有统计意义。
    「同季」是硬条件：还在用上一季数据的机构不能算进本季共振。
    """
    min_funds = int(tcfg.get("resonance_min_funds", 3) or 3)
    min_value = float(tcfg.get("resonance_min_value_usd", 100_000_000) or 0.0)
    rows: dict[str, ResonanceRow] = {}
    for diff in diffs:
        if ref_period and diff.period != ref_period:
            continue
        for kind, bucket in (("buy", diff.new), ("buy", diff.add), ("sell", diff.exit), ("sell", diff.trim)):
            for row in bucket:
                if not row.ticker:
                    continue
                entry = rows.get(row.cusip)
                if entry is None:
                    entry = ResonanceRow(
                        cusip=row.cusip,
                        ticker=row.ticker,
                        display=row.display,
                        option_value=row.option_value,
                    )
                    rows[row.cusip] = entry
                if kind == "buy":
                    if diff.name not in entry.buyers:
                        entry.buyers.append(diff.name)
                    entry.value_buy += row.value_now
                    entry.dweight_buy += row.dweight
                    entry.weight_buy += row.weight_now
                else:
                    if diff.name not in entry.sellers:
                        entry.sellers.append(diff.name)
                    entry.value_sell += row.value_prev or row.value_now
    out = [
        r for r in rows.values()
        if max(len(r.buyers), len(r.sellers)) >= min_funds
        and max(r.value_buy, r.value_sell) >= min_value
    ]
    out.sort(key=lambda r: (max(len(r.buyers), len(r.sellers)), max(r.value_buy, r.value_sell)), reverse=True)
    return out[: int(tcfg.get("resonance_top_n", 8) or 8)]


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #


def _fund_block(index: int, diff: FundDiff) -> list[str]:
    head = f"## {index}. {diff.name}"
    meta = []
    if diff.period:
        q_start, q_end = _quarter_window(diff.period)
        if q_start and q_end:
            meta.append(f"报告期末 {diff.period}（变动区间 {q_start}~{q_end}，不披露具体交易日）")
        else:
            meta.append(f"报告期末 {diff.period}")
    if diff.filed:
        meta.append(f"申报披露 {diff.filed}")
    if diff.total:
        meta.append(f"组合 {_money(diff.total)}")
    lines = [head, f"> {' ｜ '.join(meta)}", ""]
    if diff.url:
        lines.append(f"[SEC 原文]({diff.url})")
        lines.append("")
    if diff.error:
        return lines + [f"- ⚠️ 解析失败：{diff.error}", ""]
    if diff.note:
        text = diff.note.lstrip("⚠️").strip()
        lines.append(f"- {'⚠️' if diff.stale else 'ℹ️'} {text}")

    def line_for(row: Row) -> str:
        tag = f"**{row.display}**"
        if row.option_value >= 50_000_000:
            tag += "（另有期权敞口）"
        if row.kind == _KIND_NEW:
            return f"- 🟢 {tag} 新建 {_money(row.value_now)}（占本季组合 {row.weight_now:.2f}%）"
        if row.kind == _KIND_EXIT:
            return f"- ⚪ {tag} 本期未再出现｜上季占组合 {row.weight_prev:.2f}%（{_money(row.value_prev)}）"
        action = "估算净买入" if row.flow_value > 0 else "估算净卖出"
        parts = [f"{action} {_money(abs(row.flow_value))}（相当于上季全组合 {abs(row.flow_pct):.2f}%）"]
        parts.append(f"｜个股仓位 {row.weight_prev:.2f}% → {row.weight_now:.2f}%")
        if row.shares_pct is None:
            parts.append("｜股数口径存疑（疑似拆股）")
        else:
            near_exit = "（几近清仓）" if row.shares_pct <= -90.0 else ""
            parts.append(f"｜股数 {row.shares_pct:+.1f}%{near_exit}")
        return f"- {'🔵' if row.flow_value > 0 else '🔴'} {tag} " + "".join(parts)

    if diff.new:
        lines.append("**🟢 新建仓**")
        lines.extend(line_for(r) for r in diff.new)
        lines.append("")
    if diff.add:
        lines.append("**🔵 显著加仓**（按净买入占期初组合比例排序）")
        lines.extend(line_for(r) for r in diff.add)
        lines.append("")
    if diff.trim:
        lines.append("**🔴 减仓**")
        lines.extend(line_for(r) for r in diff.trim)
        lines.append("")
    if diff.exit:
        lines.append("**⚪ 本期未再出现**（≠ 已清仓：可能转掉期、提交 13F-NT、或换了未映射的 CUSIP）")
        lines.extend(line_for(r) for r in diff.exit)
        lines.append("")
    if diff.top_now:
        lines.append("**📦 本期持仓 Top**")
        lines.extend(
            f"- {('**' + r.display + '**')} 占比 {r.weight_now:.2f}%（{_money(r.value_now)}）"
            for r in diff.top_now
        )
        lines.append("")
    if not (diff.new or diff.add or diff.trim or diff.exit or diff.top_now):
        lines.append("- 本期没有达到披露门槛的变动")
        lines.append("")
    return lines


def rule_conclusion(profile: ThirteenFProfile) -> list[str]:
    """规则版结论：只讲「做了什么 + 幅度 + 是否共振」，不解释动机。

    13F 里根本没有「为什么买」这个字段，任何动机归因都是编的。
    """
    lines: list[str] = []
    buys = [r for r in profile.resonance if len(r.buyers) >= len(r.sellers)]
    sells = [r for r in profile.resonance if len(r.sellers) > len(r.buyers)]
    if buys:
        top = buys[0]
        lines.append(
            f"最集中的买入方向是 **{top.display}**：{len(top.buyers)} 家同季新建或加仓，"
            f"合计 {_money(top.value_buy)}，平均占各自组合 {top.weight_buy / max(1, len(top.buyers)):.2f}%。"
        )
    if sells:
        top = sells[0]
        lines.append(
            f"最集中的减仓方向是 **{top.display}**：{len(top.sellers)} 家同季减仓或未再出现，"
            f"上期合计 {_money(top.value_sell)}。"
        )
    biggest: Row | None = None
    owner = ""
    for diff in profile.rendered_funds:
        if diff.stale:
            continue  # 用上一季数据去评「本季最大新建仓」会直接说错
        for row in diff.new:
            if biggest is None or row.value_now > biggest.value_now:
                biggest, owner = row, diff.name
    if biggest is not None:
        lines.append(
            f"单笔最大的新建仓来自 **{owner}**：{biggest.display} {_money(biggest.value_now)}"
            f"（占其组合 {biggest.weight_now:.2f}%）。"
        )
    if not lines:
        lines.append("本季机构动作分散，没有形成 3 家以上的同向共振。")
    return lines[:3]


def render_profile_markdown(
    profile: ThirteenFProfile,
    *,
    only_ciks: set[str] | None = None,
    is_partial: bool = False,
) -> str:
    period_label = _quarter_label(profile.period) if profile.period else "未知报告期"
    # 逐家展开太占篇幅（15 家 × 4 桶会推到 7 条企微消息），按组合规模取前 N 家展开，
    # 其余压成一行摘要 —— 大机构本来就该排在前面，小机构留个索引就够。
    target_funds = profile.rendered_funds
    delta_names: list[str] = []
    if only_ciks is not None:
        target_funds = [f for f in profile.rendered_funds if f.cik in only_ciks]
        delta_names = [f.name for f in profile.funds if f.cik in only_ciks and not f.stale and not f.error]
    ordered = sorted(target_funds, key=lambda f: f.total, reverse=True)
    detail_funds = ordered[: max(1, profile.max_detail_funds)] if ordered else []
    compact_funds = ordered[max(1, profile.max_detail_funds):] if ordered else []
    resonance_n = len(profile.resonance)
    fresh_n = profile.stats.get("funds_fresh", len(profile.fresh_ciks))
    total_n = profile.stats.get("funds_total", len(profile.funds))
    a_total = sum(1 for f in profile.funds if f.layer == "a")
    b_total = sum(1 for f in profile.funds if f.layer == "b")
    q_start, q_end = _quarter_window(profile.period) if profile.period else ("", "")
    lag_txt = ""
    try:
        if q_end and profile.generated_at[:10]:
            lag_days = (datetime.fromisoformat(profile.generated_at[:10]).date() - datetime.fromisoformat(q_end).date()).days
            if lag_days >= 0:
                lag_txt = f"，较报告期末滞后 {lag_days} 天"
    except ValueError:
        lag_txt = ""
    window_txt = f"（调仓区间 {q_start}~{q_end}{lag_txt}）" if q_start and q_end else ""
    if only_ciks is not None:
        title_line = f"# 🏦 {period_label} 13F 补充披露（新增 {len(delta_names)} 家交表｜累计 {fresh_n}/{total_n} 家）"
    elif is_partial:
        title_line = f"# 🏦 {period_label} 13F 季度画像（部分披露 {fresh_n}/{total_n} 家 · 持续更新）"
    else:
        title_line = f"# 🏦 {period_label} 13F 季度画像（{len(profile.funds)} 家机构：A层{a_total}+B层{b_total}）"
    lines: list[str] = [
        title_line,
        f"> 报告期末 **{profile.period or '未知'}**{window_txt} ｜ 生成 {profile.generated_at}",
        "> 口径：13F-HR 只反映 **美股多头** 与申报的期权名义敞口，不含空头、港股、A 股；"
        "季报法定只报季末持仓快照，**不披露具体哪一天买卖**（这是季度背景板，不代表当下最新动作）。",
        "",
    ]
    if delta_names:
        lines.append(f"> 🆕 本轮新增交表机构：**{'、'.join(delta_names[:8])}**" + (" 等" if len(delta_names) > 8 else ""))
        lines.append("")
    elif is_partial:
        lines.append(f"> ⏳ 截至目前共有 **{fresh_n}/{total_n}** 家机构完成本季披露，后续压哨机构交表后将自动补充增量。")
        lines.append("")
    if profile.resonance:
        lines.append(f"## 🔥 多家同向（≥{profile.resonance_min} 家）：{resonance_n} 只")
        for row in profile.resonance:
            if len(row.buyers) >= len(row.sellers):
                who = "、".join(row.buyers[:6]) + ("…" if len(row.buyers) > 6 else "")
                lines.append(
                    f"- 🟢 **{row.display}**｜{len(row.buyers)} 家新建/加仓：{who}"
                    f"｜合计 {_money(row.value_buy)}，平均占各自组合 "
                    f"{row.weight_buy / max(1, len(row.buyers)):.2f}%"
                )
            else:
                who = "、".join(row.sellers[:6]) + ("…" if len(row.sellers) > 6 else "")
                lines.append(
                    f"- 🔴 **{row.display}**｜{len(row.sellers)} 家减仓/未再出现：{who}"
                    f"｜上期合计 {_money(row.value_sell)}"
                )
        lines.append("")
    else:
        lines.append("## 🔥 多家同向")
        lines.append(f"- 本季没有 {profile.resonance_min} 家以上对同一标的同向操作。")
        lines.append("")

    if profile.ai_lines:
        lines.append("## 🧭 本期结论")
        lines.extend(f"- {t}" for t in profile.ai_lines)
        lines.append("")

    for i, diff in enumerate(detail_funds, start=1):
        lines.extend(_fund_block(i, diff))

    if compact_funds:
        b_note = f"；另有 B 层 {b_total} 家仅计入共振" if b_total else ""
        lines.append(f"### 其余 {len(compact_funds)} 家 A 层机构（摘要，按组合规模排序{b_note}）")
        for diff in compact_funds:
            bits = []
            if diff.filed and not diff.stale:
                bits.append(f"披露 {diff.filed}")
            if diff.new:
                biggest = diff.new[0]
                bits.append(f"🟢 新建 {len(diff.new)} 项（最大 {biggest.display} {_money(biggest.value_now)}）")
            elif diff.error:
                bits.append(f"⚠️ 解析失败：{diff.error}")
            if diff.add:
                bits.append(f"🔵 加仓 {len(diff.add)} 项")
            if diff.trim:
                bits.append(f"🔴 减仓 {len(diff.trim)} 项")
            if diff.exit:
                bits.append(f"⚪ 未再出现 {len(diff.exit)} 项")
            if diff.stale:
                bits.append(f"（数据停在 {_quarter_label(diff.period)}）")
            lines.append(f"- **{diff.name}**｜组合 {_money(diff.total)}｜" + "｜".join(bits or ["本期无可披露变动"]))
        lines.append("")

    stats = profile.stats
    lines.append("### 数据覆盖")
    lines.append(
        f"- 解析 {stats.get('funds_parsed', 0)}/{stats.get('funds_total', 0)} 家机构；"
        f"CUSIP→代码 命中 {stats.get('mapped', 0)}/{stats.get('need_map', 0)}"
        + (f"，未映射 {stats.get('unmapped', 0)}" if stats.get("unmapped") else "")
        + (f"；识别拆股 {stats.get('splits', 0)} 只" if stats.get("splits") else "")
    )
    if profile.notes:
        lines.extend(f"- {n}" for n in profile.notes)
    lines.append(
        "- 机构名单来自 `config/watchlist.json` 的 `elite_ciks`（A 层）与 `config/thirteen_f.json` 的 `funds_b`（B 层，只计共振）。"
    )
    return "\n".join(lines).strip() + "\n"


def build_signals(profile: ThirteenFProfile, only_ciks: set[str] | None = None) -> list[SmartSignal]:
    """为「自选命中」生成信号：用户在自选里放了大佬新建仓的票，才会被置顶提醒。"""
    out: list[SmartSignal] = []
    resonance_by_cusip = {r.cusip: r for r in profile.resonance}
    for diff in profile.funds:
        if diff.layer != "a" or diff.stale:
            continue  # 陈旧期不能生成「本季新建仓」信号
        if only_ciks is not None and diff.cik not in only_ciks:
            continue
        for kind, bucket in (("新建仓", diff.new), ("加仓", diff.add), ("减仓", diff.trim), ("未再出现", diff.exit)):
            for row in bucket:
                if not row.ticker:
                    continue
                res = resonance_by_cusip.get(row.cusip)
                score = 74 if kind in {"新建仓", "加仓"} else 66
                if res is not None:
                    score += 8
                if kind == "未再出现":
                    detail = f"上期占比 {row.weight_prev:.2f}%（{_money(row.value_prev)}），本期 13F 未再出现"
                elif kind == "新建仓":
                    detail = f"新建 {_money(row.value_now)}，占其组合 {row.weight_now:.2f}%"
                else:
                    pct = "股数口径存疑" if row.shares_pct is None else f"股数 {row.shares_pct:+.1f}%"
                    detail = f"占比 {_pct(row.dweight)} 至 {row.weight_now:.2f}%（{_money(row.value_now)}，{pct}）"
                if res is not None:
                    detail += f"；同季 {max(len(res.buyers), len(res.sellers))} 家同向"
                out.append(
                    SmartSignal(
                        signal_type="OPPORTUNITY" if kind in {"新建仓", "加仓"} else "RISK",
                        source="FORM13F",
                        ticker=row.ticker,
                        company=row.display,
                        actor=diff.name,
                        actor_tier="elite_13f",
                        summary=detail,
                        filing_date=diff.filed or diff.period,
                        action_label=f"13F {kind}",
                        source_label="SEC 13F-HR 季报",
                        value_usd=row.value_now or row.value_prev,
                        is_watchlist=False,
                        sec_url=diff.url,
                        score=min(score, 96),
                        source_id=f"13f:{diff.cik}:{profile.period}:{row.cusip}:{kind}",
                        evidence={"period": diff.period, "cusip": row.cusip, "kind": kind},
                    )
                )
    return out


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #


def build_thirteen_f_profile(
    cfg: dict[str, Any],
    tcfg: dict[str, Any],
    client: SecClient,
    *,
    table_cache: dict[str, Any] | None = None,
    mapper: CusipMapper | None = None,
    mapper_fn: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None,
    ai_lines: list[str] | None = None,
    now: datetime | None = None,
    progress: bool = True,
) -> ThirteenFProfile:
    """跑一轮 13F 全量画像。

    `table_cache` 是 {f"{cik}:{accession}": {...}} 的落盘缓存，避免同一份表重复抓；
    `mapper_fn` 供测试注入，不传就走 OpenFIGI。
    """
    table_cache = table_cache if table_cache is not None else {}
    funds = resolve_funds(cfg, tcfg)
    profile = ThirteenFProfile(
        generated_at=(now or now_cst()).strftime("%Y-%m-%d %H:%M CST"),
        resonance_min=int(tcfg.get("resonance_min_funds", 3) or 3),
        max_detail_funds=int(tcfg.get("max_detail_funds", 8) or 8),
    )

    # 第一遍：只抓表、不算 diff。拆股识别需要全池的同期股数对照，必须先把表都拿到。
    staged: list[dict[str, Any]] = []
    periods_seen: list[str] = []
    for cik, name, layer, _track in funds:
        try:
            periods = load_fund_periods(client, cik)
        except Exception as exc:  # noqa: BLE001
            staged.append({"cik": cik, "name": name, "layer": layer, "error": f"提交记录读取失败：{exc}"})
            continue
        latest, prior, note = _pick_entries(periods)
        if latest is None:
            staged.append({"cik": cik, "name": name, "layer": layer, "note": note or "本季无 13F-HR"})
            continue
        period, filed, accession = latest
        url = client.build_human_index_url(cik, accession)
        amendments = sorted({a for form, _, a in periods.get(period,[]) if form=="13F-HR/A" and a})
        if amendments:
            links = "、".join(f"[{a}]({client.build_human_index_url(cik,a)})" for a in amendments)
            note += f"；修订原文 {links}，持仓对比仍以原始完整申报为准"

        try:
            cur, cur_opts, cur_total = _cached_table(client, table_cache, cik, accession)
        except Exception as exc:  # noqa: BLE001
            staged.append({"cik": cik, "name": name, "layer": layer, "period": period,
                           "filed": filed, "url": url, "error": f"持仓表解析失败：{exc}"})
            continue
        periods_seen.append(period)
        prev: dict[str, Holding] | None = None
        prev_total = 0.0
        prev_period = ""
        if prior is not None:
            prev_period = prior[0]
            try:
                prev, _prev_opts, prev_total = _cached_table(client, table_cache, cik, prior[2])
            except Exception:  # noqa: BLE001
                prev, prev_total = None, 0.0
                note = (note + "；" if note else "") + "上期持仓表未取到"
        if progress:
            print(f"[13F] {name} {period}：持仓 {len(cur)} 行，组合 {_money(cur_total)}", flush=True)
        staged.append(
            {
                "cik": cik, "name": name, "layer": layer, "period": period, "filed": filed,
                "filing_versions": [accession, *amendments], "url": url, "cur": cur, "cur_opts": cur_opts, "cur_total": cur_total,
                "prev": prev, "prev_total": prev_total, "prev_period": prev_period, "note": note,
            }
        )

    # 拆股：只用「同一 CUSIP、两个报告期都在、至少两家机构」的样本
    splits = detect_splits([
        (s["cur"], s["prev"]) for s in staged if s.get("cur") and s.get("prev")
    ])

    # 第二遍：带拆股校正做 diff
    parsed: list[FundDiff] = []
    for item in staged:
        if "cur" not in item:
            parsed.append(
                FundDiff(
                    cik=item["cik"], name=item["name"], layer=item["layer"],
                    period=item.get("period", ""), filed=item.get("filed", ""), url=item.get("url", ""),
                    note=item.get("note", ""), error=item.get("error", ""),
                )
            )
            continue
        parsed.append(
            diff_fund(
                item["cik"], item["name"], item["layer"], item["cur"], item["cur_total"],
                period=item["period"], prev_period=item["prev_period"], filed=item["filed"], url=item["url"],
                prev=item["prev"], prev_total=item["prev_total"], splits=splits,
                options=item["cur_opts"], note=item["note"],
            )
        )

    for fund,item in zip(parsed,staged):
        fund.filing_versions=item.get("filing_versions",[])
    profile.funds = parsed
    profile.period = max(periods_seen) if periods_seen else ""
    prevs = [f.prev_period for f in parsed if f.prev_period]
    if prevs:
        profile.prev_period = min(prevs)

    # CUSIP 映射：只对「可能上卡片」的行做，控制 OpenFIGI 的调用量
    need = _collect_cusips(parsed, tcfg)
    mapping: dict[str, dict[str, Any]] = {}
    if mapper_fn is not None:
        mapping = mapper_fn(need)
    elif mapper is not None:
        mapping = mapper.map_many(need)

    # OpenFIGI 缺美股代码（如跨市场上市或已并购标的）时，尝试用 SEC 官方 company_tickers 公司名兜底救回美股主代码
    if mapper_fn is None and hasattr(client, "load_company_tickers"):
        unresolved = [c for c in need if not (mapping.get(c) or {}).get("ticker")]
        if unresolved:
            try:
                sec_idx = _build_sec_name_index(client.load_company_tickers())
            except Exception:  # noqa: BLE001
                sec_idx = {}
            if sec_idx:
                issuer_by_cusip: dict[str, str] = {}
                for diff in parsed:
                    for row in diff.new + diff.add + diff.trim + diff.exit + diff.top_now:
                        if row.cusip and row.issuer and row.cusip not in issuer_by_cusip:
                            issuer_by_cusip[row.cusip] = row.issuer
                for cusip in unresolved:
                    entry = dict(mapping.get(cusip) or {})
                    sec_tk = ""
                    for cand_name in (entry.get("name", ""), issuer_by_cusip.get(cusip, "")):
                        norm_k = _normalize_company_title(str(cand_name))
                        if norm_k and norm_k in sec_idx:
                            sec_tk = sec_idx[norm_k]
                            break
                    if sec_tk:
                        rescued = {
                            "ticker": sec_tk,
                            "name": entry.get("name") or issuer_by_cusip.get(cusip, ""),
                            "type": entry.get("type") or "Common Stock",
                            "exch": "US",
                            "source": "sec_title",
                        }
                        mapping[cusip] = rescued
                        if mapper is not None:
                            mapper.cache[cusip] = rescued
                            mapper.dirty = True

    resolved = sum(1 for v in mapping.values() if v.get("ticker"))
    profile.stats = {
        "funds_total": len(funds),
        "funds_parsed": sum(1 for f in parsed if f.period and not f.error),
        "need_map": len(need),
        "mapped": resolved,
        "unmapped": len(need) - resolved,
        "splits": len(splits),
    }

    finalized = [_finalize(diff, mapping, tcfg) for diff in parsed]
    profile.funds = finalized
    # 同一份报告里混着不同期的数据会误导：「本季共振」必须是同一报告期。
    # 还没交表的机构保留卡片（用户能看到它上一季的动作），但标记陈旧并剔除共振。
    for diff in finalized:
        if profile.period and diff.period and diff.period != profile.period:
            diff.stale = True
            prefix = f"⚠️ 本季 13F 尚未披露，以下为 {_quarter_label(diff.period)} 数据（不参与本季共振）。"
            diff.note = f"{prefix} {diff.note}".strip()
    fresh_ciks = sorted(
        f.cik for f in finalized if profile.period and f.period == profile.period and not f.stale and not f.error
    )
    profile.fresh_ciks = fresh_ciks
    profile.stats["funds_fresh"] = len(fresh_ciks)
    profile.stats["funds_stale"] = sum(1 for f in finalized if f.stale)
    profile.stats["complete_pct"] = int(round(100 * len(fresh_ciks) / max(1, len(funds))))
    profile.resonance = build_resonance(finalized, tcfg, ref_period=profile.period)
    profile.stats["rows"] = sum(len(f.new) + len(f.add) + len(f.trim) + len(f.exit) for f in finalized)
    if not profile.period:
        profile.notes.append("本次没有取到任何 13F-HR，可能处于披露空窗期。")
    profile.ai_lines = list(ai_lines or []) or rule_conclusion(profile)
    profile.signals = build_signals(profile)
    return profile


def _collect_cusips(diffs: list[FundDiff], tcfg: dict[str, Any]) -> list[str]:
    """挑出需要映射的 CUSIP：四桶里按市值/权重排序后的前若干行，去重后限流。"""
    top_n = int(tcfg.get("top_n", 5) or 5)
    cap = int(tcfg.get("max_cusips", 1500) or 1500)
    picked: list[str] = []
    for diff in diffs:
        if diff.layer not in {"a", "b"}:
            continue
        buckets = [
            sorted(diff.new, key=lambda r: r.value_now, reverse=True)[: top_n * 2],
            sorted(diff.add, key=lambda r: r.dweight, reverse=True)[: top_n * 2],
            sorted(diff.trim, key=lambda r: r.dweight)[: top_n],
            sorted(diff.exit, key=lambda r: r.value_prev, reverse=True)[: top_n],
            sorted(diff.top_now, key=lambda r: r.value_now, reverse=True)[: top_n],
        ]
        for bucket in buckets:
            for row in bucket:
                if row.cusip and row.cusip not in picked:
                    picked.append(row.cusip)
    return picked[:cap]


def _cached_table(
    client: SecClient, cache: dict[str, Any], cik: str, accession: str
) -> tuple[dict[str, Holding], dict[str, float], float]:
    key = f"{cik}:{accession}"
    hit = cache.get(key)
    if isinstance(hit, dict) and "holdings" in hit:
        holdings = {
            k: Holding(cusip=v[0], issuer=v[1], klass=v[2], shares=float(v[3]), value=float(v[4]))
            for k, v in (hit.get("holdings") or {}).items()
        }
        return holdings, dict(hit.get("options") or {}), float(hit.get("total") or 0.0)
    holdings, options, total = parse_information_table(client, cik, accession)
    cache[key] = {
        "total": total,
        "options": options,
        "holdings": {k: [h.cusip, h.issuer, h.klass, h.shares, h.value] for k, h in holdings.items()},
    }
    return holdings, options, total


# --------------------------------------------------------------------------- #
# AI 结论（可选的 3 句，结构化输入 + 禁止动机归因）
# --------------------------------------------------------------------------- #


def ai_conclusion(
    profile: ThirteenFProfile,
    api_key: str = "",
    timeout: int = 25,
    *,
    gemini_key: str = "",
) -> list[str]:
    """让 LLM 写 3 句结论。输入是结构化 JSON，不是原始表；输出跟不到字段或违规即回退规则版。

    四道护栏：① 只喂聚合结果，不喂整张表；② 逐条数字由模板渲染，LLM 只写结论；
    ③ 明令禁止解释动机 —— 13F 没有「为什么买」这个字段；
    ④ 输出经数字白名单（含万/亿单位换算）与合规违禁词校验。
    """
    if not api_key and not gemini_key:
        return rule_conclusion(profile)
    from src.ai_brief import format_usd, json_allowed_numbers, validate_ai_bullets

    payload = {
        "period": profile.period,
        "funds": len(profile.funds),
        "resonance": [
            {
                "ticker": r.display,
                "buyers": len(r.buyers),
                "sellers": len(r.sellers),
                "buy_value_usd": round(r.value_buy),
                "buy_value_text": format_usd(r.value_buy),
                "sell_value_usd": round(r.value_sell),
                "sell_value_text": format_usd(r.value_sell),
                "avg_weight_pct": round(r.weight_buy / max(1, len(r.buyers)), 2),
            }
            for r in profile.resonance[:8]
        ],
        "largest_new": [
            {
                "fund": f.name,
                "ticker": row.display,
                "value_usd": round(row.value_now),
                "value_text": format_usd(row.value_now),
                "weight_pct": round(row.weight_now, 2),
            }
            for f in profile.rendered_funds
            for row in f.new[:2]
        ][:10],
    }
    prompt = (
        "下面是美股 13F 季度持仓的聚合结果（JSON）。请写 3 条中文结论，每条不超过 45 字。\n"
        "硬约束：\n"
        "1) 只描述「谁做了什么、幅度多大、是否多家同向」，不得解释买入动机、预测股价或给出买卖建议；\n"
        "2) 不得编造 JSON 里没有的数字，可用亿美元/万美元表述对应金额；\n"
        "3) 只输出 JSON：{\"bullets\": [\"...\", \"...\", \"...\"]}\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    allowed = json_allowed_numbers(payload)
    try:
        from src.llm_summarizer import _call_deepseek, _call_gemini

        text = ""
        if gemini_key:
            try:
                text = _call_gemini(prompt, gemini_key, timeout=timeout)
            except Exception as g_exc:  # noqa: BLE001
                print(f"[13F] Gemini 结论失败，尝试 DeepSeek：{type(g_exc).__name__}: {g_exc}", file=sys.stderr)
        if not text and api_key:
            text = _call_deepseek(prompt, api_key, timeout=timeout)
        if not text:
            return rule_conclusion(profile)
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return rule_conclusion(profile)
        data = json.loads(text[start:end + 1])
        bullets = [str(b).strip() for b in (data.get("bullets") or []) if str(b).strip()]
        valid = validate_ai_bullets(bullets[:3], allowed)
        return valid or rule_conclusion(profile)
    except Exception as exc:  # noqa: BLE001
        print(f"[13F] AI 结论生成失败，回退规则版：{type(exc).__name__}: {exc}", file=sys.stderr)
        return rule_conclusion(profile)


def load_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)
