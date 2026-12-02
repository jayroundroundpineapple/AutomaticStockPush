"""Real-time SEC Form 8-K provider via SEC Atom Feed (low-latency) and CIK submissions."""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

from src.analyzer import SmartSignal
from src.sec_client import SecClient

ATOM_8K_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&type=8-K&company=&dateb=&owner=include&start=0&count={count}&output=atom"
)

ITEM_DESCRIPTIONS: dict[str, tuple[str, str, int, int]] = {
    # item_code: (cn_label, signal_type, core_score, normal_score)
    "4.02": ("财报不可依赖/重述风险", "RISK", 96, 92),
    "1.03": ("破产或托管程序", "RISK", 96, 92),
    "1.02": ("重大协议终止", "RISK", 88, 80),
    "5.02": ("核心高管/董事变动", "RISK", 86, 75),
    "2.01": ("重大资产并购或剥离", "OPPORTUNITY", 86, 78),
    "1.01": ("签署重大正式协议", "OPPORTUNITY", 84, 74),
    "2.02": ("业绩与财务状况披露", "WATCHLIST_INFO", 80, 68),
}

_ADSH_RE = re.compile(r"\b(\d{10}-\d{2}-\d{6})\b")
_CIK_RE = re.compile(r"\((\d{6,10})\)")
_ITEM_RE = re.compile(r"\b([1-9]\.\d{2})\b")
_ARCHIVE_CIK_RE = re.compile(r"/Archives/edgar/data/(\d+)/")


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parse_8k_atom_feed(atom_xml: str) -> list[dict[str, Any]]:
    """Parse SEC real-time Atom feed for 8-K filings into normalized dicts."""
    entries: list[dict[str, Any]] = []
    if not atom_xml or not atom_xml.strip():
        return entries
    root = ET.fromstring(atom_xml)
    for elem in root.iter():
        if _local(elem.tag) != "entry":
            continue
        title = ""
        link = ""
        summary = ""
        updated = ""
        for ch in elem:
            lname = _local(ch.tag)
            if lname == "title":
                title = (ch.text or "").strip()
            elif lname == "link":
                href = ch.attrib.get("href", "").strip()
                if href:
                    link = href
            elif lname == "summary":
                summary = (ch.text or "").strip()
            elif lname == "updated":
                updated = (ch.text or "").strip()

        if not title.upper().startswith("8-K"):
            continue

        adsh_m = _ADSH_RE.search(summary) or _ADSH_RE.search(link)
        adsh = adsh_m.group(1) if adsh_m else ""

        cik = ""
        cik_m = _CIK_RE.search(title)
        if cik_m:
            cik = cik_m.group(1).zfill(10)
        else:
            arch_m = _ARCHIVE_CIK_RE.search(link)
            if arch_m:
                cik = arch_m.group(1).zfill(10)

        # Extract company name between "8-K - " and " ("
        company = title
        if " - " in title:
            company = title.split(" - ", 1)[1]
        if "(" in company:
            company = company.split("(", 1)[0].strip()

        items = sorted(set(_ITEM_RE.findall(summary)))
        filing_date = updated[:10] if len(updated) >= 10 else ""
        entries.append(
            {
                "adsh": adsh,
                "cik": cik,
                "company": company,
                "items": items,
                "filing_date": filing_date,
                "updated": updated,
                "sec_url": link,
            }
        )
    return entries


def _build_8k_signal(
    ticker: str,
    company: str,
    items: list[str],
    filing_date: str,
    sec_url: str,
    is_core: bool,
    is_watched: bool,
    high_signal_items: set[str],
) -> SmartSignal | None:
    matched = [it for it in items if it in high_signal_items and it in ITEM_DESCRIPTIONS]
    if not matched:
        return None

    # Pick highest-priority item for classification & scoring
    best_item = max(
        matched,
        key=lambda code: ITEM_DESCRIPTIONS[code][2] if is_core else ITEM_DESCRIPTIONS[code][3],
    )
    cn_label, sig_type, core_score, normal_score = ITEM_DESCRIPTIONS[best_item]
    score = core_score if is_core else (normal_score + 4 if is_watched else normal_score)
    item_labels = " / ".join(f"Item {c}（{ITEM_DESCRIPTIONS[c][0]}）" for c in matched[:3])

    return SmartSignal(
        signal_type=sig_type,
        source="FORM8K",
        ticker=ticker,
        company=company,
        actor=f"公司公告 ({ticker})",
        actor_tier="issuer_8k",
        summary=f"发布 **SEC Form 8-K** 重大事项：{item_labels}",
        event_date=filing_date,
        filing_date=filing_date,
        action_label=cn_label,
        source_label="SEC Form 8-K 重大事项",
        is_watchlist=is_watched,
        sec_url=sec_url,
        score=score,
    )


