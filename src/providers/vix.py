"""Free, no-API-key Cboe VIX fear index provider (FRED primary -> Cboe CSV fallback)."""

from __future__ import annotations

import csv
import io
import sys
import urllib.error
import urllib.request
from typing import Any

from src.analyzer import SmartSignal
from src.http_utils import get_ssl_context

FRED_VIX_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=VIXCLS"
CBOE_VIX_CSV_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"


def _fetch_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutomaticStockPush/2.0", "Accept": "text/csv,*/*"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_fred_vix_csv(csv_text: str) -> list[tuple[str, float]]:
    """Parse FRED VIXCLS CSV into sorted [(YYYY-MM-DD, close)] pairs."""
    out: list[tuple[str, float]] = []
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)  # header
    for row in reader:
        if len(row) < 2:
            continue
        dt, val = row[0].strip(), row[1].strip()
        if not dt or not val or val == ".":
            continue
        try:
            out.append((dt, float(val)))
        except ValueError:
            continue
    out.sort(key=lambda x: x[0])
    return out


def parse_cboe_vix_csv(csv_text: str) -> list[tuple[str, float]]:
    """Parse Cboe VIX_History.csv (DATE,OPEN,HIGH,LOW,CLOSE) into sorted [(YYYY-MM-DD, close)] pairs."""
    out: list[tuple[str, float]] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        raw_dt = (row.get("DATE") or row.get("Date") or "").strip()
        raw_close = (row.get("CLOSE") or row.get("Close") or "").strip()
        if not raw_dt or not raw_close:
            continue
        # Convert MM/DD/YYYY -> YYYY-MM-DD if needed
        if "/" in raw_dt:
            parts = raw_dt.split("/")
            if len(parts) == 3:
                raw_dt = f"{parts[2]}-{int(parts[0]):02d}-{int(parts[1]):02d}"
        try:
            out.append((raw_dt, float(raw_close)))
        except ValueError:
            continue
    out.sort(key=lambda x: x[0])
    return out


def fetch_vix_series() -> tuple[list[tuple[str, float]], str]:
    """Fetch VIX daily series from FRED (primary) or Cboe (fallback)."""
    try:
        rows = parse_fred_vix_csv(_fetch_text(FRED_VIX_CSV_URL))
        if len(rows) >= 2:
            return rows, "FRED"
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        print(f"[VIX] FRED fetch failed, trying Cboe fallback: {exc}", file=sys.stderr)

    try:
        rows = parse_cboe_vix_csv(_fetch_text(CBOE_VIX_CSV_URL))
        if len(rows) >= 2:
            return rows, "Cboe"
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        print(f"[VIX] Cboe fallback failed: {exc}", file=sys.stderr)

    return [], ""


def evaluate_vix_signals(
    series: list[tuple[str, float]],
    vix_cfg: dict[str, Any],
    prev_state: dict[str, Any],
    source_name: str = "FRED",
) -> tuple[list[SmartSignal], dict[str, Any], dict[str, Any]]:
    """Evaluate VIX fear regime, hysteresis anti-spam lock, and return (signals, snapshot, new_state)."""
    if len(series) < 2:
        return [], {}, dict(prev_state)

    latest_date, latest_val = series[-1]
    _, prev_val = series[-2]
    day_chg_pct = ((latest_val - prev_val) / prev_val * 100.0) if prev_val > 0 else 0.0
    recent_20 = [v for _, v in series[-20:]]
    pct_rank_20 = sum(1 for v in recent_20 if v <= latest_val) / len(recent_20) * 100.0

    levels = sorted(float(x) for x in vix_cfg.get("levels", [20.0, 25.0, 30.0]))
    spike_pct = float(vix_cfg.get("daily_spike_pct", 15.0))
    reset_level = float(vix_cfg.get("reset_level", 18.0))

    cur_threshold = 0.0
    for lv in levels:
        if latest_val >= lv:
            cur_threshold = lv

    if latest_val >= 30.0:
        regime = "极度恐慌"
    elif latest_val >= 25.0:
        regime = "显著恐慌"
    elif latest_val >= 20.0:
        regime = "波动警戒"
    else:
        regime = "低波平稳"

    snapshot = {
        "date": latest_date,
        "close": round(latest_val, 2),
        "prev_close": round(prev_val, 2),
        "day_change_pct": round(day_chg_pct, 2),
        "pct_rank_20d": round(pct_rank_20, 1),
        "regime": regime,
        "source": source_name,
    }

    last_alerted = float(prev_state.get("alerted_threshold", 0.0))
    last_date = str(prev_state.get("last_date", ""))
    reasons: list[str] = []

    if cur_threshold > last_alerted:
        reasons.append(f"首次突破 {cur_threshold:.0f} 警戒线（当前 {latest_val:.2f}）")
        new_alerted = cur_threshold
    elif latest_val < reset_level:
        new_alerted = 0.0
    else:
        new_alerted = last_alerted

    if day_chg_pct >= spike_pct and latest_date != last_date:
        reasons.append(f"单日飙升 {day_chg_pct:+.2f}%（前收 {prev_val:.2f} → {latest_val:.2f}）")

    new_state = {
        "alerted_threshold": new_alerted,
        "last_date": latest_date,
        "last_close": round(latest_val, 2),
    }

    signals: list[SmartSignal] = []
    if reasons:
        score = 92 if latest_val >= 30.0 else 88
        sec_url = (
            "https://fred.stlouisfed.org/series/VIXCLS"
            if source_name == "FRED"
            else "https://www.cboe.com/tradable_products/vix/vix_historical_data"
        )
        signals.append(
            SmartSignal(
                signal_type="RISK",
                source="MACRO_VIX",
                ticker="VIX",
                company="Cboe 恐慌指数",
                actor=f"宏观波动率雷达 ({source_name})",
                actor_tier="macro_vix",
                summary=f"VIX 收于 **{latest_val:.2f}**（日涨跌 `{day_chg_pct:+.2f}%`，{regime}）：{'；'.join(reasons)}",
                event_date=latest_date,
                filing_date=latest_date,
                action_label=f"VIX {regime}",
                source_label="宏观波动率 VIX",
                delta_pct=day_chg_pct,
                is_watchlist=True,
                sec_url=sec_url,
                score=score,
            )
        )

    return signals, snapshot, new_state


def collect_vix_signals(
    cfg: dict[str, Any],
    prev_state: dict[str, Any],
) -> tuple[list[SmartSignal], dict[str, Any], dict[str, Any]]:
    """Fetch and evaluate VIX; returns (signals, snapshot, new_state)."""
    vix_cfg = cfg.get("vix_config", {})
    if not vix_cfg.get("enabled", True):
        return [], {}, dict(prev_state)
    series, source_name = fetch_vix_series()
    if not series:
        return [], {}, dict(prev_state)
    return evaluate_vix_signals(series, vix_cfg, prev_state, source_name=source_name)
