"""4-layer noise filtering, signal scoring, and cross-market consensus detector."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from src.etf_tracker import EtfHoldingDelta, detect_ark_rebalance, rebalance_note, rebalance_role
from src.event_time import disclosure_time, market_day
from src.parsers import (
    Form144Filing,
    Form4Transaction,
    Schedule13Filing,
    parse_form144_xml,
    parse_form4_xml,
    parse_schedule_13_xml,
)
from src.sec_client import SecClient


@dataclass
class SmartSignal:
    signal_type: str  # OPPORTUNITY, RISK, WATCHLIST_INFO, CONSENSUS
    source: str       # FORM4, SC13D, SC13G, FORM13F, ETF_DIFF, CLUSTER_BUY
    ticker: str
    company: str
    actor: str
    actor_tier: str
    summary: str
    event_date: str = ""
    filing_date: str = ""
    action_label: str = ""
    source_label: str = ""
    value_usd: float = 0.0
    delta_pct: float = 0.0
    is_watchlist: bool = False
    sec_url: str = ""
    score: int = 0
    period_start: str = ""
    filing_at: str = ""
    filing_time_kind: str = "acceptance"
    source_id: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class AnalysisBundle:
    generated_at: str
    lookback_window: str = ""
    watchlist_signals: list[SmartSignal] = field(default_factory=list)
    non_watchlist_consensus: list[SmartSignal] = field(default_factory=list)
    opportunity_signals: list[SmartSignal] = field(default_factory=list)
    risk_signals: list[SmartSignal] = field(default_factory=list)
    etf_deltas: list[EtfHoldingDelta] = field(default_factory=list)
    ark_trades: list[dict[str, Any]] = field(default_factory=list)
    etf_rebalance: dict[str, Any] = field(default_factory=dict)
    elite_13f_alerts: list[SmartSignal] = field(default_factory=list)
    spotlight_profiles: list[dict[str, Any]] = field(default_factory=list)
    vix_snapshot: dict[str, Any] = field(default_factory=dict)
    options_sentiment: dict[str, Any] = field(default_factory=dict)
    upcoming_events: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)
    coverage_notes: list[str] = field(default_factory=list)


def _all_rebalance_component(rebalance: dict[str, Any], deltas: list[EtfHoldingDelta]) -> bool:
    if not rebalance or not deltas:
        return False
    for d in deltas:
        role = rebalance_role(rebalance, d.etf, d.ticker)
        if not role or role.get("role") != "component":
            return False
    return True


def merge_provider_signals(bundle: AnalysisBundle, signals: list[SmartSignal]) -> None:
    """Merge pluggable provider SmartSignals into AnalysisBundle and refresh sorting/stats."""
    if not signals:
        return
    for sig in signals:
        if sig.is_watchlist:
            bundle.watchlist_signals.append(sig)
        if sig.signal_type == "RISK":
            bundle.risk_signals.append(sig)
        elif sig.signal_type == "OPPORTUNITY":
            bundle.opportunity_signals.append(sig)
        elif sig.signal_type == "CONSENSUS":
            bundle.opportunity_signals.append(sig)
            if not sig.is_watchlist:
                bundle.non_watchlist_consensus.append(sig)

    for lst in (
        bundle.watchlist_signals,
        bundle.non_watchlist_consensus,
        bundle.opportunity_signals,
        bundle.risk_signals,
    ):
        lst.sort(key=lambda s: (s.score, s.value_usd), reverse=True)

    bundle.stats["form8k_signals"] = bundle.stats.get("form8k_signals", 0) + sum(
        1 for s in signals if s.source == "FORM8K"
    )
    bundle.stats["vix_signals"] = bundle.stats.get("vix_signals", 0) + sum(
        1 for s in signals if s.source == "MACRO_VIX"
    )
    bundle.stats["calendar_signals"] = bundle.stats.get("calendar_signals", 0) + sum(
        1 for s in signals if s.source in ("EARNINGS_CAL", "MACRO_CAL")
    )
    bundle.stats["options_signals"] = bundle.stats.get("options_signals", 0) + sum(
        1 for s in signals if s.source == "OPTIONS_SENTIMENT"
    )
    bundle.stats["watchlist_hits"] = len(bundle.watchlist_signals)
    bundle.stats["non_watchlist_consensus"] = len(bundle.non_watchlist_consensus)
    bundle.stats["opportunities"] = len(bundle.opportunity_signals)
    bundle.stats["risks"] = len(bundle.risk_signals)


SPECIALIST_FUND_KEYWORDS: tuple[str, ...] = (
    "ORBIMED",
    "RA CAPITAL",
    "BAKER BROS",
    "PERCEPTIVE",
    "CORMORANT",
    "DEERFIELD",
    "BVF PARTNERS",
    "TANG CAPITAL",
    "FARALLON",
    "COATUE",
    "ALTIMETER",
    "TIGER GLOBAL",
)


def _is_passive_giant(names: list[str], passive_keywords: list[str]) -> bool:
    joined = " ".join(names).upper()
    return any(kw.upper() in joined for kw in passive_keywords)


def _is_specialist_fund(names: list[str]) -> bool:
    joined = " ".join(names).upper()
    return any(kw in joined for kw in SPECIALIST_FUND_KEYWORDS)


def _is_merger_or_structural_13d(purpose_text: str) -> bool:
    """Detect non-activist 13D filings resulting from M&A/SPAC share-exchange mergers."""
    if not purpose_text:
        return False
    low = purpose_text.lower()
    passive_markers = (
        "in the merger",
        "pursuant to the merger",
        "merger agreement",
        "business combination",
        "consideration in the merger",
        "reorganization",
        "lock-up agreement",
    )
    activist_markers = (
        "repurchase",
        "buyback",
        "undervalued",
        "strategic alternatives",
        "voting power",
        "board of directors",
        "replace",
        "open market",
        "change or influence control",
    )
    return any(m in low for m in passive_markers) and not any(a in low for a in activist_markers)


def _extract_adsh_and_file(hit: dict[str, Any]) -> tuple[str, str, list[str], str, str]:
    src = hit.get("_source", {})
    raw_id = str(hit.get("_id") or "")
    adsh = str(src.get("adsh") or raw_id.split(":")[0])
    filename = raw_id.split(":", 1)[1] if ":" in raw_id else ""
    ciks = [str(c).zfill(10) for c in src.get("ciks", [])]
    form = str(src.get("form") or "")
    file_date = str(src.get("file_date") or "")
    return adsh, filename, ciks, form, file_date


def _fetch_xml_for_hit(client: SecClient, ciks: list[str], adsh: str, filename: str) -> tuple[str, str]:
    """Resolve and fetch raw XML text for an EFTS hit; returns (xml_text, human_index_url)."""
    candidates: list[str] = []
    for c in ciks:
        if c and c not in candidates:
            candidates.append(c)
    filer_prefix = adsh.split("-")[0].zfill(10)
    if filer_prefix not in candidates:
        candidates.append(filer_prefix)

    last_err: Exception | None = None
    for dir_cik in candidates:
        if filename:
            xml_url = client.build_archive_url(dir_cik, adsh, filename)
            try:
                text = client.get_text(xml_url)
                if text.lstrip().startswith("<?xml") or "<ownershipDocument" in text or "<edgarSubmission" in text:
                    return text, client.build_human_index_url(dir_cik, adsh)
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        # Fallback: inspect index.json in the filing directory
        try:
            idx = client.fetch_filing_index_json(dir_cik, adsh)
            items = idx.get("directory", {}).get("item", [])
            for item in items:
                name = str(item.get("name") or "")
                if name.endswith(".xml") and not name.startswith("R") and "FilingSummary" not in name:
                    xml_url = client.build_archive_url(dir_cik, adsh, name)
                    text = client.get_text(xml_url)
                    return text, client.build_human_index_url(dir_cik, adsh)
        except Exception as exc:  # noqa: BLE001
            last_err = exc

    raise RuntimeError(f"Unable to download XML for {adsh}: {last_err}")


def _column(recent: dict, key: str, index: int) -> str:
    values = recent.get(key) or []
    return str(values[index] or "") if index < len(values) else ""


def _collect_from_submissions(
    client: SecClient,
    cik10: str,
    target_forms: set[str],
    cutoff_date: str,
) -> list[dict[str, str]]:
    """Pull recent filings for a specific company or elite fund CIK."""
    sub = client.get_submissions(cik10)
    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    adshs = recent.get("accessionNumber", [])
    docs = recent.get("primaryDocument", [])
    tickers = sub.get("tickers", [])
    default_ticker = str(tickers[0]).upper() if tickers else ""

    out: list[dict[str, str]] = []
    for i, (form, fdate, adsh, doc) in enumerate(zip(forms, dates, adshs, docs)):
        if fdate < cutoff_date:
            break
        norm_form = str(form).upper().strip()
        if norm_form in target_forms:
            # primaryDocument often includes xsl prefix like "xslF345X06/ownership.xml" -> strip xsl folder
            clean_doc = str(doc).split("/")[-1]
            out.append(
                {
                    "form": norm_form,
                    "file_date": str(fdate),
                    "accepted": _column(recent, "acceptanceDateTime", i),
                    "period": _column(recent, "reportDate", i),
                    "adsh": str(adsh),
                    "filename": clean_doc,
                    "dir_cik": cik10,
                    "ticker": default_ticker,
                    "entity_name": str(sub.get("name") or ""),
                }
            )
    return out


def run_sec_analysis(
    client: SecClient,
    cfg: dict[str, Any],
    seen_accessions: set[str],
    history_13dg: dict[str, dict[str, Any]],
    etf_deltas: list[EtfHoldingDelta],
    ark_trades: list[dict[str, Any]],
    days_back: int = 2,
    mode: str = "daily",
    cluster_state: dict[str, Any] | None = None,
) -> tuple[AnalysisBundle, set[str], dict[str, dict[str, Any]]]:
    """Execute full SEC + ETF collection, 4-layer filtering, and signal classification."""
    now_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST")
    end_date = datetime.now(timezone.utc).date().isoformat()
    cutoff_date = (datetime.now(timezone.utc).date() - timedelta(days=days_back)).isoformat()

    wl_cfg = cfg["watchlist"]
    core_tickers = {t.upper() for t in wl_cfg.get("core_tickers", [])}
    qqq_proxies = {t.upper() for t in wl_cfg.get("qqq_proxy_components", [])}
    watched_all = core_tickers | qqq_proxies
    thresholds = cfg.get("thresholds", {})
    passive_kw = cfg.get("passive_giant_keywords", [])

    elite_map: dict[str, dict[str, str]] = {
        str(e["cik"]).zfill(10): e for e in cfg.get("elite_ciks", [])
    }

    # Resolve Ticker -> CIK once
    client.load_company_tickers()
    watched_ciks: dict[str, str] = {}
    for tk in sorted(watched_all, key=lambda t: (t not in core_tickers, t)):
        cik = client.cik_for_ticker(tk)
        if cik:
            watched_ciks.setdefault(cik, tk)

    bundle = AnalysisBundle(
        generated_at=now_str,
        lookback_window=f"{cutoff_date} ~ {end_date}",
        etf_deltas=etf_deltas,
        ark_trades=ark_trades,
        etf_rebalance=detect_ark_rebalance(etf_deltas),
    )
    new_seen = set(seen_accessions)
    new_13dg_hist = dict(history_13dg)

    parse_errors = set()
    accepted = {}
    form4_files = set()
    form4_txs: list[Form4Transaction] = []
    form144_filings: list[Form144Filing] = []
    sc13_filings: list[Schedule13Filing] = []

    target_forms = {"4", "4/A", "SCHEDULE 13D", "SCHEDULE 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A", "SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A"}
    watchlist_forms = target_forms | {"144", "144/A"}

    # 1) Targeted scan of Watchlist company CIKs (fast & complete, including Form 144 proposed insider/affiliate sales)
    for cik10, tk in watched_ciks.items():
        try:
            filings = _collect_from_submissions(client, cik10, watchlist_forms, cutoff_date)
        except Exception as exc:  # noqa: BLE001
            bundle.coverage_notes.append(f"自选 {tk} 的 SEC 申报数据未取到")
            print(f"[SEC] Watchlist CIK {cik10} ({tk}) error: {exc}", file=sys.stderr)
            continue
        for item in filings:
            adsh = item["adsh"]
            accepted[adsh] = item.get("accepted", "")
            if adsh in new_seen:
                continue
            try:
                xml_text, url = _fetch_xml_for_hit(client, [cik10], adsh, item["filename"])
                if item["form"] in ("4", "4/A"):
                    form4_txs.extend(parse_form4_xml(xml_text, adsh, item["file_date"], sec_url=url))
                    form4_files.add(adsh)
                elif item["form"].startswith("144"):
                    parsed144 = parse_form144_xml(xml_text, adsh, item["file_date"], fallback_ticker=tk, sec_url=url)
                    if parsed144:
                        form144_filings.append(parsed144)
                else:
                    parsed = parse_schedule_13_xml(xml_text, adsh, item["file_date"], fallback_ticker=tk, sec_url=url)
                    if parsed:
                        sc13_filings.append(parsed)
                new_seen.add(adsh)
            except Exception as exc:  # noqa: BLE001
                parse_errors.add(adsh)
                print(f"[SEC] Parse error {adsh}: {exc}", file=sys.stderr)

    # 2) Targeted scan of Elite Smart Money CIKs (13D, 13G, Form 4, and 13F-HR notifications)
    elite_forms = target_forms | {"13F-HR", "13F-HR/A"}
    for ecik, meta in elite_map.items():
        try:
            filings = _collect_from_submissions(client, ecik, elite_forms, cutoff_date)
        except Exception as exc:  # noqa: BLE001
            bundle.coverage_notes.append(f"{meta['name']} 的 SEC 申报数据未取到")
            print(f"[SEC] Elite CIK {ecik} error: {exc}", file=sys.stderr)
            continue
        for item in filings:
            adsh = item["adsh"]
            accepted[adsh] = item.get("accepted", "")
            if adsh in new_seen:
                continue
            if item["form"].startswith("13F-HR"):
                url = client.build_human_index_url(ecik, adsh)
                bundle.elite_13f_alerts.append(
                    SmartSignal(
                        signal_type="OPPORTUNITY",
                        source="FORM13F",
                        ticker="PORTFOLIO",
                        company=meta["name"],
                        actor=meta["name"],
                        actor_tier=meta["tier"],
                        summary=f"顶级机构 **{meta['name']}** 提交了最新 `{item['form']}` 季度持仓报告",
                        event_date=item["period"],
                        source_id=adsh,
                        filing_at=item["accepted"],
                        filing_date=item["file_date"],
                        action_label="季报更新",
                        source_label="SEC 13F-HR 季报",
                        sec_url=url,
                        score=80,
                    )
                )
                new_seen.add(adsh)
                continue

            try:
                xml_text, url = _fetch_xml_for_hit(client, [ecik], adsh, item["filename"])
                if item["form"] in ("4", "4/A"):
                    form4_txs.extend(parse_form4_xml(xml_text, adsh, item["file_date"], sec_url=url))
                    form4_files.add(adsh)
                else:
                    parsed = parse_schedule_13_xml(xml_text, adsh, item["file_date"], sec_url=url)
                    if parsed:
                        if not parsed.ticker and parsed.issuer_cik:
                            parsed.ticker = client.ticker_for_cik(parsed.issuer_cik) or ""
                        sc13_filings.append(parsed)
                new_seen.add(adsh)
            except Exception as exc:  # noqa: BLE001
                parse_errors.add(adsh)
                print(f"[SEC] Elite parse error {adsh}: {exc}", file=sys.stderr)

    # 3) Market-wide EFTS scan for ALL Schedule 13D/13G and recent Form 4 (captures non-watchlist alpha)
    default_hits = int(thresholds.get("max_efts_hits_per_query", 300))
    max_hits_13dg = int(thresholds.get("max_efts_hits_13dg", default_hits))
    max_hits_form4 = int(thresholds.get("max_efts_hits_form4", default_hits))
    for query_forms, max_hits in (
        (["SCHEDULE 13D", "SCHEDULE 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A", "SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A"], max_hits_13dg),
        (["4", "4/A"], max_hits_form4),
    ):
        try:
            hits = client.search_efts(query_forms, days_back=days_back, size=max_hits)
        except Exception as exc:  # noqa: BLE001
            bundle.coverage_notes.append(f"EFTS {query_forms[0]} 查询失败，覆盖不完整")
            print(f"[SEC] EFTS error {query_forms}: {exc}", file=sys.stderr)
            continue

        for hit in hits:
            adsh, fname, ciks, form, fdate = _extract_adsh_and_file(hit)
            if not adsh or adsh in new_seen:
                continue
            try:
                xml_text, url = _fetch_xml_for_hit(client, ciks, adsh, fname)
                if form in ("4", "4/A"):
                    form4_txs.extend(parse_form4_xml(xml_text, adsh, fdate, sec_url=url))
                    form4_files.add(adsh)
                else:
                    parsed = parse_schedule_13_xml(xml_text, adsh, fdate, sec_url=url)
                    if parsed:
                        if not parsed.ticker and parsed.issuer_cik:
                            parsed.ticker = client.ticker_for_cik(parsed.issuer_cik) or ""
                        sc13_filings.append(parsed)
                new_seen.add(adsh)
            except Exception:  # noqa: BLE001
                parse_errors.add(adsh)
                continue

    if parse_errors:
        bundle.coverage_notes.append(f"SEC 原文未解析 {len(parse_errors - new_seen)} 份，下轮重试" if parse_errors - new_seen else "SEC 初次解析失败的原文已补取")
    bundle.coverage_notes.extend(getattr(client, "efts_coverage", []))

    # 4) Signal Filtering, Scoring & Classification
    min_buy = float(thresholds.get("min_insider_buy_usd", 50000))
    min_sell = float(thresholds.get("min_non_10b5_1_sell_usd", 1000000))
    min_sell_pct = float(thresholds.get("min_sell_pct_of_holding", 15.0))

    # Cluster buys/sells use persistent sliding windows in cluster_state below.

    for tx in form4_txs:
        tk = tx.ticker or client.ticker_for_cik(tx.issuer_cik) or tx.issuer_name[:8]
        tx.ticker = tk
        is_core = tk in core_tickers
        is_proxy = tk in qqq_proxies
        is_elite = tx.owner_cik in elite_map
        elite_label = elite_map[tx.owner_cik]["name"] if is_elite else ""
        role_cn = _translate_role(tx.owner_role)

        # Ignore routine noise (A=Award, F=Tax withholding, M=Exercise, G=Gift) unless core watchlist non-routine
        if tx.transaction_code == "P" and not tx.is_derivative:
            if tx.value_usd >= min_buy or is_core or is_elite:
                plan_note = "10b5-1计划" if tx.is_10b5_1 else "非计划主动买入"
                sig = SmartSignal(
                    signal_type="OPPORTUNITY",
                    source="FORM4",
                    ticker=tk,
                    company=tx.issuer_name,
                    actor=elite_label or f"{tx.owner_name} ({role_cn})",
                    actor_tier=elite_map[tx.owner_cik]["tier"] if is_elite else "insider",
                    summary=(
                        f"买入 **{tx.shares:,.0f} 股** @ ${tx.price:,.2f}（金额 **${tx.value_usd:,.0f}**，"
                        f"持仓变动 **+{tx.pct_of_position:.1f}%**，交易后持 `{tx.shares_after:,.0f}` 股，{plan_note}）"
                    ),
                    event_date=tx.transaction_date,
                    filing_date=tx.filing_date,
                    filing_at=accepted.get(tx.accession, ""),
                    source_id=f"{tx.accession}:{tx.line_number}",
                    action_label="买入",
                    source_label="SEC Form 4 公告",
                    value_usd=tx.value_usd,
                    delta_pct=tx.pct_of_position,
                    is_watchlist=(is_core or is_proxy),
                    sec_url=tx.sec_url,
                    score=90 if (is_core or is_elite) else 70,
                )
                if is_core or is_proxy:
                    bundle.watchlist_signals.append(sig)
                bundle.opportunity_signals.append(sig)

        elif tx.transaction_code == "S" and not tx.is_derivative:
            # Key noise filter: ignore scheduled 10b5-1 sales unless massive on core watchlist
            if tx.is_10b5_1:
                if is_core and tx.value_usd >= 10_000_000:
                    bundle.watchlist_signals.append(
                        SmartSignal(
                            signal_type="WATCHLIST_INFO",
                            source="FORM4",
                            ticker=tk,
                            company=tx.issuer_name,
                            actor=f"{tx.owner_name} ({role_cn})",
                            actor_tier="insider_10b5_1",
                            summary=(
                                f"预设10b5-1计划卖出 **{tx.shares:,.0f} 股**（${tx.value_usd:,.0f}，"
                                f"持仓变动 -{tx.pct_of_position:.1f}%，交易后持 `{tx.shares_after:,.0f}` 股）"
                            ),
                            event_date=tx.transaction_date,
                            filing_date=tx.filing_date,
                            filing_at=accepted.get(tx.accession, ""),
                            source_id=f"{tx.accession}:{tx.line_number}",
                            action_label="计划减持",
                            source_label="SEC Form 4 公告",
                            value_usd=tx.value_usd,
                            delta_pct=-tx.pct_of_position,
                            is_watchlist=True,
                            sec_url=tx.sec_url,
                            score=40,
                        )
                    )
                continue

            # Non-10b5-1 discretionary selling -> high signal! (Aggregated persistently in sell_transactions below)
            if (tx.value_usd >= min_sell) or (tx.pct_of_position >= min_sell_pct and tx.value_usd >= 200_000) or (is_core and tx.value_usd >= 250_000):
                sig = SmartSignal(
                    signal_type="RISK",
                    source="FORM4",
                    ticker=tk,
                    company=tx.issuer_name,
                    actor=elite_label or f"{tx.owner_name} ({role_cn})",
                    actor_tier=elite_map[tx.owner_cik]["tier"] if is_elite else "insider_discretionary",
                    summary=(
                        f"非10b5-1临时卖出 **{tx.shares:,.0f} 股** @ ${tx.price:,.2f}（套现 **${tx.value_usd:,.0f}**，"
                        f"占其个人持股 **-{tx.pct_of_position:.1f}%**，剩余 `{tx.shares_after:,.0f}` 股）"
                    ),
                    event_date=tx.transaction_date,
                    filing_date=tx.filing_date,
                    filing_at=accepted.get(tx.accession, ""),
                    source_id=f"{tx.accession}:{tx.line_number}",
                    action_label="非计划卖出",
                    source_label="SEC Form 4 公告",
                    value_usd=tx.value_usd,
                    delta_pct=-tx.pct_of_position,
                    is_watchlist=(is_core or is_proxy),
                    sec_url=tx.sec_url,
                    score=95 if (is_core or tx.pct_of_position >= 20.0) else 75,
                )
                if is_core or is_proxy:
                    bundle.watchlist_signals.append(sig)
                bundle.risk_signals.append(sig)

    # 4b) Watchlist Form 144 Proposed Sales (catches former officers/affiliates who stopped filing Form 4)
    seen_f144_keys: set[tuple[str, str, str, int]] = set()
    for f144 in form144_filings:
        tk = f144.ticker
        dedup_key = (tk, f144.seller_name.upper(), f144.approx_sale_date, int(round(f144.shares)))
        if dedup_key in seen_f144_keys:
            continue
        seen_f144_keys.add(dedup_key)

        is_core = tk in core_tickers
        # Skip if Form 4 already captured the same seller & ~same share sale on this ticker
        seller_last = f144.seller_name.upper().split()[-1] if f144.seller_name.strip() else ""
        already_in_form4 = any(
            tx.ticker == tk
            and tx.transaction_code == "S"
            and seller_last
            and seller_last in tx.owner_name.upper()
            and abs(tx.shares - f144.shares) <= max(5.0, 0.02 * f144.shares)
            for tx in form4_txs
        )
        if already_in_form4:
            continue

        rel_cn = _translate_role(" / ".join(f144.relationships))
        if f144.is_10b5_1:
            if not (is_core and f144.market_value_usd >= 10_000_000):
                continue
            plan_txt = f"预设10b5-1计划（签于 {f144.plan_adoption_date}）" if f144.plan_adoption_date else "预设10b5-1计划"
            bundle.watchlist_signals.append(
                SmartSignal(
                    signal_type="WATCHLIST_INFO",
                    source="FORM144",
                    ticker=tk,
                    company=f144.issuer_name,
                    actor=f"{f144.seller_name} ({rel_cn})",
                    actor_tier="affiliate_144_10b5_1",
                    summary=f"{plan_txt}拟卖出 **{f144.shares:,.0f} 股**（申报市值 **${f144.market_value_usd:,.0f}**）",
                    event_date=f144.approx_sale_date,
                    filing_date=f144.filing_date,
                    filing_at=accepted.get(f144.accession, ""),
                    source_id=f144.accession,
                    action_label="计划拟减持",
                    source_label="SEC Form 144 拟减持",
                    value_usd=f144.market_value_usd,
                    is_watchlist=True,
                    sec_url=f144.sec_url,
                    score=38,
                )
            )
            continue

        if (is_core and f144.market_value_usd >= 250_000) or f144.market_value_usd >= min_sell:
            sig = SmartSignal(
                signal_type="RISK",
                source="FORM144",
                ticker=tk,
                company=f144.issuer_name,
                actor=f"{f144.seller_name} ({rel_cn})",
                actor_tier="affiliate_144_discretionary",
                summary=f"非10b5-1临时拟卖出 **{f144.shares:,.0f} 股**（申报市值 **${f144.market_value_usd:,.0f}**）",
                event_date=f144.approx_sale_date,
                filing_date=f144.filing_date,
                filing_at=accepted.get(f144.accession, ""),
                source_id=f144.accession,
                action_label="非计划拟减持",
                source_label="SEC Form 144 拟减持",
                value_usd=f144.market_value_usd,
                is_watchlist=True,
                sec_url=f144.sec_url,
                score=88 if is_core else 72,
            )
            bundle.watchlist_signals.append(sig)
            bundle.risk_signals.append(sig)

    # Detect Form 4 Cluster Buys & Non-Watchlist / Watchlist Insider Consensus across persistent windows
    def _collect_cluster_candidates(
        history: dict[str, Any],
        horizon_days: int,
        predicate: Any,
    ) -> list[tuple[str, list[Form4Transaction], list[str]]]:
        window_start = (datetime.fromisoformat(end_date).date() - timedelta(days=max(1, horizon_days) - 1)).isoformat()
        for key, row in list(history.items()):
            if not window_start <= str(row.get("transaction_date") or "") <= end_date:
                del history[key]
        for tx in form4_txs:
            if predicate(tx) and window_start <= tx.transaction_date <= end_date:
                history[f"{tx.accession}:{tx.line_number}"] = asdict(tx)

        grouped: dict[str, list[Form4Transaction]] = defaultdict(list)
        for row in history.values():
            grouped[row["issuer_cik"] or row["ticker"]].append(Form4Transaction(**row))

        results: list[tuple[str, list[Form4Transaction], list[str]]] = []
        for issuer, txs in grouped.items():
            txs.sort(key=lambda t: (t.transaction_date, t.filing_date, t.accession, t.line_number))
            owners = sorted({t.owner_cik if t.owner_cik.strip("0") else t.owner_name for t in txs} - {""})
            results.append((issuer, txs, owners))
        return results

    state = cluster_state if cluster_state is not None else {}
    min_cluster = int(thresholds.get("cluster_buy_min_insiders", 3))
    horizon = max(1, int(thresholds.get("cluster_buy_window_days", 30)))
    buy_history = state.setdefault("transactions", {})
    active_clusters = state.setdefault("active", {})
    buy_candidates = _collect_cluster_candidates(
        buy_history,
        horizon,
        lambda t: t.transaction_code == "P" and not t.is_derivative and not t.is_10b5_1,
    )
    next_clusters: dict[str, list[str]] = {}
    for issuer, txs, owners in buy_candidates:
        tk = txs[-1].ticker
        tot_val = sum(t.value_usd for t in txs)
        if len(owners) < min_cluster or (tot_val < 200_000 and tk not in watched_all):
            continue
        next_clusters[issuer] = owners
        if active_clusters.get(issuer) == owners:
            continue
        details = "；".join(f"{t.owner_name} {t.transaction_date} 买入 {t.shares:,.0f} 股 [原文]({t.sec_url})" for t in txs)
        sig = SmartSignal(
            signal_type="CONSENSUS", source="CLUSTER_BUY", ticker=tk, company=txs[-1].issuer_name,
            actor=f"{len(owners)} 位不同报告人", actor_tier="cluster_buy",
            summary=f"{horizon} 天内披露买入合计 **${tot_val:,.0f}**。{details}",
            period_start=txs[0].transaction_date, event_date=txs[-1].transaction_date,
            filing_date=max(t.filing_date for t in txs),
            source_id=f"{issuer}:{txs[-1].accession}:{txs[-1].line_number}:{'-'.join(owners)}",
            action_label="集群买入", source_label="SEC Form 4 集群", value_usd=tot_val,
            is_watchlist=tk in watched_all, sec_url=txs[-1].sec_url, score=96,
        )
        bundle.opportunity_signals.append(sig)
        if sig.is_watchlist:
            bundle.watchlist_signals.append(sig)
        else:
            bundle.non_watchlist_consensus.append(sig)
    state["active"] = next_clusters

    min_sell_cluster = int(thresholds.get("cluster_sell_min_insiders", 3))
    sell_horizon = max(1, int(thresholds.get("cluster_sell_window_days", 14)))
    min_sell_cluster_val = float(thresholds.get("cluster_sell_min_value_usd", 2_000_000))
    sell_history = state.setdefault("sell_transactions", {})
    active_sell_clusters = state.setdefault("active_sell", {})
    sell_candidates = _collect_cluster_candidates(
        sell_history,
        sell_horizon,
        lambda t: t.transaction_code == "S" and not t.is_derivative and not t.is_10b5_1,
    )
    next_sell_clusters: dict[str, list[str]] = {}
    for issuer, txs, owners in sell_candidates:
        tk = txs[-1].ticker
        tot_val = sum(t.value_usd for t in txs)
        if len(owners) < min_sell_cluster:
            continue
        if tot_val < min_sell_cluster_val and (tk not in watched_all or tot_val < 500_000):
            continue
        next_sell_clusters[issuer] = owners
        if active_sell_clusters.get(issuer) == owners:
            continue
        # Aggregate per owner so detail snippet shows top distinct insiders cleanly
        per_owner: dict[str, tuple[float, Form4Transaction]] = {}
        for t in txs:
            okey = t.owner_cik if t.owner_cik.strip("0") else t.owner_name
            prev_val, _ = per_owner.get(okey, (0.0, t))
            per_owner[okey] = (prev_val + t.value_usd, t)
        top_owners = sorted(per_owner.values(), key=lambda x: x[0], reverse=True)[:4]
        detail_parts = []
        for oval, t in top_owners:
            r_cn = _translate_role(t.owner_role)
            pct_txt = "100%清仓" if t.shares_after <= 0 else f"减-{t.pct_of_position:.0f}%"
            detail_parts.append(f"{t.owner_name}({r_cn}, {t.transaction_date or '日期未知'}, {pct_txt}, ${oval:,.0f})")
        is_watch = tk in watched_all
        sig = SmartSignal(
            signal_type="RISK",
            source="CLUSTER_SELL",
            ticker=tk,
            company=txs[-1].issuer_name,
            actor=f"{len(owners)} 位高管非计划协同套现",
            actor_tier="cluster_sell",
            summary=f"{sell_horizon} 天内非 10b5-1 同步抛售，合计套现 **${tot_val:,.0f}** ｜ 明细：{'；'.join(detail_parts)}",
            period_start=txs[0].transaction_date,
            event_date=txs[-1].transaction_date,
            filing_date=max((t.filing_date for t in txs if t.filing_date), default=""),
            source_id=f"sell:{issuer}:{txs[-1].accession}:{txs[-1].line_number}:{'-'.join(owners)}",
            action_label="集群卖出",
            source_label="SEC Form 4 集群",
            value_usd=tot_val,
            is_watchlist=is_watch,
            sec_url=txs[-1].sec_url,
            score=95 if is_watch else 92,
        )
        bundle.risk_signals.append(sig)
        if is_watch:
            bundle.watchlist_signals.append(sig)
        else:
            bundle.non_watchlist_consensus.append(sig)
    state["active_sell"] = next_sell_clusters

    # Process Schedule 13D / 13G filings
    sc13_by_ticker: dict[str, list[Schedule13Filing]] = defaultdict(list)
    for f13 in sorted(sc13_filings, key=lambda f: (f.filing_date, f.accession)):
        is_13d = "13D" in f13.form_type
        is_elite = f13.filer_cik in elite_map
        if not is_13d and not is_elite and _is_passive_giant(f13.reporting_persons, passive_kw):
            # Filter out routine Vanguard/BlackRock/StateStreet 13G filings unless extreme drop
            continue

        tk = f13.ticker or f13.issuer_name[:12]
        is_watched = f13.ticker in watched_all
        hist_key = f"{f13.filer_cik}:{f13.issuer_cik}"
        latest_known = new_13dg_hist.get(hist_key)
        prev = latest_known if latest_known and latest_known.get("date", "") <= f13.filing_date else None
        delta_pct = (f13.percent_of_class - float(prev.get("percent", 0.0))) if prev else f13.percent_of_class
        if not latest_known or latest_known.get("date", "") <= f13.filing_date:
            new_13dg_hist[hist_key] = {
                "shares": f13.shares_owned,
                "percent": f13.percent_of_class,
                "date": f13.filing_date,
            }

        is_amend = "/A" in f13.form_type.upper()
        is_specialist = _is_specialist_fund(f13.reporting_persons)

        if prev is None:
            if is_amend:
                action_lbl = "持仓修订/重申" if is_13d else "大股东修订"
            else:
                action_lbl = "首次举牌" if is_13d else "首次披露"
            change_str = f"持股 **{f13.percent_of_class:.2f}%**（`{f13.shares_owned:,.0f}` 股）"
        elif delta_pct >= 0.5:
            action_lbl = "持股比例上升"
            change_str = f"持股比例上升 **{delta_pct:.2f} 个百分点** → 持股 **{f13.percent_of_class:.2f}%**（`{f13.shares_owned:,.0f}` 股）"
        elif delta_pct <= -0.5:
            action_lbl = "持股比例下降"
            change_str = f"持股比例下降 **{abs(delta_pct):.2f} 个百分点** → 降至 **{f13.percent_of_class:.2f}%**（`{f13.shares_owned:,.0f}` 股）"
        else:
            action_lbl = "微调"
            change_str = f"持仓微调至 **{f13.percent_of_class:.2f}%**（`{f13.shares_owned:,.0f}` 股）"

        # Skip passive giant 13Gs, minor 13Gs, and pure M&A/SPAC share-exchange 13Ds for unknown filers
        if not is_13d and not is_elite and not is_specialist and not is_watched and abs(delta_pct) < 1.5 and f13.percent_of_class < 5.0:
            continue
        if is_13d and not is_elite and not is_specialist and not is_watched and _is_merger_or_structural_13d(f13.purpose_text):
            continue

        actor_name = elite_map[f13.filer_cik]["name"] if is_elite else ", ".join(f13.reporting_persons[:2])
        # Any <5% stake in a /A amendment (even without prior run cache) is an exit below the 5% threshold
        is_exit = f13.percent_of_class < 5.0 and (prev is not None or is_amend)
        if is_exit:
            action_lbl = "持股披露低于5%"
        sig_type = "RISK" if (is_exit or delta_pct <= -1.0) else "OPPORTUNITY"
        purpose_snippet = f" ｜ 声明意图: {f13.purpose_text[:140]}..." if f13.purpose_text else ""

        if is_13d and (is_elite or is_specialist):
            sig_score = 98
        elif is_specialist or is_elite:
            sig_score = 93
        elif is_13d and not is_amend:
            sig_score = 90
        elif is_13d:
            sig_score = 62 if prev is None and delta_pct >= 0 else 70
        else:
            sig_score = 60

        sig = SmartSignal(
            signal_type=sig_type,
            source="SC13D" if is_13d else "SC13G",
            ticker=tk,
            company=f13.issuer_name,
            actor=actor_name or f"CIK {f13.filer_cik}",
            actor_tier=elite_map[f13.filer_cik]["tier"] if is_elite else ("specialist_fund" if is_specialist else ("activist_13d" if is_13d else "holder_13g")),
            summary=f"[`{f13.form_type}`] {change_str}{purpose_snippet}",
            event_date=f13.trigger_date,
            filing_at=accepted.get(f13.accession, ""),
            source_id=f13.accession,
            filing_date=f13.filing_date,
            action_label=action_lbl,
            source_label="SEC 13D 举牌" if is_13d else "SEC 13G 大股东",
            delta_pct=delta_pct,
            is_watchlist=is_watched,
            sec_url=f13.sec_url,
            score=sig_score,
        )
        if is_watched:
            bundle.watchlist_signals.append(sig)
        if sig_type == "OPPORTUNITY":
            bundle.opportunity_signals.append(sig)
            sc13_by_ticker[tk].append(f13)
        else:
            bundle.risk_signals.append(sig)

    # Non-Watchlist 13D/13G Multi-Filer Consensus (opportunities >=5% only)
    for tk, flist in sc13_by_ticker.items():
        distinct_filers = {f.filer_cik for f in flist}
        if len(distinct_filers) >= 2 and tk not in watched_all:
            actor_pcts = [
                f"{', '.join(f.reporting_persons[:1]) or f.filer_cik}({f.percent_of_class:.2f}%)"
                for f in flist
            ]
            has_top_fund = any(f.filer_cik in elite_map or _is_specialist_fund(f.reporting_persons) for f in flist)
            bundle.non_watchlist_consensus.append(
                SmartSignal(
                    signal_type="CONSENSUS",
                    source="SC13_CONSENSUS",
                    ticker=tk,
                    company=flist[0].issuer_name,
                    actor=f"{len(distinct_filers)} 家大股东同步（{'，'.join(actor_pcts[:3])}）",
                    actor_tier="multi_13dg_specialist" if has_top_fund else "multi_13dg",
                    summary=f"密集披露 5%+ 权益举牌：{' ； '.join(actor_pcts)}",
                    source_id=":".join(sorted(f.accession for f in flist)),
                    filing_date=max(f.filing_date for f in flist),
                    action_label="顶级基金共振举牌" if has_top_fund else "多方同步举牌",
                    source_label="SEC 13D/13G 多方同步",
                    is_watchlist=False,
                    sec_url=flist[0].sec_url,
                    score=96 if has_top_fund else 90,
                )
            )

    # 5) Active ETF Multi-Fund Consensus (Watchlist + Non-Watchlist!)
    etf_buy_map: dict[tuple[str, str, str], list[EtfHoldingDelta]] = defaultdict(list)
    etf_sell_map: dict[tuple[str, str, str], list[EtfHoldingDelta]] = defaultdict(list)
    for d in etf_deltas:
        if d.delta_shares > 0:
            etf_buy_map[d.ticker, d.previous_date, d.date].append(d)
        elif d.delta_shares < 0:
            etf_sell_map[d.ticker, d.previous_date, d.date].append(d)

        if d.ticker in watched_all and abs(d.est_flow_usd) >= 100_000:
            verb = {"NEW": "快照新出现", "EXIT": "快照中消失", "INCREASE": "持股数增加", "DECREASE": "持股数减少"}[d.action]
            role = rebalance_role(bundle.etf_rebalance, d.etf, d.ticker)
            role_note = rebalance_note(role)
            summary = f"{verb} **{d.delta_shares:+,.0f} 股**（约 ${abs(d.est_flow_usd):,.0f}，当前权重 {d.weight_curr:.2f}%）"
            if role_note:
                summary += f"；{role_note}"
            bundle.watchlist_signals.append(
                SmartSignal(
                    signal_type="OPPORTUNITY" if d.delta_shares > 0 else "RISK",
                    source="ETF_DIFF",
                    ticker=d.ticker,
                    company=d.company,
                    actor=f"主动ETF {d.etf}",
                    actor_tier="active_etf",
                    summary=summary,
                    event_date=d.date,
                    period_start=d.previous_date,
                    source_id=f"{d.etf}:{d.date}:{d.ticker}",
                    action_label=verb,
                    source_label=f"主动管理 ETF ({d.etf})",
                    value_usd=abs(d.est_flow_usd),
                    is_watchlist=True,
                    score=78,
                )
            )

    min_etf_funds = int(thresholds.get("etf_consensus_min_funds", 2))
    for (tk, previous_date, snapshot_date), dlist in etf_buy_map.items():
        if len({d.etf for d in dlist}) >= min_etf_funds:
            tot_flow = sum(d.est_flow_usd for d in dlist)
            funds_str = ", ".join(sorted({d.etf for d in dlist}))
            sig = SmartSignal(
                signal_type="CONSENSUS",
                source="ETF_CONSENSUS",
                ticker=tk,
                company=dlist[0].company,
                actor=f"{len({d.etf for d in dlist})} 只主动ETF（{funds_str}）",
                actor_tier="etf_consensus",
                summary=(
                    f"同区间持股增加，按快照价格估算约 **${tot_flow:,.0f}**"
                    + ("；均为各基金全组合等比例加仓的一部分" if _all_rebalance_component(bundle.etf_rebalance, dlist) else "")
                ),
                event_date=dlist[0].date,
                period_start=previous_date,
                action_label="多ETF持股增加",
                source_label="主动管理 ETF 共振",
                value_usd=tot_flow,
                is_watchlist=(tk in watched_all),
                score=86,
            )
            if tk not in watched_all:
                bundle.non_watchlist_consensus.append(sig)
            bundle.opportunity_signals.append(sig)

    for (tk, previous_date, snapshot_date), dlist in etf_sell_map.items():
        if len({d.etf for d in dlist}) >= min_etf_funds:
            tot_flow = sum(abs(d.est_flow_usd) for d in dlist)
            funds_str = ", ".join(sorted({d.etf for d in dlist}))
            sig = SmartSignal(
                signal_type="RISK",
                source="ETF_CONSENSUS",
                ticker=tk,
                company=dlist[0].company,
                actor=f"{len({d.etf for d in dlist})} 只主动ETF（{funds_str}）",
                actor_tier="etf_consensus",
                summary=(
                    f"同区间持股减少，按快照价格估算约 **${tot_flow:,.0f}**"
                    + ("；均为各基金全组合等比例减仓的一部分" if _all_rebalance_component(bundle.etf_rebalance, dlist) else "")
                ),
                event_date=dlist[0].date,
                period_start=previous_date,
                action_label="多ETF持股减少",
                source_label="主动管理 ETF 共振",
                value_usd=tot_flow,
                is_watchlist=(tk in watched_all),
                score=82,
            )
            if tk not in watched_all:
                bundle.non_watchlist_consensus.append(sig)
            bundle.risk_signals.append(sig)

    # Sort all lists by priority score then USD value
    for lst in (
        bundle.watchlist_signals,
        bundle.non_watchlist_consensus,
        bundle.opportunity_signals,
        bundle.risk_signals,
    ):
        lst.sort(key=lambda s: (s.score, s.value_usd), reverse=True)

    bundle.stats = {
        "form4_parsed": len(form4_txs),
        "form4_filings": len(form4_files),
        "form4_selected": len({s.source_id for group in [bundle.watchlist_signals, bundle.opportunity_signals, bundle.risk_signals] for s in group if s.source == "FORM4"}),
        "form144_parsed": len(seen_f144_keys),
        "sc13_parsed": len(sc13_filings),
        "etf_deltas": len(etf_deltas),
        "watchlist_hits": len(bundle.watchlist_signals),
        "non_watchlist_consensus": len(bundle.non_watchlist_consensus),
        "opportunities": len(bundle.opportunity_signals),
        "risks": len(bundle.risk_signals),
    }
    return bundle, new_seen, new_13dg_hist


def _translate_role(role: str) -> str:
    """Translate common SEC Form 4 / Form 144 English officer titles into plain Chinese."""
    if not role:
        return "内部人"
    low = role.lower()
    mapping = [
        ("chief accounting officer", "首席会计官"),
        ("chief financial officer", "首席财务官(CFO)"),
        ("chief executive officer", "首席执行官(CEO)"),
        ("chief operating officer", "首席运营官(COO)"),
        ("chief operations officer", "首席运营官(COO)"),
        ("chief tech", "技术与产品总裁"),
        ("general counsel", "法务长/总法律顾问"),
        ("president real estate", "地产业务执行副总裁"),
        ("president and coo", "总裁兼首席运营官(COO)"),
        ("president and ceo", "总裁兼CEO"),
        ("group pres", "区域总裁"),
        ("chief development officer", "首席发展官"),
        ("controller", "财务总监"),
        ("evp", "执行副总裁"),
        ("svp", "高级副总裁"),
        ("vp", "副总裁"),
        ("officer", "高管"),
        ("director", "董事"),
        ("10% stockholder", "10%大股东"),
    ]
    matched: list[str] = []
    for eng, cn in mapping:
        if eng in low and cn not in matched:
            matched.append(cn)
    if "董事" in role and "董事" not in matched:
        matched.append("董事")
    if "10%大股东" in role and "10%大股东" not in matched:
        matched.append("10%大股东")
    return " / ".join(matched[:2]) if matched else role


def _parse_13f_full_table(
    client: SecClient,
    cik: str,
    adsh: str,
    cache_13f: dict[str, Any] | None = None,
) -> tuple[dict[str, list[float]], float]:
    """Parse (or load cached) 13F-HR equity holdings as ({issuer_upper: [shares, value]}, total_val)."""
    cache_key = f"equity-v2:{cik}:{adsh}"
    if cache_13f is not None and cache_key in cache_13f:
        entry = cache_13f[cache_key]
        return entry.get("issuers", {}), float(entry.get("total_val", 0.0))

    idx = client.fetch_filing_index_json(cik, adsh)
    xmls = [
        i["name"]
        for i in idx.get("directory", {}).get("item", [])
        if str(i.get("name") or "").lower().endswith(".xml") and "primary_doc" not in str(i.get("name") or "").lower()
    ]
    issuers_map: dict[str, list[float]] = {}
    total_val = 0.0
    has_table = False
    for xf in xmls:
        txt = client.get_text(client.build_archive_url(cik, adsh, xf))
        if "informationTable" not in txt and "infoTable" not in txt:
            continue
        root = ET.fromstring(txt)
        has_table = True
        for it in root:
            cusip, security_class, share_type = "", "", ""
            issuer, val, sh, pc = "", 0.0, 0.0, ""
            for ch in it:
                tag = ch.tag.split("}")[-1]
                if tag == "nameOfIssuer":
                    issuer = (ch.text or "").strip().upper()
                elif tag == "cusip":
                    cusip = (ch.text or "").strip().upper()
                elif tag == "titleOfClass":
                    security_class = (ch.text or "").strip().upper()
                elif tag == "value":
                    val = float(ch.text or 0)
                elif tag == "putCall":
                    pc = (ch.text or "").strip()
                elif tag == "shrsOrPrnAmt":
                    for s in ch:
                        if s.tag.split("}")[-1] == "sshPrnamt":
                            sh = float(s.text or 0)
                        elif s.tag.split("}")[-1] == "sshPrnamtType":
                            share_type = (s.text or "").strip()
            total_val += val
            if pc or not issuer or share_type != "SH":
                continue
            security = "|".join((issuer, cusip, security_class))
            prev_pair = issuers_map.get(security, [0.0, 0.0])
            issuers_map[security] = [prev_pair[0] + sh, prev_pair[1] + val]

    if not has_table:
        raise ValueError("13F 持仓表未取到")
    if cache_13f is not None:
        cache_13f[cache_key] = {"total_val": total_val, "issuers": issuers_map}
    return issuers_map, total_val


def _build_issuer_kw_map(
    tickers: list[str],
    cfg: dict[str, Any] | None,
    client: SecClient,
) -> dict[str, str]:
    """Build {ISSUER_KEYWORD_UPPER: TICKER} dynamically from config issuer_aliases + SEC company titles."""
    aliases_cfg = (cfg or {}).get("watchlist", {}).get("issuer_aliases", {})
    default_aliases = {
        "NVDA": ["NVIDIA"],
        "MU": ["MICRON TECHNOLOGY", "MICRON TECH"],
        "SPCX": ["SPACE EXPLORATION"],
        "TSLA": ["TESLA"],
        "SNDK": ["SANDISK"],
    }
    kw_map: dict[str, str] = {}
    company_table = client.load_company_tickers()
    for tk in tickers:
        tk_u = tk.upper().strip()
        raw_aliases = aliases_cfg.get(tk_u) or default_aliases.get(tk_u) or []
        for alias in raw_aliases:
            kw = str(alias).upper().strip()
            if kw:
                kw_map[kw] = tk_u
        if tk_u not in kw_map.values():
            title = str(company_table.get(tk_u, {}).get("title") or "").upper().strip()
            if title:
                core_kw = " ".join(title.replace(",", "").split()[:2])
                if len(core_kw) >= 4:
                    kw_map[core_kw] = tk_u
    return kw_map


def _select_tracked_13f_funds(cfg: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Select 13F-tracked institutions dynamically from config elite_ciks."""
    if cfg and cfg.get("elite_ciks"):
        tracked = [
            (str(e["cik"]).zfill(10), str(e["name"]).split(" (")[0].strip())
            for e in cfg["elite_ciks"]
            if e.get("track_13f_holdings", False)
        ]
        if tracked:
            return tracked
    return [
        ("0001656456", "Appaloosa"),
        ("0001135730", "Coatue"),
        ("0001541617", "Altimeter"),
        ("0002045724", "SituationalAwareness"),
    ]


