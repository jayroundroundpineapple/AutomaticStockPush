"""Dual-source China top-level policy wire (Eastmoney 7x24 + Sina 7x24) and T+30min capital confirmation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.parse import urlunsplit
import urllib.request

from src.http_utils import get_ssl_context

CST = timezone(timedelta(hours=8))
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
DEFAULT_ENDPOINTS = {
    "eastmoney_724": urlunsplit((
        "https", "np-weblist.eastmoney.com", "/comm/web/getFastNewsList",
        "client=web&biz=web_724&fastColumn=102&sortEnd=&pageSize=20&req_trace=1", "",
    )),
    "sina_724": urlunsplit((
        "https", "zhibo.sina.com.cn", "/api/zhibo/feed",
        "page=1&page_size=20&zhibo_id=152&tag_id=0&dire=f&dpc=1&pagesize=20", "",
    )),
    "tencent_quote": urlunsplit(("https", "qt.gtimg.cn", "/q=", "", "")),
    "eastmoney_breadth": urlunsplit((
        "https", "push2.eastmoney.com", "/api/qt/ulist.np/get",
        "fltt=2&fields=f104,f105,f106&secids=1.000001,0.399001", "",
    )),
}
from src.v1_format import UNIFIED_DISCLAIMER

POLICY_DISCLAIMER = UNIFIED_DISCLAIMER


@dataclass
class PolicyWireItem:
    source: str
    source_id: str
    title: str
    body: str
    published_at: str
    url: str = ""


@dataclass
class PolicyAlert:
    topic_key: str
    tier: str
    title: str
    summary_points: list[str]
    directions: list[str]
    etf_codes: list[str]
    sources: list[str]
    published_at: str
    confirm_at: str
    urls: list[str] = field(default_factory=list)


def _http_get_text(url: str, timeout: int = 10, encoding: str = "utf-8") -> str:
    req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        raw = resp.read()
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _strip_html(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def fetch_eastmoney_724(url: str, timeout: int = 10) -> list[PolicyWireItem]:
    """Fetch latest 7x24 live wire from Eastmoney."""
    raw = _http_get_text(url, timeout=timeout)
    data = json.loads(raw)
    rows = data.get("data", {}).get("fastNewsList") or []
    out: list[PolicyWireItem] = []
    for row in rows:
        code = str(row.get("code") or "").strip()
        title = _strip_html(row.get("title") or "")
        body = _strip_html(row.get("summary") or title)
        show_time = str(row.get("showTime") or "").strip()
        if not title and not body:
            continue
        link = f"https://finance.eastmoney.com/a/{code}.html" if code else ""
        out.append(
            PolicyWireItem(
                source="eastmoney",
                source_id=code or hashlib.sha1(f"{title}:{show_time}".encode("utf-8")).hexdigest()[:12],
                title=title or body[:60],
                body=body or title,
                published_at=show_time,
                url=link,
            )
        )
    return out


def fetch_sina_724(url: str, timeout: int = 10) -> list[PolicyWireItem]:
    """Fetch latest 7x24 live wire from Sina Finance."""
    raw = _http_get_text(url, timeout=timeout)
    data = json.loads(raw)
    rows = data.get("result", {}).get("data", {}).get("feed", {}).get("list") or []
    out: list[PolicyWireItem] = []
    for row in rows:
        rid = str(row.get("id") or "").strip()
        rich = _strip_html(row.get("rich_text") or "")
        if not rich:
            continue
        m = re.match(r"^【([^】]+)】(.*)$", rich)
        if m:
            title = m.group(1).strip()
            body = m.group(2).strip() or title
        else:
            title = rich[:60]
            body = rich
        create_time = str(row.get("create_time") or "").strip()
        link = str(row.get("docurl") or "").strip()
        out.append(
            PolicyWireItem(
                source="sina",
                source_id=rid or hashlib.sha1(f"{title}:{create_time}".encode("utf-8")).hexdigest()[:12],
                title=title,
                body=body,
                published_at=create_time,
                url=link,
            )
        )
    return out


def compute_confirm_time(triggered_at: datetime, delay_minutes: int = 30) -> datetime:
    """Compute CST timestamp for Stage-2 capital confirmation (respecting A-share trading & midday break)."""
    cst = triggered_at.astimezone(CST)
    day = cst.date()
    t = cst.time()

    # Before morning open (09:30): confirm at 10:00 CST (30m after open)
    if t < dt_time(9, 30):
        return datetime.combine(day, dt_time(9, 30), tzinfo=CST) + timedelta(minutes=delay_minutes)

    # Morning session (09:30 - 11:30): add delay; if crosses 11:30 lunch break, carry remaining into 13:00
    if t < dt_time(11, 30):
        lunch_start = datetime.combine(day, dt_time(11, 30), tzinfo=CST)
        target = cst + timedelta(minutes=delay_minutes)
        if target <= lunch_start:
            return target
        overflow = target - lunch_start
        return datetime.combine(day, dt_time(13, 0), tzinfo=CST) + overflow

    # Midday break (11:30 - 13:00): confirm at 13:00 + delay (default 13:30 CST)
    if t < dt_time(13, 0):
        return datetime.combine(day, dt_time(13, 0), tzinfo=CST) + timedelta(minutes=delay_minutes)

    # Afternoon session (13:00 - 14:55): confirm at min(now + delay, 14:55)
    if t <= dt_time(14, 30):
        return cst + timedelta(minutes=delay_minutes)
    if t < dt_time(15, 0):
        return datetime.combine(day, dt_time(14, 58), tzinfo=CST)

    # After close (>= 15:00): next trading weekday 10:00 CST
    next_day = day + timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += timedelta(days=1)
    return datetime.combine(next_day, dt_time(9, 30), tzinfo=CST) + timedelta(minutes=delay_minutes)


def _extract_points(title: str, body: str) -> list[str]:
    text = body if len(body) >= len(title) else title
    parts = [p.strip(" ；;。•·") for p in re.split(r"[。；;\n]+", text) if p.strip(" ；;。•·")]
    if not parts:
        return [title]
    return parts[:5]


def _match_sectors(text: str, rules: dict[str, Any]) -> tuple[list[str], list[str]]:
    directions: list[str] = []
    etfs: list[str] = []
    for m in rules.get("sector_mappings", []):
        kws = m.get("keywords") or []
        if any(kw in text for kw in kws):
            d = str(m.get("direction") or "").strip()
            if d and d not in directions:
                directions.append(d)
            for code in m.get("etfs") or []:
                c = str(code).strip()
                if c and c not in etfs:
                    etfs.append(c)
    if not etfs:
        etfs = ["510300", "512000"]
    return directions[:4], etfs[:4]


def _topic_signature(day_str: str, matched_kws: list[str], authority_hits: list[str]) -> str:
    core = sorted(set(matched_kws[:4] + authority_hits[:2]))
    raw = f"{day_str}:{'|'.join(core)}"
    return "pol:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def evaluate_policy_items(
    items: list[PolicyWireItem],
    rules: dict[str, Any],
    seen_topics: set[str],
    now: datetime | None = None,
) -> list[PolicyAlert]:
    """Filter, tier, cross-validate, and deduplicate 7x24 wire items into objective PolicyAlerts."""
    ref_now = (now or datetime.now(CST)).astimezone(CST)
    day_str = ref_now.strftime("%Y-%m-%d")
    delay_min = int(rules.get("confirm_delay_minutes", 30))

    authorities = [str(x) for x in rules.get("authority_sources", [])]
    tier1_kws = [str(x) for x in rules.get("tier1_keywords", [])]
    tier2_kws = [str(x) for x in rules.get("tier2_keywords", [])]
    excludes = [str(x) for x in rules.get("exclude_keywords", [])]

    # Group candidate items by topic signature so dual-source corroboration merges cleanly
    buckets: dict[str, dict[str, Any]] = {}
    for item in items:
        full_text = f"{item.title} {item.body}"
        if any(ex in full_text for ex in excludes):
            continue
        auth_hits = [a for a in authorities if a in full_text]
        t1_hits = [k for k in tier1_kws if k in full_text]
        t2_hits = [k for k in tier2_kws if k in full_text]

        if not t1_hits and not (auth_hits and t2_hits):
            continue

        all_kws = t1_hits + t2_hits
        topic_key = _topic_signature(day_str, all_kws, auth_hits)
        if topic_key in seen_topics:
            continue

        b = buckets.setdefault(
            topic_key,
            {
                "items": [],
                "sources": set(),
                "auth_hits": set(),
                "t1_hits": set(),
                "t2_hits": set(),
            },
        )
        b["items"].append(item)
        b["sources"].add(item.source)
        b["auth_hits"].update(auth_hits)
        b["t1_hits"].update(t1_hits)
        b["t2_hits"].update(t2_hits)

    alerts: list[PolicyAlert] = []
    for topic_key, b in buckets.items():
        has_dual = len(b["sources"]) >= 2
        has_auth = len(b["auth_hits"]) >= 1
        t1_count = len(b["t1_hits"])
        t2_count = len(b["t2_hits"])

        # Tier-1 top policy: authority + >=1 Tier-1 keyword OR >=2 Tier-1 keywords (single source triggers immediately)
        if (has_auth and t1_count >= 1) or t1_count >= 2:
            tier = "tier1_top_policy"
        # Tier-2 ministry policy: requires dual-source corroboration OR authority + >=2 Tier-2 keywords
        elif has_dual or (has_auth and t2_count >= 2):
            tier = "tier2_ministry"
        else:
            continue

        # Pick longest/richest item as primary display text
        primary: PolicyWireItem = max(b["items"], key=lambda x: len(x.body))
        combined_text = " ".join(f"{it.title} {it.body}" for it in b["items"])
        directions, etf_codes = _match_sectors(combined_text, rules)
        confirm_dt = compute_confirm_time(ref_now, delay_minutes=delay_min)

        alerts.append(
            PolicyAlert(
                topic_key=topic_key,
                tier=tier,
                title=primary.title,
                summary_points=_extract_points(primary.title, primary.body),
                directions=directions,
                etf_codes=etf_codes,
                sources=sorted(b["sources"]),
                published_at=primary.published_at or ref_now.strftime("%Y-%m-%d %H:%M"),
                confirm_at=confirm_dt.isoformat(),
                urls=[it.url for it in b["items"] if it.url][:2],
            )
        )
    return alerts


def render_policy_flash_card(alert: PolicyAlert, now: datetime | None = None) -> tuple[str, str]:
    """Render Stage-1 policy flash alert (title, markdown)."""
    ref = (now or datetime.now(CST)).astimezone(CST)
    confirm_hhmm = alert.confirm_at[11:16] if len(alert.confirm_at) >= 16 else "13:30"
    tier_tag = "顶层政策" if alert.tier == "tier1_top_policy" else "部委政策"
    src_map = {"eastmoney": "东方财富7×24", "sina": "新浪财经7×24"}
    src_str = " + ".join(src_map.get(s, s) for s in alert.sources)

    title = f"⚡ 政策速报｜{alert.title[:28]}"
    lines = [
        f"# ⚡ 政策速报 · {ref.strftime('%H:%M')}（{tier_tag}）",
        "",
        f"**{alert.title}**",
        "",
    ]
    for pt in alert.summary_points[:5]:
        lines.append(f"- {pt}")
    lines.append("")
    if alert.directions:
        lines.append(f"- 🧭 **政策提及方向**：{' · '.join(alert.directions)}")
    lines.append(f"- 📡 **快讯来源**：{src_str}（{alert.published_at}）")
    if alert.urls:
        links = " / ".join(f"[查看快讯]({u})" for u in alert.urls)
        lines.append(f"- 🔗 **原文链接**：{links}")
    lines.append(f"- ⏱️ **第二段资金确认**：预计将于 **{confirm_hhmm} CST** 推送对应 ETF 涨跌幅与量能变化")
    lines.append("")
    lines.append(POLICY_DISCLAIMER)
    return title, "\n".join(lines)


def _elapsed_trading_fraction(now: datetime) -> float:
    """Fraction of the 240-minute A-share trading day elapsed by `now` (clamped to [0.08, 1.0])."""
    cst = now.astimezone(CST)
    t = cst.time()
    mins = t.hour * 60 + t.minute
    if mins <= 9 * 60 + 30:
        elapsed = 20
    elif mins <= 11 * 60 + 30:
        elapsed = mins - (9 * 60 + 30)
    elif mins < 13 * 60:
        elapsed = 120
    elif mins <= 15 * 60:
        elapsed = 120 + (mins - 13 * 60)
    else:
        elapsed = 240
    return max(0.08, min(1.0, elapsed / 240.0))


def _tencent_prefix(code: str) -> str:
    c = str(code).strip()
    if c.startswith(("5", "6", "9")):
        return f"sh{c}"
    return f"sz{c}"


def fetch_etf_capital_snapshot(
    etf_codes: list[str],
    rules: dict[str, Any],
    now: datetime | None = None,
    fetcher: Callable[[str], str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch live ETF quotes via Tencent qt.gtimg.cn and compute elapsed-time turnover pace."""
    if not etf_codes:
        return []
    ref_now = (now or datetime.now(CST)).astimezone(CST)
    base_url = rules.get("endpoints", {}).get("tencent_quote") or DEFAULT_ENDPOINTS["tencent_quote"]
    names = rules.get("etf_names", {})
    query = ",".join(_tencent_prefix(c) for c in etf_codes)
    get_text = fetcher or (lambda u: _http_get_text(u, timeout=10, encoding="gbk"))
    raw = get_text(f"{base_url}{query}")

    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if '="' not in line:
            continue
        body = line.split('="', 1)[1].rsplit('"', 1)[0]
        parts = body.split("~")
        if len(parts) < 38:
            continue
        code = parts[2].strip()
        name = names.get(code) or parts[1].strip()
        try:
            price = float(parts[3] or 0)
            prev_close = float(parts[4] or 0)
            chg_pct = float(parts[32]) if parts[32] else ((price - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0)
            amount_wan = float(parts[37] or 0)  # Tencent field 37 is turnover in 万元
            vol_ratio = float(parts[49]) if len(parts) > 49 and parts[49] else 0.0  # Tencent field 49 is 量比
        except ValueError:
            continue
        out.append(
            {
                "code": code,
                "name": name,
                "price": round(price, 3),
                "change_pct": round(chg_pct, 2),
                "amount_yi": round(amount_wan / 10000.0, 2),
                "vol_ratio": round(vol_ratio, 2),
                "elapsed_frac": round(_elapsed_trading_fraction(ref_now), 2),
            }
        )
    return out


def fetch_market_breadth(
    rules: dict[str, Any],
    fetcher: Callable[[str], str] | None = None,
) -> dict[str, int] | None:
    """Fetch A-share advancing/declining stock counts from Eastmoney index overview."""
    url = rules.get("endpoints", {}).get("eastmoney_breadth") or DEFAULT_ENDPOINTS["eastmoney_breadth"]
    if not url:
        return None
    try:
        raw = (fetcher or _http_get_text)(url)
        data = json.loads(raw)
        diffs = data.get("data", {}).get("diff") or []
        up = sum(int(d.get("f104") or 0) for d in diffs)
        down = sum(int(d.get("f105") or 0) for d in diffs)
        flat = sum(int(d.get("f106") or 0) for d in diffs)
        if up + down <= 0:
            return None
        return {"up": up, "down": down, "flat": flat}
    except Exception:  # noqa: BLE001
        return None


def render_capital_confirmation_card(
    pending: dict[str, Any],
    etf_rows: list[dict[str, Any]],
    breadth: dict[str, int] | None = None,
    now: datetime | None = None,
) -> tuple[str, str]:
    """Render Stage-2 objective capital confirmation Markdown card."""
    ref = (now or datetime.now(CST)).astimezone(CST)
    policy_title = str(pending.get("title") or "顶层政策")
    title = f"📈 政策后资金确认｜{policy_title[:24]}"

    lines = [
        f"# 📈 政策后资金确认 · {ref.strftime('%H:%M')}",
        "",
        f"关联政策：**{policy_title}**",
        "",
    ]
    strong_hits = 0
    for row in etf_rows:
        chg = float(row.get("change_pct") or 0.0)
        vr = float(row.get("vol_ratio") or 0.0)
        amt = float(row.get("amount_yi") or 0.0)
        vr_str = f"量比 **{vr:.1f}×**" if vr > 0 else f"成交额 **{amt:.1f} 亿元**"
        if chg >= 1.0 and (vr >= 1.8 or amt >= 10.0):
            strong_hits += 1
        lines.append(
            f"- **{row['name']}（`{row['code']}`）**：`{chg:+.2f}%` · {vr_str}（成交额 {amt:.1f} 亿元）"
        )

    if breadth:
        lines.append(f"- 📊 **两市涨跌家数**：涨 **`{breadth['up']}`** 家 : 跌 **`{breadth['down']}`** 家")

    if strong_hits >= 1 and (not breadth or breadth["up"] >= breadth["down"]):
        verdict = "资金在观察窗口内出现明显放量响应，相关方向获资金确认"
    elif etf_rows and any(float(r.get("change_pct") or 0.0) > 0 for r in etf_rows):
        verdict = "相关方向小幅偏强，但放量幅度相对温和，持续性仍待观察"
    else:
        verdict = "相关 ETF 暂未出现明显放量上攻，资金对政策响应偏谨慎"

    lines.append(f"- 🔎 **客观观察**：{verdict}（量比基于实时成交与近5日同期均量对比）")
    lines.append("")
    lines.append(POLICY_DISCLAIMER)
    return title, "\n".join(lines)


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"seen_topics": [], "pending": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("seen_topics", [])
            data.setdefault("pending", [])
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"seen_topics": [], "pending": []}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["seen_topics"] = list(dict.fromkeys(state.get("seen_topics", [])))[-500:]
    state["pending"] = list(state.get("pending", []))[-50:]
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def run_policy_cycle(
    rules_path: Path,
    state_path: Path,
    now: datetime | None = None,
    wire_items: list[PolicyWireItem] | None = None,
    etf_fetcher: Callable[[str], str] | None = None,
    breadth_fetcher: Callable[[str], str] | None = None,
    save_state: bool = True,
) -> list[dict[str, Any]]:
    """Run one complete policy-wire + Stage-2 confirmation check.

    Returns list of push-ready dicts:
        {"stage": "flash"|"confirm", "event_key": str, "title": str, "markdown": str}
    """
    ref_now = (now or datetime.now(CST)).astimezone(CST)
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    state = _load_state(state_path)
    seen_set = set(state.get("seen_topics", []))
    events_out: list[dict[str, Any]] = []

    # 1) Fetch & evaluate fresh 7x24 wire items
    if wire_items is None:
        wire_items = []
        ep = rules.get("endpoints", {})
        for fn, key in ((fetch_eastmoney_724, "eastmoney_724"), (fetch_sina_724, "sina_724")):
            url = str(ep.get(key) or DEFAULT_ENDPOINTS.get(key) or "").strip()
            if not url:
                continue
            try:
                wire_items.extend(fn(url))
            except Exception as exc:  # noqa: BLE001
                print(f"[PolicyWire] {key} fetch failed: {type(exc).__name__}: {exc}", file=sys.stderr)

    alerts = evaluate_policy_items(wire_items, rules, seen_set, now=ref_now)
    for alert in alerts:
        seen_set.add(alert.topic_key)
        state["seen_topics"].append(alert.topic_key)
        title, md = render_policy_flash_card(alert, now=ref_now)
        events_out.append(
            {
                "stage": "flash",
                "event_key": f"{alert.topic_key}:flash",
                "title": title,
                "markdown": md,
            }
        )
        state["pending"].append(
            {
                "topic_key": alert.topic_key,
                "title": alert.title,
                "etf_codes": alert.etf_codes,
                "confirm_at": alert.confirm_at,
                "done": False,
            }
        )

    # 2) Check pending Stage-2 capital confirmations whose confirm_at <= now
    remaining_pending: list[dict[str, Any]] = []
    for p in state.get("pending", []):
        if p.get("done"):
            continue
        try:
            due_dt = datetime.fromisoformat(str(p.get("confirm_at") or ""))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=CST)
        except ValueError:
            continue
        if ref_now < due_dt:
            remaining_pending.append(p)
            continue
        # Drop stale confirmations older than 24h
        if ref_now - due_dt > timedelta(hours=24):
            continue
        etf_rows = fetch_etf_capital_snapshot(list(p.get("etf_codes") or []), rules, now=ref_now, fetcher=etf_fetcher)
        breadth = fetch_market_breadth(rules, fetcher=breadth_fetcher)
        if not etf_rows and breadth is None:
            # Retry on next cycle if market data temporarily failed
            remaining_pending.append(p)
            continue
        c_title, c_md = render_capital_confirmation_card(p, etf_rows, breadth=breadth, now=ref_now)
        events_out.append(
            {
                "stage": "confirm",
                "event_key": f"{p['topic_key']}:confirm",
                "title": c_title,
                "markdown": c_md,
            }
        )

    state["pending"] = remaining_pending
    if save_state:
        _save_state(state_path, state)
    return events_out
