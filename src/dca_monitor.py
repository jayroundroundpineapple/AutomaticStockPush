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
from src.market_sessions import latest_close_day, session_intervals
from src.v1_format import (  # noqa: E402
    UNIFIED_DISCLAIMER,
    ascii_progress_bar,
    format_v1_buy_side_l5,
    format_v1_header,
    mmdd_from_iso,
)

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
    trend_changed: bool = False
    source: str = "历史缓存（来源未记录）"
    adjustment: str = "未记录"
    close_type: str = "历史日线"
    close_at: str = ""
    level_entered_on: str = ""

    @property
    def has_event(self) -> bool:
        return not self.freshness and (self.triggered_new_level or self.trend_changed)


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
            out.append([dt, round(float(adj), 4), {"source": "Tiingo", "adjustment": "复权", "close_type": "完成日线"}])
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
                out.append([dt, round(close_px, 4), {"source": "腾讯", "adjustment": "前复权" if node.get("qfqday") else "原始日线", "close_type": "完成日线"}])
    return out


def merge_price_series(existing: list[list[Any]], incoming: list[list[Any]]) -> list[list[Any]]:
    """Merge and sort [date, price] series cleanly without duplicates."""
    merged = {}
    for row in [*existing, *incoming]:
        if isinstance(row, list) and len(row) >= 2:
            merged[str(row[0])] = row
    return [merged[day] for day in sorted(merged)]


def _price_source_path() -> str:
    return os.path.join(os.path.dirname(PRICES_CACHE_PATH), "dca_price_sources.json")


def _documented_close(meta):
    return (isinstance(meta, dict) and meta.get("source") in ("腾讯", "Tiingo")
            and meta.get("adjustment") in ("复权", "前复权", "原始日线", "供应商日线（细分口径未记录）")
            and meta.get("close_type") == "完成日线")


def _source_rows(prices, groups):
    """Reattach metadata only when the stored evidence matches both date and price."""
    evidence = {day: (price, group["meta"]) for group in groups for day, price in group["prices"]}
    rows = []
    for row in prices:
        day, price = row[:2]
        previous = evidence.get(day)
        meta = row[2] if len(row) > 2 else None
        if len(row) == 2 and previous and price == previous[0]:
            meta = previous[1]
        if _documented_close(meta):
            rows.append([day, price, meta])
        else:
            rows.append([day, price])
    return rows


def _source_groups(rows):
    by_basis = {}
    for row in rows:
        if len(row) == 3:
            meta = row[2]
            basis = (meta["source"], meta["adjustment"], meta["close_type"])
            group = by_basis.setdefault(basis, {"meta": meta, "prices": []})
            group["prices"].append(row[:2])
    return list(by_basis.values())


def _verified_tail(rows):
    if not rows or len(rows[-1]) != 3:
        return []
    basis = rows[-1][2]
    index = len(rows) - 1
    while index > 0 and len(rows[index - 1]) == 3 and rows[index - 1][2] == basis:
        index -= 1
    return rows[index:]


def verified_price_series(prices, source_groups):
    """Return the contiguous, same-basis tail of documented completed bars for a ticker.

    prices are the legacy [date, price] rows. source_groups is the corresponding
    ticker entry in dca_price_sources.json; an absent record gives no verified series.
    """
    return _verified_tail(_source_rows(prices, source_groups))