def _collect_spotlight_13f(
    client: SecClient,
    tickers: list[str],
    cfg: dict[str, Any] | None = None,
    cache_13f: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Fetch latest vs previous 13F-HR QoQ holdings across config-driven tracked institutions."""
    wanted_kws = _build_issuer_kw_map(tickers, cfg, client)
    tracked_funds = _select_tracked_13f_funds(cfg)
    out: dict[str, list[str]] = {tk: [] for tk in tickers}
    for fcik, fname in tracked_funds:
        try:
            sub = client.get_submissions(fcik)
            rec = sub.get("filings", {}).get("recent", {})
            # Keep amendments with their report period. An add-only amendment cannot
            # substitute for a complete table; defer that period's comparison.
            periods: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
            for i, form in enumerate(rec.get("form", [])):
                if form in {"13F-HR", "13F-HR/A"}:
                    periods[_column(rec, "reportDate", i)].append(
                        (str(form), _column(rec, "filingDate", i), _column(rec, "accessionNumber", i)))
            if not periods:
                continue
            latest_period = max(periods, key=lambda k: max(e[1] for e in periods[k])) if "" in periods else max(periods)
            rows = periods[latest_period]
            originals = [row for row in rows if row[0] == "13F-HR"]
            if not originals:
                for tk in tickers:
                    out[tk].append(f"{fname} · {latest_period or '报告期未知'} 有修订申报，完整基准待核实")
                continue
            _, latest_dt, latest_adsh = max(originals, key=lambda row: row[1])
            current, total = _parse_13f_full_table(client, fcik, latest_adsh, cache_13f)
            baseline = None
            reason = "上期未知"
            prior_period = ""
            if market_day(latest_period):
                d = datetime.fromisoformat(latest_period).date()
                if d.month in (3, 6, 9, 12):
                    prior_period = (d.replace(month=d.month - 2, day=1) - timedelta(days=1)).isoformat()
                prior = periods.get(prior_period, [])
                if len(rows) != 1 or len(prior) > 1 or (prior and prior[0][0] != "13F-HR"):
                    reason = "含修订申报，期间变化待核实"
                elif prior and prior_period:
                    try:
                        baseline, _ = _parse_13f_full_table(client, fcik, prior[0][2], cache_13f)
                    except Exception:
                        reason = "上期持仓表未取到"
            for tk in tickers:
                aliases = [key for key, ticker in wanted_kws.items() if ticker == tk]
                # Multiple classes of the same issuer need an explicit security mapping.
                # Show individual CUSIPs instead of aggregating share counts across them.
                by_security = {}
                for side, table in (("now", current), ("prev", baseline or {})):
                    for security, pair in table.items():
                        issuer, cusip, klass = security.split("|")
                        if not any(kw in issuer for kw in aliases):
                            continue
                        row = by_security.setdefault((cusip, klass), {"now": [0, 0], "prev": [0, 0]})
                        row[side][0] += pair[0]
                        row[side][1] += pair[1]
                for (cusip, klass), sides in sorted(by_security.items()):
                    sh_now, value = sides["now"]
                    sh_prev = sides["prev"][0]
                    wt = value / total * 100 if total else 0
                    if baseline is None or not cusip or not klass:
                        change = reason if baseline is None else "证券类别或 CUSIP 缺失"
                        chg_str = f"本期申报持有 {sh_now:,.0f} 股；{change}"
                    elif sh_prev == 0:
                        chg_str = f"本期新增持仓 {sh_now:,.0f} 股"
                    else:
                        chg_str = f"持 {sh_now:,.0f} 股（较上季 **{(sh_now / sh_prev - 1) * 100:+.1f}%**，占比 {wt:.2f}%）"
                    url = client.build_human_index_url(fcik, latest_adsh)
                    out[tk].append(f"{fname} · 报告期末 {latest_period or '未披露'} · {klass} {cusip} · "
                                   f"披露 {latest_dt} · {chg_str}；逐笔买卖时间未知 [原文]({url})")
        except Exception as exc:  # noqa: BLE001
            print(f"[Spotlight-13F] {fname} error: {exc}", file=sys.stderr)
    return out


def collect_spotlight_profiles(
    client: SecClient,
    tickers: list[str],
    etf_snapshot: dict[str, dict[str, dict[str, Any]]] | None = None,
    ark_trades: list[dict[str, Any]] | None = None,
    cfg: dict[str, Any] | None = None,
    cache_13f: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Collect latest real open-market Form 4 (P/S), 90d Form 144, 90d 13D/13G, 13F-HR QoQ, and ETF snapshots."""
    client.load_company_tickers()
    f4_cutoff = (datetime.now(timezone.utc).date() - timedelta(days=180)).isoformat()
    recent_cutoff = (datetime.now(timezone.utc).date() - timedelta(days=90)).isoformat()
    code_labels = {"P": "二级市场买入", "S": "二级市场卖出"}
    passive_skip = ("VANGUARD", "BLACKROCK", "STATE STREET", "NVIDIA CORP", "MICRON TECHNOLOGY")

    norm_tickers = [t.upper().strip() for t in tickers]
    if not norm_tickers:
        return []
    f13_map = _collect_spotlight_13f(client, norm_tickers, cfg=cfg, cache_13f=cache_13f)

    profiles: list[dict[str, Any]] = []
    for tk in norm_tickers:
        cik = client.cik_for_ticker(tk)
        company_name = ""
        form4_lines: list[str] = []
        form144_lines: list[str] = []
        sc13_lines: list[str] = []
        seen_f144_spotlight: set[tuple[str, str, int]] = set()

        if cik:
            try:
                sub = client.get_submissions(cik)
                company_name = str(sub.get("name") or "")
                recent = sub.get("filings", {}).get("recent", {})
                forms = recent.get("form", [])
                dates = recent.get("filingDate", [])
                adshs = recent.get("accessionNumber", [])
                docs = recent.get("primaryDocument", [])

                f4_seen = 0
                f144_seen = 0
                sc_seen = 0
                for idx, (form, fdate, adsh, doc) in enumerate(zip(forms, dates, adshs, docs)):
                    disclosed = disclosure_time(str(fdate), _column(recent, "acceptanceDateTime", idx))
                    if f4_seen >= 2 and f144_seen >= 2 and sc_seen >= 2:
                        break
                    norm = str(form).upper().strip()
                    clean_doc = str(doc).split("/")[-1]
                    if norm == "4" and f4_seen < 2 and str(fdate) >= f4_cutoff:
                        try:
                            xml_text, url = _fetch_xml_for_hit(client, [cik], str(adsh), clean_doc)
                            txs = parse_form4_xml(xml_text, str(adsh), str(fdate), sec_url=url)
                            # Only surface real secondary-market buys/sells (skip tax withholding F, awards A, gifts G, class swaps J)
                            real_txs = [t for t in txs if t.transaction_code in ("P", "S") and not t.is_derivative]
                            if real_txs:
                                for tx in real_txs:
                                    role_cn = _translate_role(tx.owner_role)
                                    plan = "10b5-1 计划" if tx.is_10b5_1 else "未标注 10b5-1 计划"
                                    form4_lines.append(
                                        f"{code_labels[tx.transaction_code]}日 {tx.transaction_date or '未披露'}（具体时刻未披露）"
                                        f" ｜ SEC 披露 {disclosed} · {tx.owner_name}（{role_cn}）"
                                        f"{tx.shares:,.0f} 股 @ ${tx.price:,.2f}（${tx.value_usd:,.0f}），{plan} [原文]({url})"
                                    )
                                f4_seen += 1
                        except Exception:  # noqa: BLE001
                            continue
                    elif norm.startswith("144") and f144_seen < 2 and str(fdate) >= recent_cutoff:
                        try:
                            xml_text, url = _fetch_xml_for_hit(client, [cik], str(adsh), clean_doc)
                            parsed144 = parse_form144_xml(xml_text, str(adsh), str(fdate), fallback_ticker=tk, sec_url=url)
                            if parsed144:
                                dedup = (parsed144.seller_name.upper(), parsed144.approx_sale_date, int(round(parsed144.shares)))
                                if dedup in seen_f144_spotlight:
                                    continue
                                seen_f144_spotlight.add(dedup)
                                rel_cn = _translate_role(" / ".join(parsed144.relationships))
                                if parsed144.is_10b5_1:
                                    plan_str = f"10b5-1预设计划（签于 `{parsed144.plan_adoption_date}`）" if parsed144.plan_adoption_date else "10b5-1预设计划"
                                else:
                                    plan_str = "**非计划临时拟减持**"
                                val_str = f"（申报市值 `${parsed144.market_value_usd:,.0f}`）" if parsed144.market_value_usd > 0 else ""
                                form144_lines.append(
                                    f"拟售日 `{parsed144.approx_sale_date or '未披露'}`（实际成交待确认） ｜ SEC披露 `{disclosed}`：{parsed144.seller_name}（**{rel_cn}**）"
                                    f"拟卖出 `{parsed144.shares:,.0f}` 股{val_str}，{plan_str} [原文]({url})"
                                )
                                f144_seen += 1
                        except Exception:  # noqa: BLE001
                            continue
                    elif ("13D" in norm or "13G" in norm) and sc_seen < 2 and str(fdate) >= recent_cutoff:
                        try:
                            xml_text, url = _fetch_xml_for_hit(client, [cik], str(adsh), clean_doc)
                            parsed = parse_schedule_13_xml(xml_text, str(adsh), str(fdate), fallback_ticker=tk, sec_url=url)
                            if parsed:
                                who = ", ".join(parsed.reporting_persons[:2]) or f"CIK {parsed.filer_cik}"
                                if parsed.filer_cik == cik or any(k in who.upper() for k in passive_skip):
                                    continue
                                sc13_lines.append(
                                    f"SEC 披露 `{disclosed}` · 逐笔交易时间未知：[`{parsed.form_type}`] **{who}** 持股 **{parsed.percent_of_class:.2f}%**（`{parsed.shares_owned:,.0f}` 股） [原文]({url})"
                                )
                                sc_seen += 1
                        except Exception:  # noqa: BLE001
                            continue
            except Exception as exc:  # noqa: BLE001
                print(f"[Spotlight] Failed for {tk}: {exc}", file=sys.stderr)

        # Aggregate latest ARK ETF holdings & latest matching trades
        held_parts: list[str] = []
        if etf_snapshot:
            for fund, hmap in sorted(etf_snapshot.items()):
                row = hmap.get(tk)
                if row:
                    sh = float(row.get("shares") or 0.0)
                    wt = float(row.get("weight") or 0.0)
                    dt = str(row.get("date") or "")
                    held_parts.append(f"{fund} 截至 {dt or '未知'}，{wt:.2f}%(`{sh:,.0f}`股)")

        trade_parts: list[str] = []
        if ark_trades:
            for tr in ark_trades:
                if str(tr.get("ticker") or "").upper() == tk:
                    trade_parts.append(
                        f"{tr.get('date')} {tr.get('etf')} {tr.get('direction')} `{float(tr.get('shares') or 0):,.0f}` 股"
                    )

        if held_parts:
            etf_summary = "逐基金持仓：" + "；".join(held_parts)
        else:
            etf_summary = "可用 ARK 快照中未查到持仓"
        if trade_parts:
            etf_summary += f" ｜ 交易披露（具体时刻未披露）：{'；'.join(trade_parts[:3])}"

        profiles.append(
            {
                "ticker": tk,
                "company": company_name,
                "form4_latest": form4_lines,
                "form144_latest": form144_lines,
                "sc13_latest": sc13_lines,
                "f13_latest": f13_map.get(tk, []),
                "etf_summary": etf_summary,
            }
        )
    return profiles