def collect_8k_signals(
    client: SecClient,
    cfg: dict[str, Any],
    seen_accessions: set[str],
    days_back: int = 2,
    mode: str = "daily",
    coverage_notes: list[str] | None = None,
) -> tuple[list[SmartSignal], set[str]]:
    """Collect high-signal SEC Form 8-K events from Atom Feed (real-time) and watched CIK submissions."""
    notes = coverage_notes if coverage_notes is not None else []
    f8k_cfg = cfg.get("form8k_config", {})
    if not f8k_cfg.get("enabled", True):
        notes.append("SEC 8-K 来源已停用")
        return [], set()

    high_items = {str(x).strip() for x in f8k_cfg.get("high_signal_items", ITEM_DESCRIPTIONS.keys())}
    wl_cfg = cfg.get("watchlist", {})
    core_tickers = {t.upper() for t in wl_cfg.get("core_tickers", [])}
    qqq_proxies = {t.upper() for t in wl_cfg.get("qqq_proxy_components", [])}
    sector_tickers = {
        t.upper()
        for grp in wl_cfg.get("sector_watch", {}).values()
        for t in grp
    }
    watched_all = core_tickers | qqq_proxies | sector_tickers
    watched_classes: dict[str, list[str]] = {}
    try:
        client.load_company_tickers()
        for ticker in sorted(watched_all, key=lambda t: (t not in core_tickers, t)):
            cik = client.cik_for_ticker(ticker)
            if cik:
                watched_classes.setdefault(cik, []).append(ticker)
            else:
                notes.append(f"SEC 8-K · {ticker} 缺发行人映射，定向采集不可用")
    except Exception as exc:
        notes.append(f"SEC 8-K 证券目录未取到（{type(exc).__name__}）")
        return [], set()

    signals: list[SmartSignal] = []
    newly_seen: set[str] = set()

    # 1) Real-time SEC Atom Feed (low-latency, zero index lag)
    if f8k_cfg.get("use_atom_feed", True):
        count = int(f8k_cfg.get("atom_count", 40))
        try:
            atom_xml = client.get_text(ATOM_8K_URL.format(count=count))
            entries = parse_8k_atom_feed(atom_xml)
            latest = max((e["filing_date"] for e in entries), default="")
            status = "达到单页上限，可能有更早记录" if len(entries) >= count else "本次返回记录已扫描"
            notes.append(f"SEC 8-K Atom · {len(entries)} 条 · 最近更新日期 {latest or '无记录'} · {status}")
            for entry in entries:
                adsh = entry["adsh"]
                if not adsh or adsh in seen_accessions or adsh in newly_seen:
                    continue
                cik = entry["cik"]
                classes = watched_classes.get(cik, [])
                tk = classes[0] if classes else (client.ticker_for_cik(cik) if cik else None)
                if not tk:
                    continue
                is_core = tk in core_tickers
                is_watched = tk in watched_all
                # Market-wide Atom: keep watched tickers + critical risk items (4.02 / 1.03) on any listed ticker
                critical_only = any(it in ("4.02", "1.03") for it in entry["items"])
                if not is_watched and not critical_only:
                    continue
                sig = _build_8k_signal(
                    ticker=tk,
                    company=entry["company"],
                    items=entry["items"],
                    filing_date=entry["filing_date"],
                    sec_url=entry["sec_url"],
                    is_core=is_core,
                    is_watched=is_watched,
                    high_signal_items=high_items,
                )
                if sig:
                    sig.source_id = adsh
                    sig.filing_at = entry["updated"]
                    sig.filing_time_kind = "feed_update"
                    if len(classes) > 1:
                        sig.summary += f" ｜ 关联自选股类 {' / '.join(classes)}"
                    signals.append(sig)
                    newly_seen.add(adsh)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"SEC 8-K Atom 请求或解析失败（{type(exc).__name__}）")
            print(notes[-1], file=sys.stderr)

    # 2) Targeted submissions scan for core + QQQ proxy CIKs (guarantees zero misses in daily mode)
    if mode == "daily":
        cutoff_date = (datetime.now(timezone.utc).date() - timedelta(days=max(1, days_back))).isoformat()
        for cik, classes in watched_classes.items():
            tk = classes[0]
            try:
                sub = client.get_submissions(cik)
                company = str(sub.get("name") or tk)
                recent = sub.get("filings", {}).get("recent", {})
                forms = recent.get("form", [])
                dates = recent.get("filingDate", [])
                adshs = recent.get("accessionNumber", [])
                items_col = recent.get("items", [])

                for idx, (fm, fdate, adsh) in enumerate(zip(forms, dates, adshs)):
                    if str(fdate) < cutoff_date:
                        break
                    if str(fm).upper() not in ("8-K", "8-K/A"):
                        continue
                    adsh_s = str(adsh)
                    if adsh_s in seen_accessions or adsh_s in newly_seen:
                        continue
                    raw_items = items_col[idx] if idx < len(items_col) else []
                    item_list = [str(x).strip() for x in raw_items] if isinstance(raw_items, list) else re.findall(r"\d+\.\d+", str(raw_items))
                    url = client.build_human_index_url(cik, adsh_s)
                    sig = _build_8k_signal(
                        ticker=tk,
                        company=company,
                        items=item_list,
                        filing_date=str(fdate),
                        sec_url=url,
                        is_core=(tk in core_tickers),
                        is_watched=True,
                        high_signal_items=high_items,
                    )
                    if sig:
                        sig.source_id = adsh_s
                        accepted = recent.get("acceptanceDateTime") or []
                        sig.filing_at = str(accepted[idx] or "") if idx < len(accepted) else ""
                        if len(classes) > 1:
                            sig.summary += f" ｜ 关联自选股类 {' / '.join(classes)}"
                        signals.append(sig)
                        newly_seen.add(adsh_s)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"SEC 8-K 自选 {tk} 请求或解析失败（{type(exc).__name__}）")
                print(notes[-1], file=sys.stderr)

    return signals, newly_seen