def _save_price_caches(result):
    # Each file is atomically replaced. If interrupted between writes the reader's
    # date+price join cannot attach new metadata to a different old close.
    _save_json(_price_source_path(), result["updated_sources"])
    _save_json(PRICES_CACHE_PATH, result["updated_cache"])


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
    peak_dt, peak_px = max(sub, key=lambda x: float(x[1]))[:2]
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

    trend_changed = bool(ma200_cross and latest_date != last_date)
    if trend_changed and ma200_cross == "CROSSED_BELOW":
        reasons.append("收盘跌破 MA200 年线")
    elif trend_changed:
        reasons.append("收盘重新站上 MA200")

    entered = latest_date if triggered else str(prev_etf_state.get("level_entered_on") or "")
    if not new_alerted:
        entered = ""
    new_state = {
        "level_entered_on": entered,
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
        trend_changed=trend_changed,
        level_entered_on=entered,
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
    anchor = m.windows[m.trigger_anchor]
    bar = ascii_progress_bar(anchor.drawdown_pct, full_scale_pct=20.0)
    if m.has_event and m.trigger_reasons:
        status_tail = "；".join(m.trigger_reasons)
    elif m.current_level == 0:
        status_tail = "未触及加仓门槛，按基准计划定投"
    else:
        status_tail = "维持当前档位，无新阈值突破"
    if m.freshness:
        status = "数据待核验，暂停档位判断"
    elif m.triggered_new_level:
        status = f"新进 Level {m.current_level}（{m.level_label}），规则倍率 {m.multiplier}｜{status_tail}"
    elif m.trend_changed:
        status = f"原档位 L{m.current_level}；趋势变化：{status_tail}，无新进档"
    else:
        status = f"当前 Level {m.current_level}（{m.level_label}），规则倍率 {m.multiplier}｜{status_tail}"
    if m.level_entered_on and not m.freshness:
        status += f"；本轮最高已提醒档位进入日 {m.level_entered_on}"
    lines = [
        f"### {m.display_ticker} · {m.name}（{m.role}）",
        f"- 🌡️ 当前状态：{status}",
        f"- 🧾 最新收盘：{m.latest_date} · {_fmt_px(m.latest_price, m.unit)}（{m.day_change_pct:+.2f}%）",
        f"- 数据来源：{m.source} · {m.adjustment} · {m.close_type} · {m.close_at or m.latest_date}",
        f"- 🌡️ 触发基准：{bar} {anchor.drawdown_pct:.2f}%（{anchor.label}高点 {_fmt_px(anchor.peak_price, m.unit)} @ {anchor.peak_date}）",
        f"- 📌 多周期对比：{horizons}",
        f"- 🧭 均线与超卖：{' · '.join(averages) if averages else '样本累计中'}",
    ]
    if m.freshness:
        lines.append(f"- ⚠️ 口径说明：{m.freshness}")
    return lines


def _rank_dca_metrics(metrics: list[EtfDcaMetrics]) -> list[EtfDcaMetrics]:
    return sorted(
        metrics,
        key=lambda m: (
            bool(m.triggered_new_level),
            int(m.current_level),
            abs(float(m.windows[m.trigger_anchor].drawdown_pct)),
        ),
        reverse=True,
    )


def _dca_product_name(metrics: list[EtfDcaMetrics], mode: str) -> str:
    markets = {m.market.upper() for m in metrics if m.market}
    if markets == {"US"}:
        return "美股定投体温" if mode == "weekly" else "美股回撤加仓"
    if markets == {"CN"}:
        return "A股定投体温" if mode == "weekly" else "A股回撤加仓"
    return "指数定投体温" if mode == "weekly" else "指数回撤加仓"


def _dca_headline_summary(metrics: list[EtfDcaMetrics], mode: str) -> str:
    ranked = _rank_dca_metrics([m for m in metrics if not m.freshness])
    if not ranked:
        return "暂无有效指数行情数据"
    triggered = [m for m in ranked if m.triggered_new_level]
    if not triggered and mode != "weekly" and any(m.trend_changed for m in ranked):
        return "MA200 趋势变化，本轮无新增回撤档位"
    focus = triggered if triggered else [m for m in ranked if m.current_level > 0]
    if not focus:
        if mode == "weekly":
            top = ranked[0]
            dd = top.windows[top.trigger_anchor].drawdown_pct
            return f"各标的回撤均未达 1 档，最大 {top.display_ticker} {dd:.1f}%，维持 1.0x"
        return "本轮无新增回撤档位触发，维持原定投节奏"
    parts = [
        f"{m.display_ticker} {m.windows[m.trigger_anchor].drawdown_pct:.1f}% L{m.current_level}({m.multiplier})"
        for m in focus[:2]
    ]
    action = "触发加仓档位" if triggered else "仍处加仓区间"
    return "；".join(parts) + f"，{action}"


def dca_title(metrics: list[EtfDcaMetrics], mode: str) -> str:
    product = _dca_product_name(metrics, mode)
    ranked = _rank_dca_metrics([m for m in metrics if not m.freshness])
    if mode == "weekly":
        active = [m for m in ranked if m.triggered_new_level or m.current_level > 0]
        picks = active[:2] if active else ranked[:1]
        if not picks:
            return f"{product}｜每周定投温度"
        pills = [f"{m.display_ticker} {m.windows[m.trigger_anchor].drawdown_pct:.1f}% L{m.current_level}" for m in picks]
        return f"{product}｜{' · '.join(pills)}"
    triggered = [m for m in ranked if m.triggered_new_level]
    if not triggered:
        return "指数趋势｜MA200 穿越，无新增档位" if any(m.trend_changed for m in ranked) else f"{product}｜无新增档位触发"
    pills = []
    for m in triggered[:2]:
        dd = m.windows[m.trigger_anchor].drawdown_pct
        pills.append(f"{m.display_ticker} {dd:.1f}% L{m.current_level} {m.multiplier}")
    tail = f" 等{len(triggered)}项" if len(triggered) > 2 else ""
    return f"{product}｜{' · '.join(pills)}{tail}"


def _dca_buy_side_l5(metrics_list: list[EtfDcaMetrics], mode: str) -> str:
    ranked = _rank_dca_metrics([m for m in metrics_list if not m.freshness])
    triggered = [m for m in ranked if m.triggered_new_level]
    deepest = ranked[0] if ranked else None
    max_mult = deepest.multiplier if deepest else "1.0x"
    if not ranked:
        wl_note = "收盘数据待核验，暂停判断。"
    elif not triggered and any(m.trend_changed for m in ranked) and mode != "weekly":
        wl_note = "本轮仅有均线趋势变化，未进入新的回撤档。"
    elif triggered:
        wl_note = f"本轮触发 {len(triggered)} 项（最高 {triggered[0].display_ticker} L{triggered[0].current_level} · {triggered[0].multiplier}），已达到配置的回撤条件。"
    elif deepest and deepest.current_level > 0:
        wl_note = f"{deepest.display_ticker} 当前位于 L{deepest.current_level}（建议倍率 {max_mult}），暂未突破下一档，按现有倍率定投即可。"
    else:
        wl_note = "已选指数均未触及回撤第 1 档，按基准 1.0x 定期执行。"
    oversold = [m.display_ticker for m in ranked if m.sample_count >= 15 and m.rsi14 <= 35.0]
    below_ma200 = [m.display_ticker for m in ranked if m.sample_count >= 200 and m.ma200_diff_pct < 0]
    mkt_bits = []
    if below_ma200:
        mkt_bits.append(f"跌破 MA200：{'、'.join(below_ma200)}")
    if oversold:
        mkt_bits.append(f"RSI(14)≤35 超卖：{'、'.join(oversold)}")
    mkt_note = "；".join(mkt_bits) if mkt_bits else "主要指数均未现深跌共振，维持中性估值节奏。"
    if not ranked:
        mkt_note = "可核验的技术指标样本不足。"
    flow_note = (
        "回撤档位依据指数自身收盘回撤触发，MA200 穿越单列为趋势变化，单日涨跌不改变分档阈值。"
        if mode != "weekly"
        else "本周以最新收盘点位与多周期高点重算体温档位，作为下周期分批投入基准。"
    )
    discipline_note = "同档位滞回防抖期间不重复加码，等待回撤加深至下一档或反弹至高点 -2% 内再重置。"
    return format_v1_buy_side_l5(
        watchlist_note=wl_note,
        market_note=mkt_note,
        flow_note=flow_note,
        discipline_note=discipline_note,
        engine="规则",
    )


def render_dca_markdown(metrics_list: list[EtfDcaMetrics], mode: str = "trigger") -> str:
    now_dt = datetime.now(CST)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M CST")
    dates = sorted({str(m.latest_date or "") for m in metrics_list if m.latest_date})
    window = f"{dates[0]} ~ {dates[-1]}" if dates else now_dt.strftime("%Y-%m-%d ~ %Y-%m-%d")
    mmdd = mmdd_from_iso(dates[-1] if dates else "", now=now_dt)
    title_text = dca_title(metrics_list, mode)
    mark = "🌡️" if mode == "weekly" else "🚨"
    tickers_cov = "、".join(m.display_ticker for m in metrics_list) or "无"
    sources = " / ".join(dict.fromkeys(m.source for m in metrics_list)) or "来源待核验"
    header = format_v1_header(
        window=window,
        generated_at=now_str,
        engine="规则",
        coverage=f"{len(metrics_list)} 只指数（{tickers_cov} · {sources}）",
        headline=_dca_headline_summary(metrics_list, mode),
        now=now_dt,
    )
    lines = [f"# {mark} {mmdd} {title_text}", header, ""]
    if mode == "weekly":
        changes = [(m, text) for m in metrics_list for text in m.weekly_changes]
        lines.append("## 📌 近 7 日档位变化")
        if not changes:
            lines.append("- 本周未触发新档位切换或 MA200 穿越。")
        else:
            lines.extend(f"- {m.display_ticker} · {text}" for m, text in changes)
        lines.append("")
    for key, heading in (("US", "美股核心指数"), ("CN", "A股核心指数")):
        chosen = [m for m in metrics_list if m.market == key and (mode == "weekly" or m.has_event)]
        if chosen:
            lines.append(f"## 📈 {heading}")
            for m in chosen:
                lines.extend(_render_etf_block(m))
            lines.append("")
    stale = [m for m in metrics_list if m.freshness]
    if stale and mode != "weekly":
        lines.extend(["📌 口径异常：" + "；".join(f"{m.display_ticker} {m.freshness}" for m in stale), ""])
    lines.extend([_dca_buy_side_l5(metrics_list, mode), "", UNIFIED_DISCLAIMER])
    return "\n".join(lines).rstrip()


def render_dca_brief_markdown(metrics_list: list[EtfDcaMetrics], session: str, slot: str) -> str:
    """Render scheduled pre-open / post-close index status card in v1 format."""
    now_dt = datetime.now(CST)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M CST")
    mkt = session.strip().upper()
    mkt_label = "A股宽基" if mkt == "CN" else "美股宽基"
    slot_label = "开盘前15分钟" if slot == "pre_open" else "收盘后30分钟"
    chosen = [m for m in metrics_list if m.market.upper() == mkt]
    dates = sorted({str(m.latest_date or "") for m in chosen if m.latest_date})
    window = f"{dates[0]} ~ {dates[-1]}" if dates else now_dt.strftime("%Y-%m-%d ~ %Y-%m-%d")
    mmdd = mmdd_from_iso(dates[-1] if dates else "", now=now_dt)
    mark = "🌡️" if slot == "pre_open" else "📊"
    headline = _dca_headline_summary(chosen, "weekly") if chosen else "暂无可展示的指数数据"
    cov = f"{len(chosen)} 只{mkt_label}（{'、'.join(m.display_ticker for m in chosen)}）" if chosen else mkt_label
    header = format_v1_header(
        window=window,
        generated_at=now_str,
        engine="规则",
        coverage=cov,
        headline=headline,
        now=now_dt,
    )
    lines = [f"# {mark} {mmdd} {mkt_label}{slot_label}", header, ""]
    if not chosen:
        lines.extend(["暂无可展示的指数数据。", "", UNIFIED_DISCLAIMER])
        return "\n".join(lines)
    lines.append(f"## 📈 {mkt_label}定投温度读数")
    for m in chosen:
        lines.extend(_render_etf_block(m))
    lines.extend(["", _dca_buy_side_l5(chosen, "weekly"), "", UNIFIED_DISCLAIMER])
    return "\n".join(lines).rstrip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="US & China Index Drawdown DCA Monitor")
    ap.add_argument("--mode", choices=["trigger", "weekly"], default="trigger")
    ap.add_argument("--market", choices=["all", "cn", "us"], default="all")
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
    """Use completed daily bars only; a current quote cannot authenticate an EOD close."""
    count = 15 if len(existing) >= 252 and len(existing[-1]) > 2 and existing[-1][2].get("source") == "腾讯" else 2000
    for suffix in (".OQ", ".AM", ".N", ""):
        try:
            rows = fetch_tencent_kline(f"us{ticker}{suffix}", count=count)
        except (ValueError, RuntimeError, OSError):
            continue
        completed = [r for r in rows if str(r[0]) <= expected]
        if completed:
            return completed
    return []


