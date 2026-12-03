"""US (QQQ/VOO) & China A-share (A500/CSI300/ChiNext/STAR50) drawdown & smart DCA monitor."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.http_utils import get_ssl_context  # noqa: E402
from src.delivery import (DeliveryQueue, add_delivery_arguments, archive_report, atomic_write, exclusive, fingerprint, notification_body, preview_only, read_json)
from src.market_sessions import latest_close_day
from src.providers.price_anomaly import fetch_us_quotes_tencent  # noqa: E402

DCA_CONFIG_PATH = os.path.join(ROOT_DIR, "config", "dca.json")
LOCAL_CONFIG_PATH = os.path.join(ROOT_DIR, "config.local.json")
PRICES_CACHE_PATH = os.path.join(ROOT_DIR, "state", "dca_prices.json")
DCA_STATE_PATH = os.path.join(ROOT_DIR, "state", "dca_state.json")
DCA_REPORT_PATH = os.path.join(ROOT_DIR, "reports", "dca_latest.md")

CST = timezone(timedelta(hours=8))


@dataclass
class WindowDrawdown:
    label: str
    peak_price: float
    peak_date: str
    drawdown_pct: float


@dataclass
class EtfDcaMetrics:
    ticker: str
    display_ticker: str
    name: str
    market: str
    unit: str
    trigger_anchor: str
    role: str
    latest_date: str
    latest_price: float
    day_change_pct: float
    windows: dict[str, WindowDrawdown]  # keys: 1m, 3m, 6m, 1y, ath
    ma120: float
    ma120_diff_pct: float
    ma200: float
    ma200_diff_pct: float
    ma200_cross: str  # "", "CROSSED_BELOW", "CROSSED_ABOVE"
    rsi14: float
    current_level: int
    multiplier: str
    level_label: str
    triggered_new_level: bool
    trigger_reasons: list[str]
    sample_count: int = 0
    freshness: str = ""
    weekly_changes: list[str] = field(default_factory=list)


def _load_json(path: str, default: Any) -> Any:
    return read_json(path, default)


def _save_json(path: str, data: Any) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def fetch_tiingo_eod(ticker: str, start_date: str, token: str, timeout: int = 25) -> list[list[Any]]:
    """Fetch [date, adjClose] pairs from Tiingo daily prices endpoint."""
    params = urllib.parse.urlencode({"startDate": start_date, "token": token})
    url = f"https://api.tiingo.com/tiingo/daily/{ticker.lower()}/prices?{params}"
    req = urllib.request.Request(
        url,
        headers={"Content-Type": "application/json", "User-Agent": "AutomaticStockPush/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            rows = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Tiingo API request failed for {ticker}: {exc}") from exc

    out: list[list[Any]] = []
    for row in rows:
        dt = str(row.get("date") or "")[:10]
        adj = row.get("adjClose")
        if dt and adj is not None and float(adj) > 0 and math.isfinite(float(adj)):
            out.append([dt, round(float(adj), 4)])
    return out


def fetch_tencent_kline(code: str, count: int = 1500, timeout: int = 20) -> list[list[Any]]:
    """Fetch [date, close] daily kline pairs from Tencent Finance (no API key required)."""
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{count},qfq"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Tencent kline request failed for {code}: {exc}") from exc

    data_obj = payload.get("data")
    if not isinstance(data_obj, dict):
        raise RuntimeError(f"Tencent unexpected payload for {code}: {str(payload)[:160]}")
    node = data_obj.get(code, {})
    rows = node.get("qfqday") or node.get("day") or []
    out: list[list[Any]] = []
    for row in rows:
        if len(row) >= 3:
            dt = str(row[0])[:10]
            close_px = float(row[2])
            if dt and close_px > 0:
                out.append([dt, round(close_px, 4)])
    return out


def merge_price_series(existing: list[list[Any]], incoming: list[list[Any]]) -> list[list[Any]]:
    """Merge and sort [date, price] series cleanly without duplicates."""
    merged: dict[str, float] = {str(r[0]): float(r[1]) for r in existing if len(r) >= 2}
    for r in incoming:
        if len(r) >= 2:
            merged[str(r[0])] = float(r[1])
    return [[dt, merged[dt]] for dt in sorted(merged.keys())]


def compute_rsi(prices: list[float], period: int = 14) -> float:
    """Compute Wilder's RSI(14) on closing prices."""
    if len(prices) <= period:
        return 50.0
    deltas = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
    gains = [max(0.0, d) for d in deltas[:period]]
    losses = [max(0.0, -d) for d in deltas[:period]]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    for d in deltas[period:]:
        avg_gain = (avg_gain * (period - 1) + max(0.0, d)) / period
        avg_loss = (avg_loss * (period - 1) + max(0.0, -d)) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _window_drawdown(series: list[list[Any]], lookback_bars: int | None, label: str) -> WindowDrawdown:
    sub = series[-lookback_bars:] if (lookback_bars and len(series) > lookback_bars) else series
    latest_price = float(series[-1][1])
    peak_dt, peak_px = max(sub, key=lambda x: float(x[1]))
    peak_px_f = float(peak_px)
    dd = ((latest_price - peak_px_f) / peak_px_f * 100.0) if peak_px_f > 0 else 0.0
    return WindowDrawdown(label=label, peak_price=peak_px_f, peak_date=str(peak_dt), drawdown_pct=dd)


