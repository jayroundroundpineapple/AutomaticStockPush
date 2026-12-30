"""Threshold alert radar for US focus assets (NVDA / tech / QQQ / VOO) and ANT (Anthropic).

Price rules are evaluated on daily Yahoo Finance bars plus the live quote fields in chart meta:
  - absolute intraday move vs previous close
  - 5-trading-day move
  - drawdown from 52-week high crossing configured levels (with reset hysteresis)

ANT is a private holding without a public quote, so it is monitored through ARK ETF daily
holdings changes: single-fund flow >= min_flow_usd, or multi-fund resonance above
resonance_min_flow_usd.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sys
from typing import Any, Callable
from zoneinfo import ZoneInfo
import urllib.error
import urllib.parse
import urllib.request

from src.analyzer import SmartSignal
from src.etf_tracker import detect_ark_rebalance, rebalance_note, rebalance_role
from src.http_utils import get_ssl_context
from src.market_sessions import latest_close_day, quote_is_current
from src.providers.price_anomaly import (
    DEFAULT_MAX_QUOTE_AGE_MINUTES,
    DEFAULT_UA,
    SESSION_OPEN,
    fetch_us_quotes_tencent,
    market_session, parse_quote_at, yahoo_previous_close,
)

CST = timezone(timedelta(hours=8))
US_EASTERN = ZoneInfo("America/New_York")
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d"
YAHOO_QUOTE_URL = "https://finance.yahoo.com/quote/{symbol}"
TENCENT_US_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,320,qfq"
TENCENT_US_SUFFIXES = (".OQ", ".N", ".AM", "")
TIINGO_URL = "https://api.tiingo.com/tiingo/daily/{ticker}/prices?{params}"
ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_MA_DAYS = (20, 50, 200)


def _finite(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def fetch_us_history(symbol: str, timeout: int = 12) -> dict[str, Any] | None:
    """Fetch one year of daily bars + live quote meta for a US symbol via Yahoo chart API."""
    sym = str(symbol or "").strip().upper().replace(".", "-")
    if not sym:
        return None
    url = YAHOO_CHART_URL.format(symbol=urllib.parse.quote(sym))
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Accept": "application/json,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        print(f"[MarketRadar] {sym} history failed: {type(exc).__name__}", file=sys.stderr)
        return None
    return parse_yahoo_chart(payload, sym)


def parse_yahoo_chart(payload: Any, symbol: str) -> dict[str, Any] | None:
    try:
        results = ((payload or {}).get("chart") or {}).get("result") or []
        if not results or not isinstance(results[0], dict):
            return None
        result = results[0]
        meta = result.get("meta") or {}
        timestamps = result.get("timestamp") or []
        quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
        closes = quote.get("close") or []
        highs = quote.get("high") or []
        volumes = quote.get("volume") or []
        tz_name = str(meta.get("exchangeTimezoneName") or "America/New_York")
        try:
            tz = ZoneInfo(tz_name)
        except Exception:  # pragma: no cover - unknown timezone fallback
            tz = US_EASTERN
        bars: list[dict[str, Any]] = []
        for idx, ts in enumerate(timestamps):
            close = _finite(closes[idx]) if idx < len(closes) else None
            if close is None or close <= 0 or not ts:
                continue
            high = _finite(highs[idx]) if idx < len(highs) else None
            volume = _finite(volumes[idx]) if idx < len(volumes) else None
            bars.append({
                "date": datetime.fromtimestamp(ts, tz).date().isoformat(),
                "close": close,
                "high": high if high is not None else close,
                "volume": volume if volume is not None else 0.0,
            })
        if not bars:
            return None
        meta_out = {
            "price": _finite(meta.get("regularMarketPrice")),
            "previous_close": yahoo_previous_close(result, _finite(meta.get("regularMarketTime"))),
            "regular_market_time": _finite(meta.get("regularMarketTime")),
            "fifty_two_week_high": _finite(meta.get("fiftyTwoWeekHigh")),
            "currency": str(meta.get("currency") or "USD"),
            "provider": "Yahoo Finance",
            "exchange_timezone": tz_name,
        }
        return {"symbol": symbol, "meta": meta_out, "bars": bars}
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def parse_tencent_kline(symbol: str, rows: Any) -> dict[str, Any] | None:
    """Parse Tencent US daily kline rows: [date, open, close, high, low, volume, ...]."""
    if not isinstance(rows, list):
        return None
    bars: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        date = str(row[0] or "")[:10]
        close = _finite(row[2])
        high = _finite(row[3])
        volume = _finite(row[5])
        if not date or close is None or close <= 0:
            continue
        bars.append({
            "date": date,
            "close": close,
            "high": high if high is not None and high > 0 else close,
            "volume": volume if volume is not None else 0.0,
        })
    if len(bars) < 2:
        return None
    bars.sort(key=lambda b: b["date"])
    return {"symbol": symbol.upper(), "meta": {"price": None, "previous_close": None, "regular_market_time": None,
                                                "fifty_two_week_high": None, "currency": "USD",
                                                "exchange_timezone": "America/New_York"}, "bars": bars[-260:]}


def fetch_tencent_us_history(symbol: str, timeout: int = 12) -> dict[str, Any] | None:
    """Zero-key US daily history fallback via Tencent Finance kline (live quote overlaid separately)."""
    sym = str(symbol or "").strip().upper().replace(".", "-")
    if not sym:
        return None
    for suffix in TENCENT_US_SUFFIXES:
        code = f"us{sym.replace('-', '.')}{suffix}"
        url = TENCENT_US_KLINE_URL.format(code=code)
        req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Accept": "application/json,*/*"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        node = ((payload or {}).get("data") or {}).get(code) or {}
        if not isinstance(node, dict):
            continue
        history = parse_tencent_kline(sym, node.get("day") or node.get("qfqday") or [])
        if history:
            return history
    return None


def fetch_tiingo_us_history(symbol: str, token: str, timeout: int = 20) -> dict[str, Any] | None:
    """US daily history via Tiingo EOD endpoint (requires TIINGO_API_KEY)."""
    if not token:
        return None
    start = (datetime.now(CST) - timedelta(days=400)).date().isoformat()
    params = urllib.parse.urlencode({"startDate": start, "token": token})
    url = TIINGO_URL.format(ticker=str(symbol).strip().lower(), params=params)
    req = urllib.request.Request(url, headers={"Content-Type": "application/json", "User-Agent": "AutomaticStockPush/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            rows = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    bars: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        date = str(row.get("date") or "")[:10]
        close = _finite(row.get("adjClose")) or _finite(row.get("close"))
        high = _finite(row.get("adjHigh")) if _finite(row.get("adjClose")) else _finite(row.get("high"))
        volume = _finite(row.get("volume"))
        if date and close and close > 0:
            bars.append({"date": date, "close": close, "high": high if high else close,
                         "volume": volume if volume is not None else 0.0})
    if len(bars) < 2:
        return None
    return {"symbol": symbol.upper(), "meta": {"price": None, "previous_close": None, "regular_market_time": None,
                                                "fifty_two_week_high": None, "currency": "USD",
                                                "exchange_timezone": "America/New_York"}, "bars": bars[-260:]}


def apply_live_quote(history: dict[str, Any], quote: dict[str, Any]) -> None:
    """Overlay a Tencent real-time quote onto a history dict that has no live price meta."""
    price = _finite(quote.get("price"))
    prev_close = _finite(quote.get("prev_close"))
    if price is None or price <= 0:
        return
    meta = history.setdefault("meta", {})
    if meta.get("price") is None:
        meta["price"] = price
        meta["provider"] = quote.get("provider") or "腾讯行情"
    if meta.get("previous_close") is None and prev_close is not None and prev_close > 0:
        meta["previous_close"] = prev_close
    stamp = parse_quote_at(quote.get("source_at") or quote.get("quote_at"))
    if meta.get("regular_market_time") is None and stamp:
        meta["regular_market_time"] = stamp.timestamp()


def _sma(values: list[float], days: int) -> float | None:
    if days <= 0 or len(values) < days:
        return None
    return sum(values[-days:]) / days


def _rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for idx in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[idx]) / period
        avg_loss = (avg_loss * (period - 1) + losses[idx]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def compute_metrics(symbol: str, history: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """Derive threshold-relevant metrics from a Yahoo chart dict (pure function, no I/O)."""
    if not isinstance(history, dict):
        return None
    bars = [b for b in (history.get("bars") or []) if _finite(b.get("close"))]
    if not bars:
        return None
    meta = history.get("meta") or {}
    ref_now = (now or datetime.now(CST)).astimezone(CST)
    closes = [float(b["close"]) for b in bars]
    price = _finite(meta.get("price")) or closes[-1]
    prev_close = _finite(meta.get("previous_close"))
    market_time = _finite(meta.get("regular_market_time"))
    quote_day_et = ""
    if market_time and 0 < market_time < 5e9:
        quote_day_et = datetime.fromtimestamp(market_time, US_EASTERN).date().isoformat()
        as_of = datetime.fromtimestamp(market_time, CST).strftime("%Y-%m-%d %H:%M CST")
    else:
        as_of = ""
    history_bars = [b for b in bars if b["date"] < quote_day_et] if quote_day_et else bars
    if prev_close is None or prev_close <= 0:
        stamp = datetime.fromtimestamp(market_time, US_EASTERN) if quote_day_et else None
        expected = latest_close_day("US", stamp.replace(hour=0, minute=0, second=0, microsecond=0)) if stamp else ""
        prev_close = next((float(b["close"]) for b in reversed(history_bars) if b["date"] == expected), None)
    history_closes = [float(b["close"]) for b in history_bars]
    change_pct = (price - prev_close) / prev_close * 100.0 if prev_close and prev_close > 0 else None
    change_5d = ((price / history_closes[-5] - 1.0) * 100.0) if len(history_closes) >= 5 else None
    change_20d = ((price / history_closes[-20] - 1.0) * 100.0) if len(history_closes) >= 20 else None
    highs = [float(b.get("high") or b["close"]) for b in bars if not quote_day_et or b["date"] <= quote_day_et] + [price]
    high_52w = max(highs)
    meta_high = _finite(meta.get("fifty_two_week_high"))
    if meta_high and meta_high > 0:
        high_52w = max(high_52w, meta_high)
    drawdown = (price / high_52w - 1.0) * 100.0 if high_52w > 0 else 0.0
    series = history_closes + [price]
    mas = {str(days): _sma(series, days) for days in DEFAULT_MA_DAYS}
    rsi_value = _rsi(series)
    completed_volumes = [float(b.get("volume") or 0.0) for b in history_bars if float(b.get("volume") or 0.0) > 0]
    volume_ratio = None
    if len(completed_volumes) >= 21:
        avg20 = sum(completed_volumes[-21:-1]) / 20
        volume_ratio = completed_volumes[-1] / avg20 if avg20 > 0 else None
    quote_ts = datetime.fromtimestamp(market_time, CST) if quote_day_et else None
    age_minutes = (ref_now - quote_ts).total_seconds() / 60.0 if quote_ts else None
    return {
        "symbol": symbol.upper(),
        "provider": meta.get("provider") or "来源未记录",
        "price": round(price, 2),
        "prev_close": _round(prev_close),
        "change_pct": _round(change_pct),
        "change_5d_pct": _round(change_5d),
        "change_20d_pct": _round(change_20d),
        "high_52w": round(high_52w, 2),
        "drawdown_pct": round(drawdown, 2),
        "ma20": _round(mas["20"], 2),
        "ma50": _round(mas["50"], 2),
        "ma200": _round(mas["200"], 2),
        "rsi14": _round(rsi_value, 1),
        "volume_ratio": _round(volume_ratio, 2),
        "currency": str(meta.get("currency") or "USD"),
        "as_of": as_of,
        "source_at": quote_ts.isoformat() if quote_ts else "",
        "quote_day": quote_day_et,
        "as_of_cst_day": quote_ts.date().isoformat() if quote_ts else ref_now.date().isoformat(),
        "age_minutes": round(age_minutes, 1) if age_minutes is not None else None,
        "url": YAHOO_QUOTE_URL.format(symbol=urllib.parse.quote(symbol.upper())),
    }


def _notified_keys(state: dict[str, Any], day: str) -> list[str]:
    notified = state.get("notified") or {}
    if isinstance(notified, dict):
        if notified.get("day") != day:
            state["notified"] = {"day": day, "keys": []}
            return state["notified"]["keys"]
        keys = notified.get("keys")
        if not isinstance(keys, list):
            keys = []
            notified["keys"] = keys
        return keys
    state["notified"] = {"day": day, "keys": []}
    return state["notified"]["keys"]


def _log_alert(state: dict[str, Any], day: str, sig: SmartSignal, kind: str, now_cst: datetime) -> None:
    log = state.get("alert_log")
    if not isinstance(log, list):
        log = []
    log.append({
        "day": day,
        "time": now_cst.strftime("%Y-%m-%d %H:%M CST"),
        "ticker": sig.ticker,
        "company": sig.company,
        "kind": kind,
        "direction": "UP" if sig.signal_type == "OPPORTUNITY" else "DOWN",
        "action": sig.action_label,
        "summary": sig.summary,
        "score": sig.score,
        "url": sig.sec_url,
    })
    state["alert_log"] = log[-80:]


def _price_signal(
    symbol: str,
    name: str,
    metrics: dict[str, Any],
    group_cfg: dict[str, Any],
    kind: str,
    direction: str,
    now_cst: datetime,
    level: int = 0,
    closed: bool = False,
) -> SmartSignal:
    ccy = "$" if metrics.get("currency", "USD") == "USD" else str(metrics.get("currency") or "")
    chg = float(metrics.get("change_pct") or 0.0)
    price = float(metrics.get("price") or 0.0)
    score = int(group_cfg.get("score", 86))
    if kind == "intraday":
        threshold = float(group_cfg.get("intraday_pct", 3.0))
        action = f"{'收盘' if closed else '盘中'}{'上涨' if chg > 0 else '下跌'} {chg:+.2f}%"
        change_word = "收盘涨跌幅" if closed else "日内涨跌幅"
        summary = (
            f"最新价 **{ccy}{price:.2f}**（昨收 {ccy}{float(metrics.get('prev_close') or 0):.2f}，"
            f"{change_word} **`{chg:+.2f}%`**，触发 ±{threshold:.1f}% 阈值；行情时间 {metrics.get('as_of', '')}）"
        )
        label = "阈值监控 · 日内涨跌"
    elif kind == "5d":
        change_5d = float(metrics.get("change_5d_pct") or 0.0)
        threshold = float(group_cfg.get("five_day_pct", 8.0))
        action = f"5日{'上涨' if change_5d > 0 else '下跌'} {change_5d:+.2f}%"
        summary = (
            f"最新价 **{ccy}{price:.2f}**，近 5 个交易日累计 **`{change_5d:+.2f}%`**，"
            f"触发 ±{threshold:.1f}% 阈值；行情时间 {metrics.get('as_of', '')}"
        )
        label = "阈值监控 · 5日涨跌"
    else:
        dd = float(metrics.get("drawdown_pct") or 0.0)
        level = int((metrics.get("_drawdown_level") or {}).get("index") or 0)
        threshold = float((metrics.get("_drawdown_level") or {}).get("threshold") or 0.0)
        action = f"回撤 {dd:.2f}%（L{level}）"
        daily_move = f"日涨跌 {chg:+.2f}%" if metrics.get("change_pct") is not None else "日涨跌待核验"
        summary = (
            f"较 52 周高点 **{ccy}{float(metrics.get('high_52w') or 0):.2f}** 回撤 **`{dd:.2f}%`**，"
            f"触发第 {level} 档回撤阈值（≥{threshold:.1f}%）；现价 {ccy}{price:.2f}（{daily_move}）；"
            f"行情时间 {metrics.get('as_of', '')}"
        )
        label = "阈值监控 · 高点回撤"
    signal_type = "RISK" if direction == "DOWN" else "OPPORTUNITY"
    event_day = str(metrics.get("quote_day") or now_cst.astimezone(US_EASTERN).date().isoformat())
    return SmartSignal(
        signal_type=signal_type,
        source="MARKET_RADAR",
        ticker=symbol,
        company=name,
        actor=f"行情阈值雷达（{metrics.get('provider') or '来源未记录'}）",
        actor_tier="market_radar",
        summary=summary,
        event_date=event_day,
        filing_date=event_day,
        action_label=action,
        source_label=label,
        value_usd=0.0,
        delta_pct=chg if kind != "5d" else float(metrics.get("change_5d_pct") or 0.0),
        is_watchlist=True,
        sec_url=str(metrics.get("url") or ""),
        source_id=(f"radar:us:{symbol}:{event_day}:drawdown:L{level}"
                   if kind == "drawdown" else
                   f"radar:us:{symbol}:{event_day}:{kind}:{direction}"),
        score=score,
        evidence={"kind": kind, "metrics": {k: v for k, v in metrics.items() if not k.startswith("_")}},
    )


def _update_drawdown(state: dict[str, Any], symbol: str, metrics: dict[str, Any], group_cfg: dict[str, Any]) -> tuple[int, float, int]:
    """Return (new_level, threshold, previous_level) using level-crossing hysteresis."""
    levels = sorted(float(x) for x in (group_cfg.get("drawdown_levels") or []) if float(x) > 0)
    dd = -float(metrics.get("drawdown_pct") or 0.0)
    if not levels:
        return 0, 0.0, 0
    dd_state = state.setdefault("drawdown", {})
    prev = dd_state.get(symbol) if isinstance(dd_state, dict) else None
    prev_level = int(prev.get("level") or 0) if isinstance(prev, dict) else 0
    raised = 0
    for idx, threshold in enumerate(levels, start=1):
        if dd >= threshold:
            raised = idx
    reset_pct = float(group_cfg.get("reset_pct", 2.0))
    new_level = prev_level
    if raised > prev_level:
        new_level = raised
        dd_state[symbol] = {"level": raised, "threshold": levels[raised - 1], "updated_at": metrics.get("as_of", "")}
    elif prev_level > 0 and dd <= levels[prev_level - 1] - reset_pct:
        new_level = raised
        if new_level > 0:
            dd_state[symbol] = {"level": new_level, "threshold": levels[new_level - 1], "updated_at": metrics.get("as_of", "")}
        else:
            dd_state.pop(symbol, None)
    threshold = levels[new_level - 1] if new_level > 0 else 0.0
    return new_level, threshold, prev_level


def evaluate_radar_signals(
    snapshot: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any] | None = None,
    day: str | None = None,
    now: datetime | None = None,
    allow_closed: bool = False,
    silent: bool = False,
) -> tuple[list[SmartSignal], dict[str, Any]]:
    """Evaluate price thresholds against a snapshot and return deduplicated signals + updated state.

    silent=True only records baseline levels / notified keys without emitting signals (first run).
    """
    state = state if isinstance(state, dict) else {}
    now_cst = (now or datetime.now(CST)).astimezone(CST)
    day = now_cst.astimezone(US_EASTERN).date().isoformat()
    universe = cfg.get("universe") or {}
    groups = cfg.get("groups") or {}
    symbols = snapshot.get("symbols") or {}
    if not cfg.get("enabled", True) or not universe or not symbols:
        return [], state
    session = market_session("us", now_cst)
    closed = session != SESSION_OPEN
    if closed and not allow_closed:
        print("[MarketRadar] 当前非美股交易时段，跳过价格阈值判定", file=sys.stderr)
        return [], state
    if session == "calendar_unknown":
        return [], state
    if closed:
        day = latest_close_day("US", now_cst)
    max_age = float(cfg.get("max_quote_age_minutes", DEFAULT_MAX_QUOTE_AGE_MINUTES))
    recorded = _notified_keys(state, day)
    signals: list[SmartSignal] = []

    def emit(symbol: str, name: str, metrics: dict[str, Any], group_cfg: dict[str, Any], kind: str, direction: str, key: str, level: int = 0) -> None:
        if key in recorded:
            return
        recorded.append(key)
        if silent:
            return
        sig = _price_signal(symbol, name, metrics, group_cfg, kind, direction, now_cst, level=level, closed=closed)
        signals.append(sig)
        _log_alert(state, day, sig, kind, now_cst)

    for symbol, meta_cfg in universe.items():
        sym = str(symbol).strip().upper()
        metrics = symbols.get(sym)
        if not isinstance(metrics, dict):
            continue
        stamp = parse_quote_at(metrics.get("source_at") or metrics.get("as_of"))
        age = _finite(metrics.get("age_minutes"))
        if (metrics.get("quote_day") and metrics["quote_day"] != day
                or age is not None and (age < 0 or not closed and age > max_age)
                or not quote_is_current("US", stamp, now_cst, max_age, closing=closed)):
            continue
        group_cfg = groups.get(str((meta_cfg or {}).get("group") or "tech")) or groups.get("tech") or {}
        name = str((meta_cfg or {}).get("name") or sym)

        # 1) intraday move threshold
        chg = _finite(metrics.get("change_pct"))
        intraday_th = float(group_cfg.get("intraday_pct", 0.0) or 0.0)
        if chg is not None and intraday_th > 0 and abs(chg) >= intraday_th:
            direction = "UP" if chg > 0 else "DOWN"
            emit(sym, name, metrics, group_cfg, "intraday", direction, f"{sym}:intraday:{direction}")

        # 2) 5-day cumulative move threshold
        chg5 = _finite(metrics.get("change_5d_pct"))
        five_th = float(group_cfg.get("five_day_pct", 0.0) or 0.0)
        if chg5 is not None and five_th > 0 and abs(chg5) >= five_th:
            direction = "UP" if chg5 > 0 else "DOWN"
            emit(sym, name, metrics, group_cfg, "5d", direction, f"{sym}:5d:{direction}")

        # 3) drawdown level crossing with hysteresis
        new_level, threshold, prev_level = _update_drawdown(state, sym, metrics, group_cfg)
        if new_level > prev_level:
            enriched = dict(metrics)
            enriched["_drawdown_level"] = {"index": new_level, "threshold": threshold}
            emit(sym, name, enriched, group_cfg, "drawdown", "DOWN", f"{sym}:drawdown:L{new_level}", level=new_level)

    return signals, state


def evaluate_ant_signals(
    etf_deltas: list[Any] | None,
    cfg: dict[str, Any],
    state: dict[str, Any] | None = None,
    day: str | None = None,
    now: datetime | None = None,
    silent: bool = False,
    rebalance: dict[str, Any] | None = None,
) -> tuple[list[SmartSignal], dict[str, Any], dict[str, Any]]:
    """Build ANT (Anthropic) alerts from ARK ETF holding deltas.

    Returns (signals, updated_state, ant_summary_for_snapshot).
    """
    state = state if isinstance(state, dict) else {}
    now_cst = (now or datetime.now(CST)).astimezone(CST)
    day = day or now_cst.date().isoformat()
    ant_cfg = cfg.get("ant") or {}
    if not cfg.get("enabled", True) or not ant_cfg.get("enabled", True):
        return [], state, {}
    ticker = str(ant_cfg.get("ticker") or "ANT").strip().upper()
    name = str(ant_cfg.get("name") or "Anthropic · AI大模型")
    all_deltas = list(etf_deltas or [])
    deltas = [d for d in all_deltas if str(getattr(d, "ticker", "")).strip().upper() == ticker
              and _finite(getattr(d, "delta_shares", 0)) not in (None, 0.0)]
    if not deltas:
        return [], state, {}
    if rebalance is None:
        rebalance = detect_ark_rebalance(all_deltas)
    min_flow = float(ant_cfg.get("min_flow_usd", 250000))
    res_funds = int(ant_cfg.get("resonance_min_funds", 2))
    res_flow = float(ant_cfg.get("resonance_min_flow_usd", 300000))
    score = int(ant_cfg.get("score", 88))
    url = str(ant_cfg.get("url") or "https://arkfunds.io/")

    # Aggregate deltas per direction (same snapshot window expected, but group by direction + period).
    buckets: dict[tuple[str, str, str], list[Any]] = {}
    for d in deltas:
        direction = "BUY" if float(d.delta_shares) > 0 else "SELL"
        buckets.setdefault((direction, str(getattr(d, "previous_date", "") or ""), str(getattr(d, "date", "") or "")), []).append(d)

    recorded = _notified_keys(state, day)
    signals: list[SmartSignal] = []
    today_changes: list[dict[str, Any]] = []
    for (direction, prev_date, snap_date), rows in buckets.items():
        funds = sorted({str(r.etf) for r in rows})
        total_shares = sum(float(r.delta_shares) for r in rows)
        total_flow = sum(abs(float(r.est_flow_usd)) for r in rows)
        single_flow = max(abs(float(r.est_flow_usd)) for r in rows)
        resonance = len(funds) >= res_funds and total_flow >= res_flow
        qualifies = resonance or total_flow >= min_flow
        roles = [rebalance_role(rebalance, str(r.etf), ticker) for r in rows]
        roles = [role for role in roles if role]
        mechanical = bool(roles) and len(roles) == len(rows) and all(role.get("role") == "component" for role in roles)
        rebalance_notes = []
        if mechanical:
            for role in roles:
                note = rebalance_note(role)
                if note and note not in rebalance_notes:
                    rebalance_notes.append(note)
        change = {
            "direction": direction,
            "from": prev_date,
            "to": snap_date,
            "funds": funds,
            "delta_shares": round(total_shares, 2),
            "est_flow_usd": round(total_flow, 2),
            "single_flow_usd": round(single_flow, 2),
            "resonance": resonance,
            "qualified": qualifies,
            "rebalance": mechanical,
            "rebalance_note": "；".join(rebalance_notes),
        }
        today_changes.append(change)
        if not qualifies:
            continue
        key = f"{ticker}:ark:{direction}:{prev_date}:{snap_date}"
        if key in recorded:
            continue
        recorded.append(key)
        if silent:
            continue
        arrow = "增持" if direction == "BUY" else "减持"
        funds_str = "、".join(funds)
        reason = f"{len(funds)} 只 ARK ETF 同向共振" if resonance else "单只 ARK ETF 大额变动"
        rebalance_note_text = "；".join(rebalance_notes)
        summary = (
            f"ARK 持仓快照 {prev_date or '上一期'} 至 {snap_date or '本期'}：合计**{arrow} {total_shares:+,.0f} 股**"
            f"（按快照价格估算约 **${total_flow:,.0f}**，{reason}，触发 ANT 监控阈值）"
        )
        if mechanical and rebalance_note_text:
            summary += f"；但{rebalance_note_text}"
        action_label = f"ARK {arrow} ANT"
        if mechanical:
            action_label = f"ARK 等比例调仓 · {arrow} ANT"
        sig = SmartSignal(
            signal_type="OPPORTUNITY" if direction == "BUY" else "RISK",
            source="ANT_RADAR",
            ticker=ticker,
            company=name,
            actor=f"{len(funds)} 只 ARK ETF（{funds_str}）",
            actor_tier="active_etf",
            summary=summary,
            event_date=snap_date or day,
            filing_date=snap_date or day,
            period_start=prev_date,
            action_label=action_label,
            source_label="ANT 持仓监控（ARK ETF）",
            value_usd=total_flow,
            delta_pct=0.0,
            is_watchlist=True,
            sec_url=url,
            source_id=f"radar:us:{key}",
            score=score if resonance else max(80, score - 2),
            evidence={"ant": change},
        )
        signals.append(sig)
        _log_alert(state, day, sig, "ant_ark", now_cst)
    return signals, state, {"changes": today_changes, "latest_date": max((c["to"] for c in today_changes), default="")}


def _ant_holdings_snapshot(etf_snapshot: dict[str, Any] | None, ticker: str) -> dict[str, Any]:
    holdings: list[dict[str, Any]] = []
    total_shares = 0.0
    total_value = 0.0
    for fund, rows in (etf_snapshot or {}).items():
        if not isinstance(rows, dict):
            continue
        row = None
        for key, value in rows.items():
            if str(key).strip().upper() == ticker:
                row = value
                break
        if not isinstance(row, dict):
            continue
        shares = _finite(row.get("shares")) or 0.0
        value = _finite(row.get("market_value")) or 0.0
        total_shares += shares
        total_value += value
        holdings.append({
            "etf": fund,
            "shares": round(shares, 2),
            "market_value": round(value, 2),
            "weight": _round(_finite(row.get("weight")), 2),
            "date": str(row.get("date") or ""),
        })
    holdings.sort(key=lambda h: h["etf"])
    return {
        "holdings": holdings,
        "total_shares": round(total_shares, 2),
        "total_market_value": round(total_value, 2),
        "latest_date": max((h["date"] for h in holdings), default=""),
    }


def collect_market_radar_signals(
    cfg: dict[str, Any] | None,
    prev_state: dict[str, Any] | None = None,
    now: datetime | None = None,
    etf_snapshot: dict[str, Any] | None = None,
    etf_deltas: list[Any] | None = None,
    allow_closed: bool = False,
    history_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    tiingo_token: str | None = None,
    prev_snapshot: dict[str, Any] | None = None,
) -> tuple[list[SmartSignal], dict[str, Any], dict[str, Any]]:
    """Collect metrics, evaluate price + ANT thresholds, and build the console snapshot."""
    cfg = cfg or {}
    now_cst = (now or datetime.now(CST)).astimezone(CST)
    day = now_cst.date().isoformat()
    state = dict(prev_state or {}) if isinstance(prev_state, dict) else {}
    empty_snapshot: dict[str, Any] = {
        "updated_at": now_cst.strftime("%Y-%m-%d %H:%M CST"),
        "generated_day": day,
        "enabled": bool(cfg.get("enabled", True)),
        "session": market_session("us", now_cst),
        "symbols": {},
        "groups": cfg.get("groups") or {},
        "alerts_today": [],
        "coverage_notes": [],
    }
    if not cfg.get("enabled", True):
        return [], empty_snapshot, state
    injected = history_fetcher is not None
    fetcher = history_fetcher or fetch_us_history
    symbols: dict[str, Any] = {}
    coverage: list[str] = []
    universe = cfg.get("universe") or {}
    token = str(tiingo_token if tiingo_token is not None else os.environ.get("TIINGO_API_KEY", "")).strip()
    if not token and not injected:
        try:
            local_cfg = json.loads((ROOT_DIR / "config.local.json").read_text(encoding="utf-8"))
            token = str(local_cfg.get("tiingo_api_key") or "").strip()
        except (OSError, ValueError):
            token = ""
    live_quotes: dict[str, dict[str, Any]] = {}
    if not injected:
        try:
            live_quotes = fetch_us_quotes_tencent([str(s).strip().upper() for s in universe])
        except Exception:  # noqa: BLE001 - live overlay is best-effort
            live_quotes = {}
    for symbol in universe:
        sym = str(symbol).strip().upper()
        history = fetcher(sym)
        if history is None and not injected:
            # Fallback chain when Yahoo is rate-limited: Tiingo (if key present) -> Tencent kline + live quote.
            if token:
                history = fetch_tiingo_us_history(sym, token)
            if history is None:
                history = fetch_tencent_us_history(sym)
        if not injected and history and live_quotes.get(sym) and (history.get("meta") or {}).get("price") is None:
            apply_live_quote(history, live_quotes[sym])
        metrics = compute_metrics(sym, history, now=now_cst) if history else None
        if metrics is None:
            coverage.append(f"{sym} 行情未取得")
            continue
        stamp = parse_quote_at(metrics.get("source_at") or metrics.get("as_of"))
        session = market_session("US", now_cst)
        closed = session != SESSION_OPEN
        valid = quote_is_current("US", stamp, now_cst, float(cfg.get("max_quote_age_minutes", DEFAULT_MAX_QUOTE_AGE_MINUTES)),
                                 closing=closed) and metrics.get("prev_close") is not None
        metrics["coverage"] = "ok" if valid else "partial"
        if not valid:
            coverage.append(f"{sym} " + ("交易日历待核验" if session == "calendar_unknown" else "时间或昨收待核验"))
        symbols[sym] = metrics

    last_session_day = max((str(m.get("quote_day") or "") for m in symbols.values()), default="")
    snapshot: dict[str, Any] = dict(empty_snapshot)
    snapshot["universe"] = universe
    snapshot["symbols"] = symbols
    snapshot["last_session_day"] = last_session_day

    # First run records a baseline (current drawdown levels + already-breached thresholds) so a fresh
    # install does not fire a burst of alerts for moves that happened before monitoring started.
    baseline = not state.get("initialized")
    signals, state = evaluate_radar_signals(snapshot, cfg, state=state, day=day, now=now_cst,
                                            allow_closed=allow_closed, silent=baseline)

    ant_cfg = cfg.get("ant") or {}
    ticker = str(ant_cfg.get("ticker") or "ANT").strip().upper()
    etf_rebalance = detect_ark_rebalance(etf_deltas or [])
    ant_signals, state, ant_changes = evaluate_ant_signals(
        etf_deltas, cfg, state=state, day=day, now=now_cst, silent=baseline, rebalance=etf_rebalance,
    )
    signals.extend(ant_signals)
    if baseline and any(m.get("coverage") == "ok" for m in symbols.values()):
        state["initialized"] = day
    ant_section = {
        "ticker": ticker,
        "name": str(ant_cfg.get("name") or "Anthropic · AI大模型"),
        "enabled": bool(ant_cfg.get("enabled", True)),
        "source_note": "ANT 为非上市资产，通过 ARK ETF 每日持仓快照监控其增减持",
        **_ant_holdings_snapshot(etf_snapshot, ticker),
        "changes": ant_changes.get("changes", []) if ant_changes else [],
    }
    # Intraday rounds do not fetch ARK holdings; keep showing the latest daily snapshot
    # instead of blanking the ANT panel until the next morning digest.
    if not ant_section.get("holdings") and isinstance(prev_snapshot, dict):
        prev_ant = prev_snapshot.get("ant") if isinstance(prev_snapshot.get("ant"), dict) else {}
        if prev_ant.get("holdings"):
            for key in ("holdings", "total_shares", "total_market_value", "latest_date"):
                ant_section[key] = prev_ant.get(key)
            if not ant_section.get("changes"):
                ant_section["changes"] = prev_ant.get("changes") or []
            ant_section["carried_forward"] = True
            ant_section["carried_from"] = str(prev_snapshot.get("updated_at") or "")
    snapshot["ant"] = ant_section
    snapshot["etf_rebalance"] = etf_rebalance
    snapshot["baseline_initialized"] = baseline
    notes = list(coverage)
    if baseline:
        notes.append("首次运行：已记录当前阈值基线，后续仅推送新增触发")
    snapshot["coverage_notes"] = notes
    log = state.get("alert_log") if isinstance(state.get("alert_log"), list) else []
    snapshot["alerts_today"] = [item for item in log if item.get("day") == day]
    state["last_run"] = snapshot["updated_at"]
    return signals, snapshot, state
