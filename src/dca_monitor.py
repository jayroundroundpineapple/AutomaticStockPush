"""US (QQQ/VOO) & China A-share (A500/CSI300/ChiNext/STAR50) drawdown & smart DCA monitor."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.http_utils import get_ssl_context  # noqa: E402
from src.notifier import resolve_pushplus_token, send_pushplus  # noqa: E402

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


def _load_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _save_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))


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
        if adj is None:
            adj = row.get("close")
        if dt and adj is not None:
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
        "ath": _window_drawdown(series, None, "历史/全库最高"),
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
        reasons.append(f"首次下穿 Level {cur_level}（{level_label}，距{anchor_win.label}高点 -{anchor_dd_abs:.2f}%）")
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
        reasons.append("收盘重新站回 MA200 年线")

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
    )
    return metrics, new_state


def _fmt_px(val: float, unit: str) -> str:
    return f"${val:,.2f}" if unit == "$" else f"{val:,.2f} {unit}"


def _progress_bar(dd_pct: float, max_scale: float = 20.0, width: int = 10) -> str:
    abs_dd = max(0.0, -dd_pct)
    filled = min(width, int(round((abs_dd / max_scale) * width)))
    return "█" * filled + "░" * (width - filled)


def _rsi_tag(rsi: float) -> str:
    if rsi < 30:
        return f"`{rsi:.1f}`（极度超卖 🔥）"
    if rsi < 40:
        return f"`{rsi:.1f}`（偏冷买点 🟢）"
    if rsi <= 65:
        return f"`{rsi:.1f}`（中性正常）"
    return f"`{rsi:.1f}`（偏热注意追高）"


def _render_etf_block(m: EtfDcaMetrics) -> list[str]:
    ath = m.windows["ath"]
    w1m = m.windows["1m"]
    w3m = m.windows["3m"]
    w6m = m.windows["6m"]
    w1y = m.windows["1y"]
    anchor_win = m.windows.get(m.trigger_anchor, ath)
    u = m.unit

    badge = "🚨 **新触发**" if m.triggered_new_level else "📊 **当前状态**"
    level_tag = f"Level {m.current_level}（{m.level_label}）" if m.current_level > 0 else "常态区（未触及回撤阈值）"
    bar = _progress_bar(anchor_win.drawdown_pct)

    lines = [
        f"### {'📉' if m.current_level > 0 else '🛡️'} `{m.display_ticker}`（{m.name} · {m.role}）",
        f"- {badge}：**{level_tag}** → 建议定投倍率：**`{m.multiplier}`**",
    ]
    if m.trigger_reasons:
        lines.append(f"- 🔔 **触发原因**：{'；'.join(m.trigger_reasons)}")
    lines.extend(
        [
            f"- 💵 **最新收盘**（`{m.latest_date}`）：**`{_fmt_px(m.latest_price, u)}`**（日涨跌 `{m.day_change_pct:+.2f}%`）",
            f"- 🌡️ **触发基准（距{anchor_win.label}高点）**：`[{bar}]` **`{anchor_win.drawdown_pct:.2f}%`**（高点 `{_fmt_px(anchor_win.peak_price, u)}` @ `{anchor_win.peak_date}`）",
            "- 🗓️ **多周期高点回撤对比**：",
            f"  - 距 **1个月高点**：`{w1m.drawdown_pct:.2f}%`（`{_fmt_px(w1m.peak_price, u)}` @ `{w1m.peak_date}`）",
            f"  - 距 **3个月高点**：`{w3m.drawdown_pct:.2f}%`（`{_fmt_px(w3m.peak_price, u)}` @ `{w3m.peak_date}`）",
            f"  - 距 **半年高点**：`{w6m.drawdown_pct:.2f}%`（`{_fmt_px(w6m.peak_price, u)}` @ `{w6m.peak_date}`）",
            f"  - 距 **1年高点**：`{w1y.drawdown_pct:.2f}%`（`{_fmt_px(w1y.peak_price, u)}` @ `{w1y.peak_date}`）",
            f"  - 距 **历史高点**：`{ath.drawdown_pct:.2f}%`（`{_fmt_px(ath.peak_price, u)}` @ `{ath.peak_date}`）",
            f"- 🧭 **均线与超卖**：距 `MA120` `{m.ma120_diff_pct:+.2f}%`（`{_fmt_px(m.ma120, u)}`）｜ 距 `MA200` `{m.ma200_diff_pct:+.2f}%`（`{_fmt_px(m.ma200, u)}`）｜ `RSI(14)` {_rsi_tag(m.rsi14)}",
            "",
        ]
    )
    return lines


def render_dca_markdown(metrics_list: list[EtfDcaMetrics], mode: str = "trigger") -> str:
    """Render mobile-friendly visual Markdown cards grouped by US and CN markets (zero tables)."""
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M CST")
    any_triggered = any(m.triggered_new_level for m in metrics_list)
    if mode == "weekly" and not any_triggered:
        header = "# 🌡️ 美股 & A股每周定投体温计"
    else:
        header = "# 🚨 美股 & A股指数回撤加仓提醒"

    lines: list[str] = [
        header,
        f"> 更新时间：`{now_str}` ｜ 覆盖：QQQ / VOO / 中证A500 / 沪深300 / 创业板指 / 科创50",
        "",
    ]

    us_list = [m for m in metrics_list if m.market == "US"]
    cn_list = [m for m in metrics_list if m.market == "CN"]

    if us_list:
        lines.append("## 🇺🇸 美股核心指数（Tiingo 前复权口径）")
        for m in us_list:
            lines.extend(_render_etf_block(m))

    if cn_list:
        lines.append("## 🇨🇳 A股核心指数（腾讯日K线口径）")
        for m in cn_list:
            lines.extend(_render_etf_block(m))

    lines.append("---")
    lines.append("*防刷屏机制：同一档位触发后自动开启冷却锁，仅在跌破更深一档、或反弹至距高点 -2% 内复位后才再次弹窗。*")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="US & China Index Drawdown DCA Monitor")
    ap.add_argument("--mode", choices=["trigger", "weekly"], default="trigger")
    ap.add_argument("--force", action="store_true", help="Send PushPlus even if no new level breached")
    ap.add_argument("--dry-run", action="store_true", help="Do not send PushPlus")
    ap.add_argument("--no-save-state", action="store_true", help="Do not update state/cache files")
    args = ap.parse_args(argv)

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

    for etf_cfg in cfg.get("etfs", []):
        tk = etf_cfg["ticker"]
        src = str(etf_cfg.get("source") or "tiingo")
        existing = prices_cache.get(tk, [])
        series: list[list[Any]] = []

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
                    print(f"[DCA] Tiingo fetch failed for {tk}: {exc}", file=sys.stderr)
                    series = existing
            else:
                print(f"[DCA] TIINGO_API_KEY not set, skipping live update for {tk}", file=sys.stderr)
                series = existing

        if len(series) < 2:
            continue

        updated_cache[tk] = series
        metrics, new_st = evaluate_etf_dca(
            etf_cfg,
            series,
            dca_state.get(tk, {}),
            reset_drawdown_pct=reset_pct,
        )
        metrics_list.append(metrics)
        updated_state[tk] = new_st

    if not metrics_list:
        print("[DCA] No ETF metrics evaluated (check TIINGO_API_KEY or network).", file=sys.stderr)
        return 1

    should_push = args.force or args.mode == "weekly" or any(m.triggered_new_level for m in metrics_list)
    md = render_dca_markdown(metrics_list, mode=args.mode)

    os.makedirs(os.path.dirname(DCA_REPORT_PATH), exist_ok=True)
    with open(DCA_REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(md + "\n")

    if not args.no_save_state:
        _save_json(PRICES_CACHE_PATH, updated_cache)
        _save_json(DCA_STATE_PATH, updated_state)

    if not should_push:
        print("[DCA] No new drawdown threshold breached and not weekly mode; skipping PushPlus.")
        return 0

    today_cn = datetime.now(CST).strftime("%m-%d")
    triggered_names = [m.display_ticker for m in metrics_list if m.triggered_new_level]
    if triggered_names:
        title = f"🚨 {today_cn} {'/'.join(triggered_names)} 回撤加仓提醒"
    else:
        title = f"🌡️ {today_cn} 美股&A股每周定投体温计"

    token = resolve_pushplus_token(LOCAL_CONFIG_PATH)
    send_pushplus(title=title, markdown_content=md, token=token, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