def evaluate_etf_dca(
    etf_cfg: dict[str, Any],
    series: list[list[Any]],
    prev_etf_state: dict[str, Any],
    reset_drawdown_pct: float = 2.0,
) -> tuple[EtfDcaMetrics, dict[str, Any]]:
    """Compute drawdowns, moving averages, RSI, and run hysteresis anti-spam state machine."""
    if len(series) < 2:
        raise ValueError(f"Insufficient price history for {etf_cfg['ticker']}")

    latest_date = str(series[-1][0])
    latest_price = float(series[-1][1])
    prev_price = float(series[-2][1])
    day_chg = ((latest_price - prev_price) / prev_price * 100.0) if prev_price > 0 else 0.0

    closes = [float(r[1]) for r in series]
    windows = {
        "1m": _window_drawdown(series, 21, "1个月"),
        "3m": _window_drawdown(series, 63, "3个月"),
        "6m": _window_drawdown(series, 126, "半年"),
        "1y": _window_drawdown(series, 252, "1年"),
        "ath": _window_drawdown(series, None, "缓存覆盖期"),
    }

    ma120 = sum(closes[-120:]) / min(len(closes), 120)
    ma200 = sum(closes[-200:]) / min(len(closes), 200)
    ma120_diff = (latest_price - ma120) / ma120 * 100.0 if ma120 > 0 else 0.0
    ma200_diff = (latest_price - ma200) / ma200 * 100.0 if ma200 > 0 else 0.0

    ma200_cross = ""
    if len(closes) >= 201:
        prev_ma200 = sum(closes[-201:-1]) / 200.0
        if prev_price >= prev_ma200 and latest_price < ma200:
            ma200_cross = "CROSSED_BELOW"
        elif prev_price <= prev_ma200 and latest_price > ma200:
            ma200_cross = "CROSSED_ABOVE"

    rsi14 = compute_rsi(closes, 14)

    anchor_key = str(etf_cfg.get("trigger_anchor") or "ath").lower()
    if anchor_key not in windows:
        anchor_key = "ath"
    anchor_win = windows[anchor_key]
    anchor_dd_abs = max(0.0, -anchor_win.drawdown_pct)
    cur_level = 0
    multiplier = "1.0x"
    level_label = "常态定投"
    for lv in sorted(etf_cfg["levels"], key=lambda x: float(x["drawdown_pct"])):
        if anchor_dd_abs >= float(lv["drawdown_pct"]):
            cur_level = int(lv["level"])
            multiplier = str(lv["multiplier"])
            level_label = str(lv["label"])

    last_alerted = int(prev_etf_state.get("alerted_level", 0))
    last_date = str(prev_etf_state.get("last_date", ""))
    reasons: list[str] = []
    triggered = False

    if cur_level > last_alerted:
        triggered = True
        reasons.append(f"回撤进入新档：第 {last_alerted} 档 → 第 {cur_level} 档，距{anchor_win.label}高点 -{anchor_dd_abs:.2f}%")
        new_alerted = cur_level
    elif anchor_dd_abs < reset_drawdown_pct:
        new_alerted = 0
    else:
        new_alerted = last_alerted

    if ma200_cross == "CROSSED_BELOW" and latest_date != last_date:
        triggered = True
        reasons.append("收盘跌破 MA200 年线")
    elif ma200_cross == "CROSSED_ABOVE" and latest_date != last_date:
        triggered = True
        reasons.append("收盘重新站上 MA200")

    new_state = {
        "alerted_level": new_alerted,
        "last_date": latest_date,
        "trigger_anchor": anchor_key,
        "last_anchor_dd_pct": round(anchor_win.drawdown_pct, 2),
    }

    metrics = EtfDcaMetrics(
        ticker=etf_cfg["ticker"],
        display_ticker=str(etf_cfg.get("display_ticker") or etf_cfg["ticker"]),
        name=etf_cfg["name"],
        market=str(etf_cfg.get("market") or "US"),
        unit=str(etf_cfg.get("unit") or "$"),
        trigger_anchor=anchor_key,
        role=etf_cfg["role"],
        latest_date=latest_date,
        latest_price=latest_price,
        day_change_pct=day_chg,
        windows=windows,
        ma120=ma120,
        ma120_diff_pct=ma120_diff,
        ma200=ma200,
        ma200_diff_pct=ma200_diff,
        ma200_cross=ma200_cross,
        rsi14=rsi14,
        current_level=cur_level,
        multiplier=multiplier,
        level_label=level_label,
        triggered_new_level=triggered,
        trigger_reasons=reasons,
        sample_count=len(series),
    )
    return metrics, new_state


