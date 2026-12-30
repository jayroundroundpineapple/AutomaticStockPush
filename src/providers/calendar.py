"""Free Earnings Calendar (Finnhub free tier) & US Macro Economic Calendar provider."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any

from src.analyzer import SmartSignal
from src.http_utils import get_ssl_context

CST = timezone(timedelta(hours=8))

FINNHUB_EARNINGS_URL = "https://finnhub.io/api/v1/calendar/earnings"
FINNHUB_ECONOMIC_URL = "https://finnhub.io/api/v1/calendar/economic"

HIGH_IMPACT_MACRO_KWS: tuple[str, ...] = (
    "FOMC",
    "FEDERAL FUNDS",
    "CPI",
    "CORE PCE",
    "NON-FARM",
    "NONFARM",
    "PAYROLLS",
    "UNEMPLOYMENT RATE",
)


def _resolve_finnhub_key(local_config_path: str | None = None) -> str:
    env_key = os.environ.get("FINNHUB_API_KEY", "").strip()
    if env_key:
        return env_key
    if local_config_path and os.path.exists(local_config_path):
        try:
            with open(local_config_path, encoding="utf-8") as f:
                data = json.load(f)
            return str(data.get("finnhub_api_key") or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _http_get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutomaticStockPush/2.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _hour_label(hour: str) -> str:
    h = str(hour or "").lower().strip()
    if h == "bmo":
        return "盘前(BMO)"
    if h == "amc":
        return "盘后(AMC)"
    if h == "dmh":
        return "盘中"
    return "待定"


def evaluate_earnings_entries(
    entries: list[dict[str, Any]],
    watched_tickers: set[str],
    core_tickers: set[str],
    today: date,
) -> tuple[list[SmartSignal], list[dict[str, Any]]]:
    """Filter Finnhub earnings calendar entries to watched tickers within 7 days."""
    signals: list[SmartSignal] = []
    upcoming: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for item in entries:
        tk = str(item.get("symbol") or "").upper().strip()
        dt_str = str(item.get("date") or "")[:10]
        if not tk or tk not in watched_tickers or not dt_str:
            continue
        if (tk, dt_str) in seen:
            continue
        try:
            ev_dt = date.fromisoformat(dt_str)
        except ValueError:
            continue
        days_left = (ev_dt - today).days
        if days_left < 0 or days_left > 7:
            continue
        seen.add((tk, dt_str))

        hour_cn = _hour_label(str(item.get("hour") or ""))
        eps_est = item.get("epsEstimate")
        eps_txt = f"预期 EPS `${float(eps_est):.2f}`" if eps_est not in (None, "") else "EPS 预期暂缺"
        t_tag = "今日财报" if days_left == 0 else (f"T-{days_left} 财报临近")
        is_core = tk in core_tickers

        upcoming.append(
            {
                "kind": "EARNINGS",
                "symbol": tk,
                "date": dt_str,
                "days_left": days_left,
                "label": f"`{tk}` 财报（{hour_cn}，{eps_txt}）",
            }
        )

        if days_left <= 3:
            score = (82 if is_core else 74) if days_left <= 1 else (70 if is_core else 64)
            signals.append(
                SmartSignal(
                    signal_type="WATCHLIST_INFO",
                    source="EARNINGS_CAL",
                    ticker=tk,
                    company=tk,
                    actor="财报日历提醒",
                    actor_tier="earnings_calendar",
                    summary=f"**{t_tag}**（`{dt_str}` {hour_cn}，{eps_txt}），注意隐含波动率与仓位控制",
                    event_date=dt_str,
                    filing_date=today.isoformat(),
                    action_label=t_tag,
                    source_label="财报日历",
                    is_watchlist=True,
                    sec_url="https://finnhub.io/docs/api/earnings-calendar",
                    score=score,
                )
            )

    upcoming.sort(key=lambda x: (x["days_left"], x["label"]))
    return signals, upcoming


def evaluate_macro_events(
    events: list[dict[str, Any]],
    today: date,
    window_days: int = 7,
) -> tuple[list[SmartSignal], list[dict[str, Any]]]:
    """Filter high-impact US macro events within window_days; emit signal when <= 1 day away."""
    signals: list[SmartSignal] = []
    upcoming: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for ev in events:
        dt_str = str(ev.get("date") or "")[:10]
        name = str(ev.get("name") or "").strip()
        if not dt_str or not name:
            continue
        key = (dt_str, name)
        if key in seen:
            continue
        try:
            ev_dt = date.fromisoformat(dt_str)
        except ValueError:
            continue
        days_left = (ev_dt - today).days
        if days_left < 0 or days_left > window_days:
            continue
        seen.add(key)

        time_cst = str(ev.get("time_cst") or "").strip()
        note = str(ev.get("note") or "").strip()
        when_str = f"`{dt_str}` {time_cst} CST".strip() if time_cst else f"`{dt_str}`"
        upcoming.append(
            {
                "kind": "MACRO",
                "date": dt_str,
                "days_left": days_left,
                "label": f"**{name}**（{when_str}{' · ' + note if note else ''}）",
            }
        )

        if days_left <= 1:
            t_tag = "今日重磅宏观" if days_left == 0 else "明日重磅宏观"
            signals.append(
                SmartSignal(
                    signal_type="WATCHLIST_INFO",
                    source="MACRO_CAL",
                    ticker="MACRO",
                    company="美国宏观经济日历",
                    actor="宏观日历雷达",
                    actor_tier="macro_calendar",
                    summary=f"**{t_tag}**：{name}（{when_str}{'，' + note if note else ''}）",
                    event_date=dt_str,
                    filing_date=today.isoformat(),
                    action_label=t_tag,
                    source_label="宏观经济日历",
                    is_watchlist=True,
                    score=82 if days_left == 0 else 76,
                )
            )

    upcoming.sort(key=lambda x: (x["days_left"], x["label"]))
    return signals, upcoming


def collect_calendar_signals(
    cfg: dict[str, Any],
    macro_events_path: str,
    local_config_path: str | None = None,
    today: date | None = None,
    coverage_notes: list[str] | None = None,
) -> tuple[list[SmartSignal], list[dict[str, Any]]]:
    """Collect upcoming earnings (Finnhub free tier) & US macro events (static fallback + Finnhub)."""
    notes = coverage_notes if coverage_notes is not None else []
    cal_cfg = cfg.get("calendar_config", {})
    if not cal_cfg.get("enabled", True):
        notes.append("财报与宏观日历已停用")
        return [], []

    ref_today = today or datetime.now(CST).date()
    window_days = int(cal_cfg.get("lookahead_days", 7))
    end_str = (ref_today + timedelta(days=window_days)).isoformat()
    start_str = ref_today.isoformat()

    wl = cfg.get("watchlist", {})
    core_tickers = {t.upper() for t in wl.get("core_tickers", [])}
    watched_tickers = core_tickers | {t.upper() for t in wl.get("qqq_proxy_components", [])}

    all_signals: list[SmartSignal] = []
    all_upcoming: list[dict[str, Any]] = []

    # 1) Static macro events fallback (always works with zero API key!)
    static_events: list[dict[str, Any]] = []
    if macro_events_path and os.path.exists(macro_events_path):
        try:
            with open(macro_events_path, encoding="utf-8") as f:
                loaded = json.load(f)["events"]
                if not isinstance(loaded, list) or any(not isinstance(x, dict) for x in loaded):
                    raise ValueError("事件格式错误")
                static_events = loaded
                last = max((str(ev.get("date") or "") for ev in static_events), default="")
                notes.append(f"随包宏观日历最后列出 {last or '无'}" + ("，已超出维护日期" if last and last < start_str else ""))
        except Exception as exc:  # noqa: BLE001
            notes.append(f"随包宏观日历读取失败（{type(exc).__name__}）")
            print(notes[-1], file=sys.stderr)
    else:
        notes.append("随包宏观日历文件缺失")

    # 2) Optional Finnhub free API for live Earnings Calendar + Economic Calendar
    finnhub_key = _resolve_finnhub_key(local_config_path)
    if finnhub_key:
        try:
            q = urllib.parse.urlencode({"from": start_str, "to": end_str, "token": finnhub_key})
            payload = _http_get_json(f"{FINNHUB_EARNINGS_URL}?{q}")
            if not isinstance(payload.get("earningsCalendar"), list):
                raise ValueError("缺财报日历")
            e_sigs, e_up = evaluate_earnings_entries(
                payload["earningsCalendar"],
                watched_tickers=watched_tickers,
                core_tickers=core_tickers,
                today=ref_today,
            )
            all_signals.extend(e_sigs)
            all_upcoming.extend(e_up)
            notes.append(f"Finnhub 财报日历 · 查询 {start_str} 至 {end_str} · 命中 {len(e_up)} 项")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"Finnhub 财报日历请求或解析失败（{type(exc).__name__}）")
            print(notes[-1], file=sys.stderr)

        try:
            q = urllib.parse.urlencode({"from": start_str, "to": end_str, "token": finnhub_key})
            eco_payload = _http_get_json(f"{FINNHUB_ECONOMIC_URL}?{q}")
            if not isinstance(eco_payload.get("economicCalendar"), list):
                raise ValueError("缺经济日历")
            for row in eco_payload["economicCalendar"]:
                country = str(row.get("country") or "").upper()
                event_name = str(row.get("event") or "").strip()
                impact = str(row.get("impact") or "").lower()
                if country != "US" or not event_name:
                    continue
                if impact != "high" and not any(k in event_name.upper() for k in HIGH_IMPACT_MACRO_KWS):
                    continue
                static_events.append(
                    {
                        "date": str(row.get("time") or "")[:10],
                        "time_cst": "",
                        "name": event_name,
                        "impact": "high",
                        "note": f"预期 {row.get('estimate')}" if row.get("estimate") not in (None, "") else "",
                    }
                )
        except Exception as exc:
            notes.append(f"Finnhub 宏观日历未完整取到（{type(exc).__name__}），另列本地已知事件")
            print(notes[-1], file=sys.stderr)
    else:
        notes.append("Finnhub 财报与实时宏观日历未配置，宏观事件仅取自本地日历")

    m_sigs, m_up = evaluate_macro_events(static_events, today=ref_today, window_days=window_days)
    all_signals.extend(m_sigs)
    all_upcoming.extend(m_up)
    all_upcoming.sort(key=lambda x: (x["days_left"], x["kind"]))
    return all_signals, all_upcoming
