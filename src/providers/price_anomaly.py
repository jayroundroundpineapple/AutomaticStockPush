"""Pure-stdlib intraday price-anomaly provider for US (Yahoo Finance) and CN A-shares (Tencent/Eastmoney).

Generates objective, deduplicated intraday price-move alerts (e.g. >= +/-4%) for watchlist symbols.
Same symbol + same trading day + same direction produces a stable source_id so both the single-user
pipeline and SaaS atomic delivery_logs send at most once per direction per day.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src.analyzer import SmartSignal
from src.http_utils import get_ssl_context
from src.market_sessions import ZONES, current_session, latest_close_day, quote_is_current

CST = timezone(timedelta(hours=8))
US_EASTERN = ZoneInfo("America/New_York")
DEFAULT_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

SESSION_OPEN = "open"
SESSION_CLOSED = "closed"

CN_MORNING = (9 * 60 + 30, 11 * 60 + 30)
CN_AFTERNOON = (13 * 60, 15 * 60)
US_TRADING = (9 * 60 + 30, 16 * 60)
DEFAULT_MAX_QUOTE_AGE_MINUTES = 10


def market_session(market: str, now: datetime | None = None) -> str:
    return current_session(market, now or datetime.now(CST))


def market_is_open(market: str, now: datetime | None = None) -> bool:
    return market_session(market, now) == SESSION_OPEN


def parse_quote_at(value: Any) -> datetime | None:
    """Parse the provider quote timestamp ('2026-12-03 16:15 CST'). Returns None if unknown."""
    raw = str(value or "").strip()
    if raw[10:11] == "T":
        try:
            dt = datetime.fromisoformat(raw)
            return dt.astimezone(CST) if dt.tzinfo else None
        except ValueError:
            return None
    for fmt in ("%Y-%m-%d %H:%M CST", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=CST)
        except ValueError:
            continue
    return None


def quote_age_minutes(quote: dict[str, Any], now: datetime | None = None) -> float | None:
    """Age of the quote in minutes, or None when the timestamp cannot be parsed."""
    ts = parse_quote_at(quote.get("source_at") or quote.get("quote_at"))
    if ts is None:
        return None
    ref = (now or datetime.now(CST)).astimezone(CST)
    return (ref - ts).total_seconds() / 60.0


def _finite_float(val: Any) -> float | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def yahoo_previous_close(result: dict[str, Any], quote_time: float | None) -> float | None:
    """Yahoo chartPreviousClose is the range anchor, including on multi-day charts."""
    if quote_time is None or not 0 < quote_time < 5e9:
        return None
    stamp = datetime.fromtimestamp(quote_time, US_EASTERN)
    expected = latest_close_day("US", stamp.replace(hour=0, minute=0, second=0, microsecond=0))
    if not expected:
        return None
    explicit = _finite_float((result.get("meta") or {}).get("previousClose"))
    if explicit is not None and explicit > 0:
        return explicit
    values = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for ts, value in zip(result.get("timestamp") or [], values):
        ts = _finite_float(ts)
        price = _finite_float(value)
        if ts and 0 < ts < 5e9 and datetime.fromtimestamp(ts, US_EASTERN).date().isoformat() == expected and price and price > 0:
            return price
    return None


def fetch_us_quote(symbol: str, timeout: int = 10) -> dict[str, Any] | None:
    """Fetch latest quote for a single US ticker via Yahoo Finance public chart API (no API key)."""
    sym = str(symbol or "").strip().upper().replace(".", "-")
    if not sym:
        return None
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=2d&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Accept": "application/json,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        print(f"[PriceAnomaly:US] {sym} quote failed: {type(exc).__name__}", file=sys.stderr)
        return None

    results = ((payload or {}).get("chart") or {}).get("result") or []
    if not results or not isinstance(results[0], dict):
        return None
    meta = results[0].get("meta") or {}
    price = _finite_float(meta.get("regularMarketPrice"))
    prev_close = yahoo_previous_close(results[0], _finite_float(meta.get("regularMarketTime")))
    if not price or not prev_close or prev_close <= 0:
        return None
    change_pct = (price - prev_close) / prev_close * 100.0
    ts = _finite_float(meta.get("regularMarketTime"))
    if ts and 0 < ts < 5e9:
        dt_cst = datetime.fromtimestamp(ts, CST)
        quote_day = dt_cst.astimezone(US_EASTERN).date().isoformat()
        quote_at = dt_cst.strftime("%Y-%m-%d %H:%M CST")
    else:
        return None
    return {
        "symbol": sym,
        "name": str(meta.get("shortName") or meta.get("longName") or sym).strip(),
        "price": round(price, 4),
        "prev_close": round(prev_close, 4),
        "change_pct": round(change_pct, 2),
        "volume": _finite_float(meta.get("regularMarketVolume")),
        "quote_day": quote_day,
        "quote_at": quote_at,
        "source_at": dt_cst.isoformat(),
        "url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(sym)}",
        "provider": "Yahoo Finance",
    }


def _us_tencent_code(symbol: str) -> str:
    sym = str(symbol or "").strip().upper().replace("-", ".")
    return f"us{sym}"


def fetch_us_quotes_tencent(symbols: list[str], timeout: int = 12) -> dict[str, dict[str, Any]]:
    """Batch-fetch real-time US stock quotes via Tencent public quote API (single HTTP call)."""
    clean_syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if str(s).strip()))
    if not clean_syms:
        return {}
    query_to_canon = {_us_tencent_code(s): s for s in clean_syms}
    url = f"https://qt.gtimg.cn/q={','.join(query_to_canon.keys())}"
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            lines = resp.read().decode("gbk", errors="replace").splitlines()
    except (OSError, UnicodeError) as exc:
        print(f"[PriceAnomaly:US] Tencent batch quote failed: {type(exc).__name__}", file=sys.stderr)
        return {}

    out: dict[str, dict[str, Any]] = {}
    for line in lines:
        if "=" not in line or '"' not in line:
            continue
        var_key = line.split("=", 1)[0].strip().removeprefix("v_")
        canon = query_to_canon.get(var_key)
        if not canon:
            continue
        parts = line.split('"')
        cells = parts[1].split("~") if len(parts) >= 3 else []
        if len(cells) < 35:
            continue
        price = _finite_float(cells[3])
        prev_close = _finite_float(cells[4])
        change_pct = _finite_float(cells[32])
        if not price or not prev_close or prev_close <= 0:
            continue
        if change_pct is None:
            change_pct = (price - prev_close) / prev_close * 100.0
        raw_time = str(cells[30]).strip()
        quote_day = ""
        quote_day_et = ""
        quote_at = ""
        try:
            dt_et = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=US_EASTERN)
            dt_cst = dt_et.astimezone(CST)
            quote_day = dt_cst.astimezone(US_EASTERN).date().isoformat()
            quote_day_et = dt_et.date().isoformat()
            quote_at = dt_cst.strftime("%Y-%m-%d %H:%M CST")
        except ValueError:
            continue
        out[canon] = {
            "symbol": canon,
            "name": str(cells[1] or canon).strip(),
            "price": round(price, 4),
            "prev_close": round(prev_close, 4),
            "change_pct": round(change_pct, 2),
            "volume": _finite_float(cells[6]),
            "quote_day": quote_day,
            "quote_day_et": quote_day_et,
            "source_at": dt_cst.isoformat(),
            "quote_at": quote_at,
            "url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(canon)}",
            "provider": "腾讯美股行情",
        }
    return out


def _cn_tencent_code(code: str) -> str:
    c = str(code or "").strip()
    if c.startswith(("5", "6", "9")):
        return f"sh{c}"
    if c.startswith(("4", "8")):
        return f"bj{c}"
    return f"sz{c}"


def fetch_cn_quotes(codes: list[str], timeout: int = 12) -> dict[str, dict[str, Any]]:
    """Batch-fetch China A-share quotes via Tencent public quote API (single HTTP call, no API key)."""
    clean_codes = list(dict.fromkeys(str(c).strip() for c in codes if str(c).strip()))
    if not clean_codes:
        return {}
    q_symbols = ",".join(_cn_tencent_code(c) for c in clean_codes)
    url = f"https://qt.gtimg.cn/q={q_symbols}"
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            lines = resp.read().decode("gbk", errors="replace").splitlines()
    except (OSError, UnicodeError) as exc:
        print(f"[PriceAnomaly:CN] Tencent batch quote failed: {type(exc).__name__}", file=sys.stderr)
        return {}

    wanted = set(clean_codes)
    out: dict[str, dict[str, Any]] = {}
    for line in lines:
        parts = line.split('"')
        cells = parts[1].split("~") if len(parts) >= 3 else []
        if len(cells) < 35:
            continue
        code = str(cells[2]).strip()
        if code not in wanted:
            continue
        price = _finite_float(cells[3])
        prev_close = _finite_float(cells[4])
        change_pct = _finite_float(cells[32])
        if not price or not prev_close or prev_close <= 0:
            continue
        if change_pct is None:
            change_pct = (price - prev_close) / prev_close * 100.0
        raw_time = str(cells[30]).strip()
        try:
            dt = datetime.strptime(raw_time, "%Y%m%d%H%M%S")
            quote_day = dt.date().isoformat()
            quote_at = dt.strftime("%Y-%m-%d %H:%M CST")
        except ValueError:
            continue
        prefix = _cn_tencent_code(code)[:2]
        out[code] = {
            "symbol": code,
            "name": str(cells[1] or code).strip(),
            "price": round(price, 3),
            "prev_close": round(prev_close, 3),
            "change_pct": round(change_pct, 2),
            "quote_day": quote_day,
            "quote_at": quote_at,
            "source_at": dt.replace(tzinfo=CST).isoformat(),
            "url": f"https://quote.eastmoney.com/{prefix}{code}.html",
            "provider": "腾讯行情",
        }
    return out


def _coherent_price(quote):
    price = _finite_float(quote.get("price"))
    prior = _finite_float(quote.get("prev_close"))
    change = _finite_float(quote.get("change_pct"))
    # Displayed figures on the public feeds may already have been rounded.
    # Reject contradictory directions or differences above 0.1 percentage point.
    return bool(price and price > 0 and prior and prior > 0 and change is not None
                and (price - prior) * change >= 0 and abs((price / prior - 1) * 100 - change) <= 0.1)


def evaluate_price_anomaly(
    market: str,
    quote: dict[str, Any],
    threshold_pct: float = 4.0,
    strong_threshold_pct: float = 7.0,
    is_watchlist: bool = True,
    now: datetime | None = None,
    closed_session: bool = False,
    max_quote_age_minutes: float | None = None,
) -> SmartSignal | None:
    """Convert a single quote snapshot into a SmartSignal if |change_pct| >= threshold_pct.

    closed_session=True renders the closing-snapshot wording ("收盘异动") instead of
    the intraday wording ("盘中急跌/急涨"). max_quote_age_minutes drops quotes whose
    provider timestamp is older than the allowed window.
    """
    mkt = market.strip().lower()
    chg = _finite_float(quote.get("change_pct"))
    price = _finite_float(quote.get("price"))
    prev_close = _finite_float(quote.get("prev_close"))
    if not _coherent_price(quote):
        return None
    if abs(chg) < threshold_pct:
        return None
    stamp = parse_quote_at(quote.get("source_at") or quote.get("quote_at"))
    if not quote_is_current(mkt, stamp, now or datetime.now(CST),
                            DEFAULT_MAX_QUOTE_AGE_MINUTES if max_quote_age_minutes is None else max_quote_age_minutes,
                            closing=closed_session):
        return None
    sym = str(quote.get("symbol") or "").strip().upper()
    name = str(quote.get("name") or sym).strip()
    quote_day = stamp.astimezone(ZONES[mkt.upper()]).date().isoformat()
    quote_at = str(quote.get("quote_at") or quote_day)
    provider = str(quote.get("provider") or "行情雷达")
    direction = "UP" if chg > 0 else "DOWN"
    ccy = "$" if mkt == "us" else "¥"
    if closed_session:
        action_word = "收盘异动"
        price_word = "收盘价"
        source_label = "收盘价格异动"
    else:
        action_word = "盘中急涨" if chg > 0 else "盘中急跌"
        price_word = "最新价"
        source_label = "盘中价格异动"
    score = 92 if abs(chg) >= strong_threshold_pct else 86
    source_name = "PRICE_ANOMALY" if mkt == "us" else "CN_PRICE_ANOMALY"

    return SmartSignal(
        signal_type="OPPORTUNITY" if chg > 0 else "RISK",
        source=source_name,
        ticker=sym,
        company=name,
        actor=f"盘中行情雷达（{provider}）",
        actor_tier="price_anomaly",
        summary=(
            f"{price_word} **{ccy}{price:.2f}**（昨收 {ccy}{prev_close:.2f}，涨跌幅 **`{chg:+.2f}%`**，"
            f"触发 ±{threshold_pct:.1f}% 异动阈值；行情时间 {quote_at}）"
        ),
        event_date=quote_day,
        filing_date=quote_day,
        action_label=f"{action_word} {chg:+.2f}%",
        source_label=source_label,
        delta_pct=chg,
        is_watchlist=is_watchlist,
        sec_url=str(quote.get("url") or ""),
        source_id=f"price_move:{mkt}:{sym}:{quote_day}:{direction}",
        score=score,
    )


def collect_price_anomaly_signals(
    market: str,
    symbols: list[str],
    cfg: dict[str, Any] | None = None,
    us_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    cn_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] = fetch_cn_quotes,
    now: datetime | None = None,
    allow_closed: bool = False,
    coverage: dict[str, Any] | None = None,
) -> list[SmartSignal]:
    """Scan watchlist symbols for price anomalies; returns objective SmartSignal list.

    Two hard gates:
    1) Session gate - outside continuous trading hours nothing is emitted, so a delayed
       GitHub Actions run can never push a post-close snapshot as an "intraday move".
    2) Freshness gate - during the session a quote older than max_quote_age_minutes is dropped.

    allow_closed=True is only for the daily digest, which legitimately reports the closing
    snapshot; those signals are rendered as "收盘异动" instead of "盘中急跌/急涨".
    """
    mkt = market.strip().lower()
    p_cfg = (cfg or {}).get("price_anomaly_config") or {}
    if not p_cfg.get("enabled", True):
        return []
    ref = now or datetime.now(CST)
    if coverage is not None:
        coverage.update({str(s).strip().upper(): {"status": "partial", "as_of": None} for s in symbols})
    session = market_session(mkt, ref)
    if session == "calendar_unknown":
        if coverage is not None:
            for row in coverage.values():
                row["reason"] = "交易日历待核验"
        print(f"[PriceAnomaly:{mkt}] 交易日历待核验，请导入完整年度交易日历", file=sys.stderr)
        return []
    closed = session != SESSION_OPEN
    if closed and not allow_closed:
        print(
            f"[PriceAnomaly:{mkt.upper()}] 当前非交易时段（{session}），跳过价格异动扫描",
            file=sys.stderr,
        )
        return []
    if closed and p_cfg.get("include_in_daily", True) is False:
        return []
    max_age: float | None = None if closed else float(
        p_cfg.get("max_quote_age_minutes", DEFAULT_MAX_QUOTE_AGE_MINUTES)
    )
    def verified(sym: str, quote: dict[str, Any] | None) -> bool:
        stamp = parse_quote_at((quote or {}).get("source_at") or (quote or {}).get("quote_at"))
        valid = bool(quote and _coherent_price(quote)
                     and str(quote.get("symbol") or "").upper().replace(".", "-") == sym.replace(".", "-")
                     and quote_is_current(mkt, stamp, ref, max_age or 0.0, closing=closed))
        if coverage is not None:
            coverage[sym] = {"status": "ok" if valid else "partial", "as_of": stamp.isoformat() if stamp else None}
        return valid

    clean_syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if str(s).strip()))
    if not clean_syms:
        return []

    signals: list[SmartSignal] = []
    if mkt not in {"us", "cn"}:
        return signals
    size = 30 if mkt == "us" else 60
    base = float(p_cfg.get(f"{mkt}_threshold_pct", 4.0))
    strong = float(p_cfg.get(f"{mkt}_strong_threshold_pct", 7.0))
    for offset in range(0, len(clean_syms), size):
        batch = clean_syms[offset:offset + size]
        try:
            if mkt == "cn":
                quotes = cn_fetcher(batch)
            else:
                quotes = {} if us_fetcher else fetch_us_quotes_tencent(batch)
        except (ValueError, OSError):
            quotes = {}
        for sym in batch:
            quote = quotes.get(sym)
            if mkt == "us" and not verified(sym, quote):
                try:
                    quote = (us_fetcher or fetch_us_quote)(sym)
                except (ValueError, OSError):
                    quote = None
            if not verified(sym, quote):
                continue
            threshold = float(p_cfg.get("cn_20cm_threshold_pct", 6.0)) if mkt == "cn" and sym.startswith(("30", "68")) else base
            sig = evaluate_price_anomaly(mkt, quote, threshold_pct=threshold,
                                         strong_threshold_pct=max(strong, threshold + 2) if mkt == "cn" else strong,
                                         now=ref, closed_session=closed, max_quote_age_minutes=max_age)
            if sig is not None:
                signals.append(sig)
    return signals