def _fmt_px(val: float, unit: str) -> str:
    return f"${val:,.2f}" if unit == "$" else f"{val:,.2f} {unit}"


def _render_etf_block(m: EtfDcaMetrics) -> list[str]:
    widths = {"1m": 21, "3m": 63, "6m": 126, "1y": 252, "ath": 1}
    horizons = " · ".join(
        f"{w.label}高点 {w.drawdown_pct:.2f}%" if m.sample_count >= widths[key] else f"{w.label}样本不足"
        for key, w in m.windows.items()
    )
    averages = []
    if m.sample_count >= 120:
        averages.append(f"距 MA120 {m.ma120_diff_pct:+.2f}%")
    if m.sample_count >= 200:
        averages.append(f"距 MA200 {m.ma200_diff_pct:+.2f}%")
    if m.sample_count >= 15:
        averages.append(f"RSI(14) {m.rsi14:.1f}")
    lines = [f"- **{m.display_ticker} · {m.name}**｜收盘日 {m.latest_date} · {_fmt_px(m.latest_price, m.unit)}（{m.day_change_pct:+.2f}%）",
             f"  - {horizons}", "  - " + " · ".join(averages + [f"第 {m.current_level} 档，配置倍率 {m.multiplier}"])]
    if m.freshness:
        lines.append("  - " + m.freshness)
    return lines


def dca_title(metrics: list[EtfDcaMetrics], mode: str) -> str:
    if mode == "weekly":
        return "指数监控｜每周汇总"
    triggered = [m for m in metrics if m.triggered_new_level]
    if not triggered:
        return "指数监控｜本轮无新增触发"
    first = triggered[0]
    kinds = []
    for reason in first.trigger_reasons:
        if "回撤进入新档" in reason:
            kinds.append("回撤进入新档")
        elif "跌破 MA200" in reason:
            kinds.append("跌破 MA200")
        elif "重新站上 MA200" in reason:
            kinds.append("重新站上 MA200")
    tail = f"，另有 {len(triggered) - 1} 个标的触发" if len(triggered) > 1 else ""
    return f"指数监控｜{first.display_ticker} · {'、'.join(kinds)}{tail}"


