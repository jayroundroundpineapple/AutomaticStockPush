"""Free, no-API-key Cboe Equity Put/Call Ratio sentiment provider."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import sys
import urllib.error
import urllib.request
from typing import Any

from src.analyzer import SmartSignal
from src.http_utils import get_ssl_context
from src.market_sessions import latest_close_day

CBOE_EQUITY_PCR_URL = "https://cdn.cboe.com/resources/options/volume_and_call_put_ratios/equitypc.csv"
CBOE_TOTAL_PCR_URL = "https://cdn.cboe.com/resources/options/volume_and_call_put_ratios/totalpc.csv"


def _fetch_text(url: str, timeout: int = 18) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutomaticStockPush/2.0", "Accept": "text/csv,*/*"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_cboe_pcr_csv(csv_text: str) -> list[tuple[str, float]]:
    """Parse Cboe equitypc.csv / totalpc.csv into sorted [(YYYY-MM-DD, pcr_ratio)] pairs."""
    lines = csv_text.splitlines()
    # Skip Cboe disclaimer header lines until the actual CSV column header ("DATE,CALL,PUT,TOTAL,P/C Ratio")
    start_idx = 0
    for idx, line in enumerate(lines[:10]):
        if "DATE" in line.upper() and "P/C" in line.upper():
            start_idx = idx
            break
    if start_idx >= len(lines):
        return []

    out: list[tuple[str, float]] = []
    reader = csv.DictReader(io.StringIO("\n".join(lines[start_idx:])))
    for row in reader:
        raw_dt = ""
        raw_pcr = ""
        for k, v in row.items():
            if not k or v is None:
                continue
            ku = k.strip().upper()
            if ku == "DATE":
                raw_dt = v.strip()
            elif "P/C" in ku or "RATIO" in ku:
                raw_pcr = v.strip()
        if not raw_dt or not raw_pcr:
            continue
        if "/" in raw_dt:
            parts = raw_dt.split("/")
            if len(parts) == 3:
                raw_dt = f"{parts[2]}-{int(parts[0]):02d}-{int(parts[1]):02d}"
        try:
            out.append((raw_dt, float(raw_pcr)))
        except ValueError:
            continue
    out.sort(key=lambda x: x[0])
    return out


def fetch_cboe_pcr_series(expected_date: str = "") -> tuple[list[tuple[str, float]], str]:
    """Fetch Cboe Put/Call Ratio series (Equity PCR primary -> Total PCR fallback)."""
    best, source = [], ""
    for url, label in ((CBOE_EQUITY_PCR_URL, "Cboe Equity PCR"), (CBOE_TOTAL_PCR_URL, "Cboe Total PCR")):
        try:
            rows = parse_cboe_pcr_csv(_fetch_text(url))
            if expected_date:
                rows = [r for r in rows if r[0] <= expected_date]
            if len(rows) >= 2:
                if not expected_date or rows[-1][0] == expected_date:
                    return rows, label
                if not best or rows[-1][0] > best[-1][0]:
                    best, source = rows, label
        except (OSError, ValueError, csv.Error) as exc:
            print(f"[OptionsSentiment] {label} fetch failed: {type(exc).__name__}", file=sys.stderr)
    return best, source


def evaluate_pcr_sentiment(
    series: list[tuple[str, float]],
    opt_cfg: dict[str, Any],
    source_name: str = "Cboe Equity PCR",
) -> tuple[list[SmartSignal], dict[str, Any]]:
    """Evaluate Cboe Put/Call Ratio sentiment extremes and build macro snapshot."""
    if len(series) < 2:
        return [], {}

    latest_date, latest_pcr = series[-1]
    ma5 = sum(v for _, v in series[-5:]) / min(len(series), 5)
    fear_th = float(opt_cfg.get("extreme_fear_pcr", 1.15))
    greed_th = float(opt_cfg.get("extreme_greed_pcr", 0.55))

    if latest_pcr >= fear_th:
        regime = "极端悲观/看跌拥挤（逆向留意）"
    elif latest_pcr <= greed_th:
        regime = "极端贪婪/看涨过热（注意追高）"
    else:
        regime = "情绪中性"

    snapshot = {
        "date": latest_date,
        "pcr": round(latest_pcr, 3),
        "ma5_pcr": round(ma5, 3),
        "regime": regime,
        "source": source_name,
    }

    signals: list[SmartSignal] = []
    if latest_pcr >= fear_th:
        signals.append(
            SmartSignal(
                signal_type="OPPORTUNITY",
                source="OPTIONS_SENTIMENT",
                ticker="PCR",
                company="Cboe 全市场看跌/看涨比",
                actor=f"期权情绪雷达 ({source_name})",
                actor_tier="options_sentiment",
                summary=f"全市场 Put/Call Ratio 升至 **`{latest_pcr:.2f}`**（5日均值 `{ma5:.2f}`，高于 `{fear_th}` 极端悲观线，具备逆向情绪参考）",
                event_date=latest_date,
                filing_date=latest_date,
                action_label="期权极端悲观",
                source_label="Cboe 期权情绪",
                is_watchlist=True,
                sec_url="https://www.cboe.com/us/options/market_statistics/daily/",
                score=86,
            )
        )
    elif latest_pcr <= greed_th:
        signals.append(
            SmartSignal(
                signal_type="RISK",
                source="OPTIONS_SENTIMENT",
                ticker="PCR",
                company="Cboe 全市场看跌/看涨比",
                actor=f"期权情绪雷达 ({source_name})",
                actor_tier="options_sentiment",
                summary=f"全市场 Put/Call Ratio 降至 **`{latest_pcr:.2f}`**（5日均值 `{ma5:.2f}`，低于 `{greed_th}` 过热警戒线，短线谨防回调）",
                event_date=latest_date,
                filing_date=latest_date,
                action_label="期权看涨过热",
                source_label="Cboe 期权情绪",
                is_watchlist=True,
                sec_url="https://www.cboe.com/us/options/market_statistics/daily/",
                score=85,
            )
        )

    return signals, snapshot


def collect_options_sentiment(cfg: dict[str, Any], now: datetime | None = None) -> tuple[list[SmartSignal], dict[str, Any]]:
    opt_cfg = cfg.get("options_sentiment_config", {})
    if not opt_cfg.get("enabled", True):
        return [], {}
    expected = latest_close_day("US", now or datetime.now(timezone.utc))
    series, src = fetch_cboe_pcr_series(expected)
    if not series:
        return [], {}
    signals, snap = evaluate_pcr_sentiment(series, opt_cfg, source_name=src)
    if snap and snap["date"] != expected:
        snap["coverage"] = f"Put/Call 截至 {snap['date']}，应有收盘日 {expected}，保留历史读数并暂停新提醒"
        return [], snap
    return signals, snap