def evaluate_dca_report(
    mode: str = "weekly",
    force: bool = False,
    now: datetime | None = None,
    ignore_state: bool = False,
    market: str = "all",
    prior_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Evaluate the selected market only. Pass a durable prior_state for independent consumers.

    ignore_state is accepted for old callers; it never clears hysteresis.
    """
    ref_now = now or datetime.now(CST)
    tiingo_token = os.environ.get("TIINGO_API_KEY", "").strip()
    if not tiingo_token and os.path.exists(LOCAL_CONFIG_PATH):
        tiingo_token = str(_load_json(LOCAL_CONFIG_PATH, {}).get("tiingo_api_key") or "").strip()

    cfg = _load_json(DCA_CONFIG_PATH, {})
    prices_cache: dict[str, list[list[Any]]] = _load_json(PRICES_CACHE_PATH, {})
    dca_state: dict[str, dict[str, Any]] = _load_json(DCA_STATE_PATH, {}) if prior_state is None else prior_state
    reset_pct = float(cfg.get("reset_drawdown_pct", 2.0))

    metrics_list: list[EtfDcaMetrics] = []
    source_cache = _load_json(_price_source_path(), {})
    updated_cache = {tk: [r[:2] for r in rows] for tk, rows in prices_cache.items()}
    updated_sources = dict(source_cache)
    # Normalize experimental inline-source caches, including other markets, before
    # writing the shared legacy file. This also preserves their source evidence.
    for tk, rows in prices_cache.items():
        if any(len(r) > 2 for r in rows):
            updated_sources[tk] = _source_groups(_source_rows(rows, source_cache.get(tk, [])))
    updated_state = dict(dca_state)

    missing: list[str] = []
    selected_etfs = [etf for etf in cfg.get("etfs", [])
                     if market.lower() == "all" or etf["market"].lower() == market.lower()]
    expected_tickers = [etf["ticker"] for etf in selected_etfs]
    for etf_cfg in selected_etfs:
        tk = etf_cfg["ticker"]
        src = str(etf_cfg.get("source") or "tiingo")
        existing = _source_rows(prices_cache.get(tk, []), updated_sources.get(tk, []))
        verified = _verified_tail(existing)
        incoming: list[list[Any]] = []

        expected = latest_close_day(etf_cfg["market"], ref_now)
        verified_source = "腾讯" if src == "tencent" else "Tiingo"
        if src == "tencent":
            try:
                count = 30 if len(verified) >= 300 and verified[-1][2]["source"] == "腾讯" else 2000
                incoming = fetch_tencent_kline(tk, count=count)
            except Exception as exc:  # noqa: BLE001
                print(f"[DCA] Tencent fetch failed for {tk}: {exc}", file=sys.stderr)
        else:
            if tiingo_token:
                try:
                    if len(verified) >= 252 and verified[-1][2]["source"] == "Tiingo":
                        last_dt = datetime.strptime(str(verified[-1][0]), "%Y-%m-%d").date()
                        start_dt = (last_dt - timedelta(days=7)).isoformat()
                    else:
                        start_dt = str(etf_cfg.get("start_date") or cfg.get("history_start_date", "1999-01-01"))
                    incoming = fetch_tiingo_eod(tk, start_dt, tiingo_token)
                except Exception as exc:  # noqa: BLE001
                    print(f"[DCA] Tiingo fetch failed for {tk}: {type(exc).__name__}", file=sys.stderr)
            else:
                print(f"[DCA] TIINGO_API_KEY not set, skipping live update for {tk}", file=sys.stderr)
            if not any(str(row[0]) == expected for row in incoming):
                fb_rows = _fetch_us_close_fallback(tk, expected, verified)
                if fb_rows:
                    verified_source = "腾讯"
                    incoming = fb_rows

        # Legacy adapters can return a single batch of plain daily bars. Their provenance
        # is known for this response; never infer a basis for untouched historical rows.
        fresh = []
        for row in incoming:
            day, px = row[:2]
            if not expected or str(day) > expected or not math.isfinite(float(px)) or float(px) <= 0:
                continue
            meta = row[2] if len(row) > 2 else {
                "source": verified_source,
                "adjustment": "复权" if verified_source == "Tiingo" else "供应商日线（细分口径未记录）",
                "close_type": "完成日线",
            }
            if _documented_close(meta):
                fresh.append([day, px, meta])
        joined = merge_price_series(existing, fresh)
        if joined:
            updated_cache[tk] = [r[:2] for r in joined]
        groups = _source_groups(joined)
        if groups or tk in updated_sources:
            updated_sources[tk] = groups
        eligible = [r for r in joined if not expected or str(r[0]) <= expected]
        series = _verified_tail(eligible)
        if len(series) < 2:
            missing.append(etf_cfg.get("display_ticker", tk))
            continue

        prev_state = dca_state.get(tk, {})
        metrics, new_st = evaluate_etf_dca(
            etf_cfg,
            series,
            prev_state,
            reset_drawdown_pct=reset_pct,
        )
        meta = series[-1][2]
        metrics.source = meta["source"]
        metrics.adjustment = meta["adjustment"]
        metrics.close_type = meta["close_type"]
        day = datetime.fromisoformat(metrics.latest_date).date()
        intervals = session_intervals(metrics.market, day)
        metrics.close_at = intervals[-1][1].isoformat() if intervals else ""
        prior = dca_state.get(tk, {})
        recent = (ref_now.date() - timedelta(days=6)).isoformat()
        history = [e for e in prior.get("events", []) if recent <= e.get("date", "")]
        required = {"1y": 252, "6m": 126, "3m": 63, "1m": 21}.get(metrics.trigger_anchor, 2)
        if not expected:
            metrics.freshness = "交易日历待核验，暂停触发"
        elif len(series) < required:
            metrics.freshness = f"收盘样本 {len(series)}/{required} 条，暂停触发"
        elif expected != metrics.latest_date or not any(str(row[0]) == expected for row in fresh):
            metrics.freshness = f"缓存截至 {metrics.latest_date}，未获取应有收盘 {expected}，暂停触发"
        if metrics.freshness:
            metrics.triggered_new_level = False
            metrics.trend_changed = False
            metrics.trigger_reasons = []
        else:
            if metrics.trigger_reasons:
                history.append({"date": metrics.latest_date, "reasons": metrics.trigger_reasons})
            new_st["events"] = history
            updated_state[tk] = new_st
        metrics.weekly_changes = [f"{e['date']} · {'；'.join(e['reasons'])}" for e in history]
        metrics_list.append(metrics)

    # A selected historical cache is still a completed coverage check. Report a
    # paused run even when none of its rows can authenticate a calculation.
    if (not metrics_list and not any(updated_cache.get(tk) for tk in expected_tickers)
            and updated_cache == prices_cache and updated_sources == source_cache):
        return None

    cn_metrics = [m for m in metrics_list if m.market == "CN"]
    us_metrics = [m for m in metrics_list if m.market == "US"]
    cn_should_push = bool(cn_metrics) and (force or mode == "weekly" or any(m.has_event for m in cn_metrics))
    us_should_push = bool(us_metrics) and (force or mode == "weekly" or any(m.has_event for m in us_metrics))
    should_push = cn_should_push or us_should_push
    md = render_dca_markdown(metrics_list, mode=mode)
    cn_md = render_dca_markdown(cn_metrics, mode=mode) if cn_metrics else ""
    us_md = render_dca_markdown(us_metrics, mode=mode) if us_metrics else ""
    if missing:
        md += "\n覆盖不足：" + "、".join(missing) + " 无足够的已核实收盘价，暂停触发。"

    return {
        "now": ref_now,
        "expected_tickers": expected_tickers,
        "missing_tickers": sorted(set(expected_tickers) - {m.ticker for m in metrics_list}),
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
        "updated_sources": updated_sources,
        "updated_state": updated_state,
    }


def _run(args: argparse.Namespace) -> int:
    now = datetime.now(CST)
    preview = preview_only(args)
    result = evaluate_dca_report(mode=args.mode, force=args.force, now=now, market=getattr(args, "market", "all"))
    if result is None:
        print("[DCA] No ETF metrics evaluated (check TIINGO_API_KEY or network).", file=sys.stderr)
        if not preview and not args.prepare_only:
            DeliveryQueue(os.path.dirname(DCA_STATE_PATH), "dca", LOCAL_CONFIG_PATH).drain()
        return 1

    req_market = getattr(args, "market", "all") or "all"
    if req_market == "cn":
        batches = [("cn", result["cn_should_push"], result["cn_title"], result["cn_markdown"],
                    [m for m in result["metrics_list"] if m.market == "CN"])]
    elif req_market == "us":
        batches = [("us", result["us_should_push"], result["us_title"], result["us_markdown"],
                    [m for m in result["metrics_list"] if m.market == "US"])]
    else:
        batches = [
            (mkt_k, result[f"{mkt_k}_should_push"], result[f"{mkt_k}_title"], result[f"{mkt_k}_markdown"],
             [m for m in result["metrics_list"] if m.market == mkt_k.upper()])
            for mkt_k in ("us", "cn")
            if result.get(f"{mkt_k}_markdown")
        ]

    if preview:
        shown = [md_txt for _, _, _, md_txt, _ in batches if md_txt] or [result["markdown"]]
        print("\n\n---\n\n".join(shown))
        return 0

    queue = DeliveryQueue(os.path.dirname(DCA_STATE_PATH), "dca", LOCAL_CONFIG_PATH)
    day = now.date().isoformat()
    mmdd = mmdd_from_iso(day, now=now)
    kind = args.mode
    mark = "🌡️" if kind == "weekly" else "🚨"
    report_dir = os.path.dirname(DCA_REPORT_PATH)
    for mkt_k, push_flag, raw_title, mkt_md, mkt_metrics in batches:
        if not push_flag or not mkt_md:
            continue
        trigger_key = sorted((m.ticker, m.latest_date, m.trigger_reasons) for m in mkt_metrics if m.has_event)
        if kind == "weekly":
            batch = f"dca:{kind}:{mkt_k}:{day}"
        elif trigger_key:
            batch = "dca:" + fingerprint(mkt_k, trigger_key)
        else:
            batch = "dca:" + fingerprint(day, mkt_k, "forced")
        full_title = f"{mark} {mmdd} {raw_title}" if raw_title and not raw_title.startswith((mark, "🚨", "🌡️")) else raw_title
        record = queue.enqueue(batch, full_title, notification_body(mkt_md, "dca", day, kind, batch), kind,
                               metadata={"report": mkt_md})
        archive_report(report_dir, "dca", day, kind, batch, record["metadata"]["report"])
    _save_price_caches(result)
    _save_json(DCA_STATE_PATH, result["updated_state"])
    return 0 if args.prepare_only else queue.drain()


if __name__ == "__main__":
    sys.exit(main())