def render_dca_markdown(metrics_list: list[EtfDcaMetrics], mode: str = "trigger") -> str:
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M 北京时间")
    lines = ["# " + dca_title(metrics_list, mode), "生成于 " + now_str, ""]
    if mode == "weekly":
        changes = [(m, text) for m in metrics_list for text in m.weekly_changes]
        if not changes:
            lines.append("最近七天暂无已记录的新档位或 MA200 穿越。")
        else:
            lines.append("## 最近七天的变化")
            lines.extend(f"- {m.display_ticker} · {text}" for m, text in changes)
        lines += ["", "## 收盘详情"]
    for key, heading in (("US", "美股核心指数 · Tiingo 复权收盘"), ("CN", "A股核心指数 · 腾讯指数日线")):
        chosen = [m for m in metrics_list if m.market == key and (mode == "weekly" or m.triggered_new_level)]
        if chosen:
            lines += ["", "### " + heading]
        for m in chosen:
            if mode == "weekly":
                lines.extend(_render_etf_block(m))
            else:
                anchor = m.windows[m.trigger_anchor]
                lines += [f"- **{m.display_ticker}** · 收盘日 {m.latest_date} · {_fmt_px(m.latest_price, m.unit)}",
                          "  - " + "；".join(m.trigger_reasons),
                          f"  - 距{anchor.label}高点 {anchor.drawdown_pct:.2f}% · 配置倍率 {m.multiplier}"]
    stale = [m for m in metrics_list if m.freshness]
    if stale and mode != "weekly":
        lines.append("覆盖情况：" + "；".join(f"{m.display_ticker} {m.freshness}" for m in stale))
    return "\n".join(lines)


def render_dca_brief_markdown(metrics_list: list[EtfDcaMetrics], session: str, slot: str) -> str:
    """Render scheduled pre-open / post-close index status card (always shows every selected index)."""
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M 北京时间")
    mkt = session.strip().upper()
    mkt_label = "A股宽基" if mkt == "CN" else "美股宽基"
    slot_label = "开盘前 15 分钟参考" if slot == "pre_open" else "收盘后半小时复盘"
    heading = f"# {'🌡️' if slot == 'pre_open' else '📊'} {mkt_label} · {slot_label}"
    lines = [heading, f"生成于 {now_str}", ""]
    chosen = [m for m in metrics_list if m.market.upper() == mkt]
    if not chosen:
        lines.append("暂无可展示的指数数据。")
        return "\n".join(lines)
    for m in chosen:
        lines.extend(_render_etf_block(m))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="US & China Index Drawdown DCA Monitor")
    ap.add_argument("--mode", choices=["trigger", "weekly"], default="trigger")
    ap.add_argument("--force", action="store_true", help="Send PushPlus even if no new level breached")
    ap.add_argument("--dry-run", action="store_true", help="Do not send PushPlus")
    ap.add_argument("--no-save-state", action="store_true", help="Do not update state/cache files")
    add_delivery_arguments(ap)
    args = ap.parse_args(argv)
    if preview_only(args):
        return _run(args)
    with exclusive(DCA_STATE_PATH):
        return _run(args)


def _fetch_us_close_fallback(ticker: str, expected: str, existing: list[list[Any]]) -> list[list[Any]]:
    """Zero-key US daily close fallback via Tencent US kline + real-time quote when Tiingo is unavailable."""
    rows: list[list[Any]] = []
    for suffix in (".OQ", ".AM", ".N", ""):
        try:
            krows = fetch_tencent_kline(f"us{ticker}{suffix}", count=15)
            if krows:
                rows = [r for r in krows if str(r[0]) <= expected]
                if rows:
                    break
        except Exception:  # noqa: BLE001
            continue
    try:
        qmap = fetch_us_quotes_tencent([ticker])
    except Exception:  # noqa: BLE001
        qmap = {}
    q = qmap.get(ticker)
    if q and q.get("quote_day_et") and str(q["quote_day_et"]) <= expected:
        q_day = str(q["quote_day_et"])
        rows = merge_price_series(rows, [[q_day, float(q["price"])]])
    if not rows and existing:
        return []
    return rows


