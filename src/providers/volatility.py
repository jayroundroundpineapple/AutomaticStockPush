"""VIX (S&P 500) & VXN (Nasdaq-100) volatility monitor and alert card renderer (pure stdlib, zero API key)."""

from __future__ import annotations

from datetime import datetime, timezone
import csv
import sys
from typing import Any

from src.market_sessions import latest_close_day
from src.providers.vix import (
    CBOE_VIX_CSV_URL,
    FRED_VIX_CSV_URL,
    _fetch_text,
    fetch_vix_series,
    parse_cboe_vix_csv,
    parse_fred_vix_csv,
)

FRED_VXN_CSV_URL = FRED_VIX_CSV_URL.replace("VIXCLS", "VXNCLS")
CBOE_VXN_CSV_URL = CBOE_VIX_CSV_URL.replace("VIX_History", "VXN_History")

# Industry-standard historical regime bands (objective volatility readings, non-advisory)
VOL_THRESHOLDS: dict[str, dict[str, float]] = {
    "VIX": {"low": 12.0, "warn": 20.0, "red": 25.0, "extreme": 30.0, "spike_pct": 15.0},
    "VXN": {"low": 15.0, "warn": 25.0, "red": 30.0, "extreme": 35.0, "spike_pct": 15.0},
}


def fetch_vxn_series(expected_date: str = "") -> tuple[list[tuple[str, float]], str]:
    """Fetch Cboe VXN (Nasdaq-100 Volatility Index) daily close series via FRED primary -> Cboe CSV fallback."""
    best: list[tuple[str, float]] = []
    source = ""
    for url, parser, name in (
        (FRED_VXN_CSV_URL, parse_fred_vix_csv, "FRED"),
        (CBOE_VXN_CSV_URL, parse_cboe_vix_csv, "Cboe"),
    ):
        try:
            rows = parser(_fetch_text(url))
            if expected_date:
                rows = [r for r in rows if r[0] <= expected_date]
            if len(rows) >= 2:
                if not expected_date or rows[-1][0] == expected_date:
                    return rows, name
                if not best or rows[-1][0] > best[-1][0]:
                    best, source = rows, name
        except (OSError, ValueError, csv.Error) as exc:
            print(f"[VXN] {name} fetch failed: {type(exc).__name__}", file=sys.stderr)
    return best, source


def classify_volatility(
    index_name: str,
    series: list[tuple[str, float]],
    source_name: str = "FRED",
) -> dict[str, Any]:
    """Classify latest VIX/VXN reading into objective regime & red-alert flag."""
    if len(series) < 2:
        return {}
    key = index_name.strip().upper()
    th = VOL_THRESHOLDS.get(key, VOL_THRESHOLDS["VIX"])
    latest_date, latest_val = series[-1]
    _, prev_val = series[-2]
    day_chg_pct = ((latest_val - prev_val) / prev_val * 100.0) if prev_val > 0 else 0.0
    recent_20 = [v for _, v in series[-20:]]
    pct_rank_20 = sum(1 for v in recent_20 if v <= latest_val) / len(recent_20) * 100.0

    is_red = False
    reasons: list[str] = []
    if latest_val >= th["extreme"]:
        icon, regime = "🔴", "极度恐慌"
        is_red = True
        reasons.append(f"≥ {th['extreme']:.0f} 极度恐慌线")
    elif latest_val >= th["red"]:
        icon, regime = "🔴", "显著恐慌"
        is_red = True
        reasons.append(f"≥ {th['red']:.0f} 高位标红线")
    elif latest_val >= th["warn"]:
        icon, regime = "🟠", "波动放大"
    elif latest_val <= th["low"]:
        icon, regime = "🔴", "极低波动警戒"
        is_red = True
        reasons.append(f"≤ {th['low']:.0f} 历史极低波区")
    else:
        icon, regime = "🟢", "低波平稳"

    if day_chg_pct >= th["spike_pct"]:
        icon = "🔴"
        is_red = True
        reasons.append(f"单日飙升 {day_chg_pct:+.2f}%")

    return {
        "index": key,
        "date": latest_date,
        "close": round(latest_val, 2),
        "prev_close": round(prev_val, 2),
        "day_change_pct": round(day_chg_pct, 2),
        "pct_rank_20d": round(pct_rank_20, 1),
        "icon": icon,
        "regime": regime,
        "is_red": is_red,
        "reasons": reasons,
        "source": source_name,
    }


def collect_vix_vxn_snapshots(now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Fetch both VIX and VXN latest close snapshots cleanly."""
    expected = latest_close_day("US", now or datetime.now(timezone.utc))
    out: dict[str, dict[str, Any]] = {}
    vix_series, vix_src = fetch_vix_series(expected)
    if vix_series:
        out["VIX"] = classify_volatility("VIX", vix_series, source_name=vix_src)
    vxn_series, vxn_src = fetch_vxn_series(expected)
    if vxn_series:
        out["VXN"] = classify_volatility("VXN", vxn_series, source_name=vxn_src)
    return out


def render_volatility_card(snapshots: dict[str, dict[str, Any]]) -> tuple[str, bool]:
    """Render concise Markdown section for VIX & VXN; returns (markdown, has_red_alert)."""
    items = [snapshots[k] for k in ("VIX", "VXN") if snapshots.get(k)]
    if not items:
        return "", False

    has_red = any(bool(it.get("is_red")) for it in items)
    heading = (
        "## 🔴 VIX & VXN 波动率标红提醒"
        if has_red
        else "## 🌡️ VIX & VXN 波动率监测"
    )
    labels = {"VIX": "VIX（标普500恐慌指数）", "VXN": "VXN（纳指100波动率）"}
    lines = [heading, ""]
    for it in items:
        idx = it["index"]
        reason_str = f" · **{'；'.join(it['reasons'])}**" if it.get("reasons") else ""
        lines.append(
            f"- {it['icon']} **{labels.get(idx, idx)}**：收于 **`{it['close']:.2f}`**"
            f"（日涨跌 `{it['day_change_pct']:+.2f}%`，近20日分位 {it['pct_rank_20d']:.0f}%，{it['regime']}，"
            f"数据日 {it['date']}）{reason_str}"
        )
    lines.append(
        "- 📏 **标红区间参考**：VIX `≥25`（极恐≥30）或 `≤12` 标红；VXN `≥30`（极恐≥35）或 `≤15` 标红；任一单日飙升 `≥+15%` 标红。"
    )
    return "\n".join(lines), has_red
