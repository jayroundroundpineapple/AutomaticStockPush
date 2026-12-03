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

from src.analyzer import SmartSignal
from src.http_utils import get_ssl_context

CST = timezone(timedelta(hours=8))
DEFAULT_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _finite_float(val: Any) -> float | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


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
    prev_close = _finite_float(meta.get("chartPreviousClose")) or _finite_float(meta.get("previousClose"))
    if not price or not prev_close or prev_close <= 0:
        return None
    change_pct = (price - prev_close) / prev_close * 100.0
    ts = _finite_float(meta.get("regularMarketTime"))
    if ts and 0 < ts < 5e9:
        dt_cst = datetime.fromtimestamp(ts, CST)
        quote_day = dt_cst.date().isoformat()
        quote_at = dt_cst.strftime("%Y-%m-%d %H:%M CST")
    else:
        now_cst = datetime.now(CST)
        quote_day = now_cst.date().isoformat()
        quote_at = now_cst.strftime("%Y-%m-%d %H:%M CST")
    return {
        "symbol": sym,
        "name": str(meta.get("shortName") or meta.get("longName") or sym).strip(),
        "price": round(price, 4),
        "prev_close": round(prev_close, 4),
        "change_pct": round(change_pct, 2),
        "volume": _finite_float(meta.get("regularMarketVolume")),
        "quote_day": quote_day,
        "quote_at": quote_at,
        "url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(sym)}",
        "provider": "Yahoo Finance",
    }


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
            now_cst = datetime.now(CST)
            quote_day = now_cst.date().isoformat()
            quote_at = now_cst.strftime("%Y-%m-%d %H:%M CST")
        prefix = _cn_tencent_code(code)[:2]
        out[code] = {
            "symbol": code,
            "name": str(cells[1] or code).strip(),
            "price": round(price, 3),
            "prev_close": round(prev_close, 3),
            "change_pct": round(change_pct, 2),
            "quote_day": quote_day,
            "quote_at": quote_at,
            "url": f"https://quote.eastmoney.com/{prefix}{code}.html",
            "provider": "腾讯行情",
        }
    return out


def evaluate_price_anomaly(
    market: str,
    quote: dict[str, Any],
    threshold_pct: float = 4.0,
    strong_threshold_pct: float = 7.0,
    is_watchlist: bool = True,
) -> SmartSignal | None:
    """Convert a single quote snapshot into a SmartSignal if |change_pct| >= threshold_pct."""
    mkt = market.strip().lower()
    chg = _finite_float(quote.get("change_pct"))
    price = _finite_float(quote.get("price"))
    prev_close = _finite_float(quote.get("prev_close"))
    if chg is None or price is None or prev_close is None or prev_close <= 0:
        return None
    if abs(chg) < threshold_pct:
        return None

    sym = str(quote.get("symbol") or "").strip().upper()
    name = str(quote.get("name") or sym).strip()
    quote_day = str(quote.get("quote_day") or datetime.now(CST).date().isoformat())
    quote_at = str(quote.get("quote_at") or quote_day)
    provider = str(quote.get("provider") or "行情雷达")
    direction = "UP" if chg > 0 else "DOWN"
    ccy = "$" if mkt == "us" else "¥"
    action_word = "盘中急涨" if chg > 0 else "盘中急跌"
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
            f"最新价 **{ccy}{price:.2f}**（昨收 {ccy}{prev_close:.2f}，涨跌幅 **`{chg:+.2f}%`**，"
            f"触发 ±{threshold_pct:.1f}% 异动阈值；行情时间 {quote_at}）"
        ),
        event_date=quote_day,
        filing_date=quote_day,
        action_label=f"{action_word} {chg:+.2f}%",
        source_label="盘中价格异动",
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
    us_fetcher: Callable[[str], dict[str, Any] | None] = fetch_us_quote,
    cn_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] = fetch_cn_quotes,
) -> list[SmartSignal]:
    """Scan watchlist symbols for intraday price anomalies; returns objective SmartSignal list."""
    mkt = market.strip().lower()
    p_cfg = (cfg or {}).get("price_anomaly_config") or {}
    if not p_cfg.get("enabled", True):
        return []
    clean_syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if str(s).strip()))
    if not clean_syms:
        return []

    signals: list[SmartSignal] = []
    if mkt == "us":
        base_th = float(p_cfg.get("us_threshold_pct", 4.0))
        strong_th = float(p_cfg.get("us_strong_threshold_pct", 7.0))
        for sym in clean_syms[:30]:
            quote = us_fetcher(sym)
            if not quote:
                continue
            sig = evaluate_price_anomaly("us", quote, threshold_pct=base_th, strong_threshold_pct=strong_th)
            if sig is not None:
                signals.append(sig)
        return signals

    if mkt == "cn":
        base_th = float(p_cfg.get("cn_threshold_pct", 4.0))
        cm20_th = float(p_cfg.get("cn_20cm_threshold_pct", 6.0))
        strong_th = float(p_cfg.get("cn_strong_threshold_pct", 7.0))
        quotes = cn_fetcher(clean_syms[:60])
        for sym in clean_syms[:60]:
            quote = quotes.get(sym)
            if not quote:
                continue
            th = cm20_th if sym.startswith(("30", "68")) else base_th
            sig = evaluate_price_anomaly("cn", quote, threshold_pct=th, strong_threshold_pct=max(strong_th, th + 2.0))
            if sig is not None:
                signals.append(sig)
        return signals

    return []
