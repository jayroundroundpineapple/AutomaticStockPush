"""Dual-source China top-level policy wire (Eastmoney 7x24 + Sina 7x24) and T+30min capital confirmation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.parse import urlunsplit
import urllib.request

from src.http_utils import get_ssl_context
from src.market_sessions import session_intervals, trading_minutes_after
from src.delivery import atomic_write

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
    rows = (data.get("data") or {}).get("fastNewsList")
    if not isinstance(rows, list):
        raise ValueError("eastmoney response missing list")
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
    rows = (((data.get("result") or {}).get("data") or {}).get("feed") or {}).get("list")
    if not isinstance(rows, list):
        raise ValueError("sina response missing list")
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


def compute_confirm_time(triggered_at: datetime, delay_minutes: int = 30) -> datetime | None:
    return trading_minutes_after("CN", triggered_at, delay_minutes)


def _source_time(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
        return (dt if dt.tzinfo else dt.replace(tzinfo=CST)).astimezone(CST)
    except (TypeError, ValueError):
        return None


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
        published = _source_time(item.published_at)
        if published is None or published > ref_now:
            continue
        topic_key = _topic_signature(published.date().isoformat(), all_kws, auth_hits)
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
        confirm_dt = compute_confirm_time(_source_time(primary.published_at), delay_minutes=delay_min)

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
                confirm_at=confirm_dt.isoformat() if confirm_dt else "",
                urls=[it.url for it in b["items"] if it.url][:2],
            )
        )
    return alerts


def render_policy_flash_card(alert: PolicyAlert, now: datetime | None = None) -> tuple[str, str]:
    """Render Stage-1 policy flash alert (title, markdown)."""
    ref = (now or datetime.now(CST)).astimezone(CST)
    confirm_hhmm = alert.confirm_at[:16].replace("T", " ") if alert.confirm_at else ""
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
    lines.append(f"- ⏱️ **第二段市场观察**：预计于 **{confirm_hhmm} CST** 复核对应 ETF 区间变化" if confirm_hhmm else "- 交易日历待核验，观察窗暂未排定。")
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
        try:
            stamp = datetime.strptime(parts[30], "%Y%m%d%H%M%S").replace(tzinfo=CST)
        except ValueError:
            stamp = None
        if code not in etf_codes or not all(math.isfinite(v) for v in (price, amount_wan, chg_pct, vol_ratio)) or price <= 0:
            continue
        out.append(
            {
                "quote_at": stamp.isoformat() if stamp else "",
                "code": code,
                "name": name,
                "price": round(price, 3),
                "change_pct": round(chg_pct, 2),
                "amount_yi": amount_wan / 10000.0,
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
    title = f"📈 政策后市场观察｜{policy_title[:24]}"

    lines = [
        f"# 📈 政策后市场观察 · {ref.strftime('%H:%M')}",
        "",
        f"关联政策：**{policy_title}**",
        "",
    ]
    starts = {r["code"]: r for r in pending.get("baseline", [])}
    expected = set(pending.get("etf_codes") or [])
    start = _source_time(pending.get("start_at"))
    due = _source_time(pending.get("confirm_at"))
    covered = set()
    for row in etf_rows:
        code = row["code"]
        first = starts.get(code) or {}
        t0, t1 = _source_time(first.get("quote_at")), _source_time(row.get("quote_at"))
        valid_ticks = all(t and any(a <= t <= b for a, b in session_intervals("CN", t.astimezone(CST).date())) for t in (t0, t1))
        if not (valid_ticks and start and due and t0 and t1 and start <= t0 < t1 <= ref and due <= t1 <= due + timedelta(minutes=5)
                and t0 <= start + timedelta(minutes=5) and first.get("price") and row.get("price")):
            lines.append(f"- {row['name']}（{code}）：观察窗行情待核验。")
            continue
        change = (row["price"] / first["price"] - 1) * 100
        covered.add(code)
        turnover = "跨日累计成交额不可比较"
        if t0.date() == t1.date() and row["amount_yi"] >= first["amount_yi"]:
            turnover = f"区间成交额 {row['amount_yi'] - first['amount_yi']:.2f} 亿元"
        lines.append(f"- {row['name']}（{code}）：{t0:%m-%d %H:%M} 至 {t1:%m-%d %H:%M} "
                     f"区间价格 {change:+.2f}%，{turnover}。")
    if breadth:
        lines.append(f"- 最近采集的两市涨跌家数：涨 {breadth['up']} 家，跌 {breadth['down']} 家（来源未提供时点）。")
    missing = expected - covered
    lines.append("观察窗样本不足，待核验：" + "、".join(sorted(missing)) if missing or not covered
                 else "以上为同期行情变化，未验证政策与价格之间的因果关系。")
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
    state["pending"] = list(state.get("pending", []))
    atomic_write(path, json.dumps(state, ensure_ascii=False, indent=2))


def run_policy_cycle(
    rules_path: Path,
    state_path: Path,
    now: datetime | None = None,
    wire_items: list[PolicyWireItem] | None = None,
    etf_fetcher: Callable[[str], str] | None = None,
    breadth_fetcher: Callable[[str], str] | None = None,
    save_state: bool = True,
    coverage: dict[str, Any] | None = None,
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
    provided = wire_items
    wire_items = []
    for fn, key, source in ((fetch_eastmoney_724, "eastmoney_724", "eastmoney"), (fetch_sina_724, "sina_724", "sina")):
        receipt = {"status": "partial", "as_of": None, "oldest_at": None, "checked_at": ref_now.isoformat(), "items": 0}
        try:
            url = (rules.get("endpoints") or {}).get(key) or DEFAULT_ENDPOINTS[key]
            rows = fn(url) if provided is None else [r for r in provided if r.source == source]
            wire_items.extend(rows)
            stamps = sorted(dt for r in rows if (dt := _source_time(r.published_at)) and dt <= ref_now)
            receipt.update(items=len(rows))
            if stamps:
                receipt.update(status="ok" if len(stamps) == len(rows) else "partial",
                               as_of=stamps[-1].isoformat(), oldest_at=stamps[0].isoformat())
        except (OSError, KeyError, TypeError, ValueError) as exc:
            receipt["status"] = "failed"
            print(f"[PolicyWire] {key} fetch failed: {type(exc).__name__}", file=sys.stderr)
        if coverage is not None:
            coverage[key] = receipt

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
                "published_at": alert.published_at,
                "confirm_at": alert.confirm_at,
                "start_at": (start.isoformat() if (start := trading_minutes_after("CN", _source_time(alert.published_at), 0)) else ""),
                "done": False,
            }
        )

    # 2) Check pending Stage-2 capital confirmations whose confirm_at <= now
    remaining_pending: list[dict[str, Any]] = []
    for p in state.get("pending", []):
        if p.get("done"):
            continue
        due_dt = _source_time(p.get("confirm_at"))
        start = _source_time(p.get("start_at"))
        if due_dt is None:
            published = _source_time(p.get("published_at"))
            due_dt = compute_confirm_time(published, int(rules.get("confirm_delay_minutes", 30))) if published else None
            if not due_dt:
                remaining_pending.append(p)
                continue
            p["confirm_at"] = due_dt.isoformat()
            start = trading_minutes_after("CN", published, 0)
            p["start_at"] = start.isoformat() if start else ""
        if start and start <= ref_now <= start + timedelta(minutes=5) and not p.get("baseline"):
            try:
                rows = fetch_etf_capital_snapshot(p["etf_codes"], rules, now=ref_now, fetcher=etf_fetcher)
                p["baseline"] = [r for r in rows if (ts := _source_time(r["quote_at"])) and start <= ts <= ref_now]
            except (OSError, ValueError):
                pass
        if ref_now < due_dt:
            remaining_pending.append(p)
            continue
        # Late cycles cannot reconstruct observations. Record the gap instead of silently
        # consuming the pending event or using an unrelated day's snapshot as confirmation.
        etf_rows = []
        breadth = None
        inside_window = ref_now <= due_dt + timedelta(minutes=5)
        if inside_window:
            try:
                etf_rows = fetch_etf_capital_snapshot(list(p.get("etf_codes") or []), rules, now=ref_now, fetcher=etf_fetcher)
            except (OSError, ValueError):
                pass
            breadth = fetch_market_breadth(rules, fetcher=breadth_fetcher)
            if not etf_rows and breadth is None and ref_now < due_dt + timedelta(minutes=5):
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