def evaluate_dca_report(
    mode: str = "weekly",
    force: bool = False,
    now: datetime | None = None,
    ignore_state: bool = False,
) -> dict[str, Any] | None:
    """Evaluate all configured index/ETF DCA rules without writing disk state.

    `ignore_state=True` 用于无状态的 SaaS 端：不依赖上次提醒到的档位，
    只要当前处于第 N 档（N≥1）就算触发，由调用方按天去重控制频率。
    """
    ref_now = now or datetime.now(CST)
    tiingo_token = os.environ.get("TIINGO_API_KEY", "").strip()
    if not tiingo_token and os.path.exists(LOCAL_CONFIG_PATH):
        tiingo_token = str(_load_json(LOCAL_CONFIG_PATH, {}).get("tiingo_api_key") or "").strip()

    cfg = _load_json(DCA_CONFIG_PATH, {})
    prices_cache: dict[str, list[list[Any]]] = _load_json(PRICES_CACHE_PATH, {})
    dca_state: dict[str, dict[str, Any]] = _load_json(DCA_STATE_PATH, {})
    reset_pct = float(cfg.get("reset_drawdown_pct", 2.0))

    metrics_list: list[EtfDcaMetrics] = []
    updated_cache = dict(prices_cache)
    updated_state = dict(dca_state)

    missing: list[str] = []
    for etf_cfg in cfg.get("etfs", []):
        tk = etf_cfg["ticker"]
        src = str(etf_cfg.get("source") or "tiingo")
        existing = prices_cache.get(tk, [])
        series: list[list[Any]] = []
        incoming: list[list[Any]] = []

        expected = latest_close_day(etf_cfg["market"], ref_now)
        if src == "tencent":
            try:
                count = 30 if len(existing) >= 300 else 2000
                incoming = fetch_tencent_kline(tk, count=count)
                series = merge_price_series(existing, incoming)
            except Exception as exc:  # noqa: BLE001
                print(f"[DCA] Tencent fetch failed for {tk}: {exc}", file=sys.stderr)
                series = existing
        else:
            if tiingo_token:
                try:
                    if existing:
                        last_dt = datetime.strptime(str(existing[-1][0]), "%Y-%m-%d").date()
                        start_dt = (last_dt - timedelta(days=7)).isoformat()
                    else:
                        start_dt = str(etf_cfg.get("start_date") or cfg.get("history_start_date", "1999-01-01"))
                    incoming = fetch_tiingo_eod(tk, start_dt, tiingo_token)
                    series = merge_price_series(existing, incoming)
                except Exception as exc:  # noqa: BLE001
                    print(f"[DCA] Tiingo fetch failed for {tk}: {type(exc).__name__}", file=sys.stderr)
                    series = existing
            else:
                print(f"[DCA] TIINGO_API_KEY not set, skipping live update for {tk}", file=sys.stderr)
                series = existing
            if not any(str(row[0]) == expected for row in incoming):
                fb_rows = _fetch_us_close_fallback(tk, expected, existing)
                if fb_rows:
                    incoming = merge_price_series(incoming, fb_rows)
                    series = merge_price_series(series, incoming)

        # Today’s Tencent record before the close is a live quote; exclude it from both evaluation and cache.
        series = [r for r in series if str(r[0]) <= expected and math.isfinite(float(r[1])) and float(r[1]) > 0]
        if len(series) < 2:
            missing.append(etf_cfg.get("display_ticker", tk))
            continue

        updated_cache[tk] = series
        prev_state = dca_state.get(tk, {})
        if ignore_state and prev_state:
            prev_state = {**prev_state, "alerted_level": 0}
        elif ignore_state:
            prev_state = {}
        metrics, new_st = evaluate_etf_dca(
            etf_cfg,
            series,
            prev_state,
            reset_drawdown_pct=reset_pct,
        )
        prior = dca_state.get(tk, {})
        recent = (ref_now.date() - timedelta(days=6)).isoformat()
        history = [e for e in prior.get("events", []) if recent <= e.get("date", "")]
        required = {"1y": 252, "6m": 126, "3m": 63, "1m": 21}.get(metrics.trigger_anchor, 2)
        if len(series) < required:
            metrics.freshness = f"收盘样本 {len(series)}/{required} 条，暂停触发"
        elif expected != metrics.latest_date or not any(str(row[0]) == expected for row in incoming):
            metrics.freshness = f"缓存截至 {metrics.latest_date}，未获取应有收盘 {expected}，暂停触发"
        if metrics.freshness:
            metrics.triggered_new_level = False
            metrics.trigger_reasons = []
        else:
            if metrics.trigger_reasons:
                history.append({"date": metrics.latest_date, "reasons": metrics.trigger_reasons})
            new_st["events"] = history
            updated_state[tk] = new_st
        metrics.weekly_changes = [f"{e['date']} · {'；'.join(e['reasons'])}" for e in history]
        metrics_list.append(metrics)

    if not metrics_list:
        return None

    cn_metrics = [m for m in metrics_list if m.market == "CN"]
    us_metrics = [m for m in metrics_list if m.market == "US"]
    cn_should_push = force or (mode == "weekly" and bool(cn_metrics)) or any(m.triggered_new_level for m in cn_metrics)
    us_should_push = force or (mode == "weekly" and bool(us_metrics)) or any(m.triggered_new_level for m in us_metrics)
    should_push = force or mode == "weekly" or any(m.triggered_new_level for m in metrics_list)
    md = render_dca_markdown(metrics_list, mode=mode)
    cn_md = render_dca_markdown(cn_metrics, mode=mode) if cn_metrics else ""
    us_md = render_dca_markdown(us_metrics, mode=mode) if us_metrics else ""
    if missing:
        md += "\n覆盖不足：" + "、".join(missing) + " 无可计算的收盘历史。"

    return {
        "now": ref_now,
        "metrics_list": metrics_list,
        "should_push": should_push,
        "title": dca_title(metrics_list, mode),
        "markdown": md,
        "cn_should_push": cn_should_push,
        "cn_title": dca_title(cn_metrics, mode) if cn_metrics else "",
        "cn_markdown": cn_md,
        "us_should_push": us_should_push,
        "us_title": dca_title(us_metrics, mode) if us_metrics else "",
        "us_markdown": us_md,
        "updated_cache": updated_cache,
        "updated_state": updated_state,
    }


def _run(args: argparse.Namespace) -> int:
    now = datetime.now(CST)
    preview = preview_only(args)
    result = evaluate_dca_report(mode=args.mode, force=args.force, now=now)
    if result is None:
        print("[DCA] No ETF metrics evaluated (check TIINGO_API_KEY or network).", file=sys.stderr)
        if not preview and not args.prepare_only:
            DeliveryQueue(os.path.dirname(DCA_STATE_PATH), "dca", LOCAL_CONFIG_PATH).drain()
        return 1

    md = result["markdown"]
    if preview:
        print(md)
        return 0

    queue = DeliveryQueue(os.path.dirname(DCA_STATE_PATH), "dca", LOCAL_CONFIG_PATH)
    if result["should_push"]:
        day = now.date().isoformat()
        kind = args.mode
        metrics_list = result["metrics_list"]
        trigger_key = sorted((m.ticker, m.latest_date, m.trigger_reasons) for m in metrics_list if m.triggered_new_level)
        batch = f"dca:{kind}:{day}" if kind == "weekly" else "dca:" + fingerprint(day, trigger_key)
        title = result["title"]
        report_dir = os.path.dirname(DCA_REPORT_PATH)
        record = queue.enqueue(batch, title, notification_body(md, "dca", day, kind, batch), kind,
                               metadata={"report": md})
        archive_report(report_dir, "dca", day, kind, batch, record["metadata"]["report"])
    _save_json(PRICES_CACHE_PATH, result["updated_cache"])
    _save_json(DCA_STATE_PATH, result["updated_state"])
    return 0 if args.prepare_only else queue.drain()


if __name__ == "__main__":
    sys.exit(main())
