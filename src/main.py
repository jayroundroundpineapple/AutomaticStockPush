"""Main CLI entrypoint for AutomaticStockPush (US Smart Money + Fast/Slow Dual Channel)."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.analyzer import collect_spotlight_profiles, merge_provider_signals, run_sec_analysis  # noqa: E402
from src.etf_tracker import (  # noqa: E402
    EtfHoldingDelta,
    reconcile_ark_snapshots,
    fetch_ark_holdings_snapshot,
    fetch_ark_recent_trades,
)
from src.llm_summarizer import summarize_with_fallback  # noqa: E402
from src.delivery import (add_delivery_arguments, exclusive, preview_only, read_json, save_json)  # noqa: E402
from src.report_pipeline import market_day, process_bundle  # noqa: E402
from src.watchlist_config import record_scan  # noqa: E402
from src.providers.calendar import collect_calendar_signals  # noqa: E402
from src.providers.options_sentiment import collect_options_sentiment  # noqa: E402
from src.providers.market_radar import collect_market_radar_signals  # noqa: E402
from src.providers.price_anomaly import collect_price_anomaly_signals  # noqa: E402
from src.providers.sec_8k import collect_8k_signals  # noqa: E402
from src.providers.vix import collect_vix_signals  # noqa: E402
from src.sec_client import SecClient  # noqa: E402


CONFIG_PATH = os.path.join(ROOT_DIR, "config", "watchlist.json")
RADAR_CONFIG_PATH = os.path.join(ROOT_DIR, "config", "market_radar.json")
MACRO_EVENTS_PATH = os.path.join(ROOT_DIR, "config", "macro_events.json")
LOCAL_CONFIG_PATH = os.path.join(ROOT_DIR, "config.local.json")
STATE_DIR = os.path.join(ROOT_DIR, "state")
REPORTS_DIR = os.path.join(ROOT_DIR, "reports")

SEEN_PATH = os.path.join(STATE_DIR, "seen_accessions.json")
HIST_13DG_PATH = os.path.join(STATE_DIR, "sec_13dg_history.json")
CACHE_13F_PATH = os.path.join(STATE_DIR, "sec_13f_cache.json")
VIX_STATE_PATH = os.path.join(STATE_DIR, "vix_state.json")
ETF_PREV_PATH = os.path.join(STATE_DIR, "etf_holdings_prev.json")
RADAR_STATE_PATH = os.path.join(STATE_DIR, "market_radar_state.json")
RADAR_SNAPSHOT_PATH = os.path.join(STATE_DIR, "market_radar.json")

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SEC Smart Money & Active ETF Monitor")
    ap.add_argument("--mode", choices=["daily", "intraday"], default="daily")
    ap.add_argument("--lookback-days", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true", help="Do not send notifications")
    ap.add_argument("--no-save-state", action="store_true", help="Do not overwrite state files")
    ap.add_argument("--no-llm", action="store_true", help="Force deterministic Markdown template")
    ap.add_argument("--ignore-seen", action="store_true", help="Rescan filings ignoring seen_accessions cache")
    add_delivery_arguments(ap)
    args = ap.parse_args(argv)
    if args.lookback_days is not None and not 1 <= args.lookback_days <= 90:
        ap.error("--lookback-days 必须在 1 到 90 之间")
    with exclusive(os.path.join(STATE_DIR, "us-scan")):
        return scan(args)


def scan(args) -> int:
    preview = preview_only(args)

    cfg = read_json(CONFIG_PATH, None)
    if not cfg or "watchlist" not in cfg:
        raise ValueError("缺少美股自选配置")
    user_agent = os.environ.get("SEC_USER_AGENT") or cfg.get("sec_user_agent", "")
    client = SecClient(user_agent=user_agent)

    seen_list: list[str] = read_json(SEEN_PATH, [])
    migrated = os.path.join(STATE_DIR, "us_ledger_initialized.json")
    backfill = args.mode == "daily" and not os.path.exists(migrated)
    seen_set = set() if args.ignore_seen or backfill else set(seen_list)
    hist_13dg: dict[str, dict[str, Any]] = read_json(HIST_13DG_PATH, {})
    cache_13f: dict[str, Any] = read_json(CACHE_13F_PATH, {})
    vix_state: dict[str, Any] = read_json(VIX_STATE_PATH, {})
    radar_cfg: dict[str, Any] = read_json(RADAR_CONFIG_PATH, {})
    radar_state: dict[str, Any] = read_json(RADAR_STATE_PATH, {})
    radar_prev_snapshot: dict[str, Any] = read_json(RADAR_SNAPSHOT_PATH, {})
    if radar_cfg:
        cfg["market_radar"] = radar_cfg
    etf_prev_blob: dict[str, Any] = read_json(ETF_PREV_PATH, {})
    etf_prev_snap = etf_prev_blob.get("holdings", {})
    etf_prev_date = str(etf_prev_blob.get("date") or "")

    lookback = args.lookback_days if args.lookback_days is not None else (1 if args.mode == "intraday" else 2)

    etf_deltas: list[EtfHoldingDelta] = []
    ark_trades: list[dict[str, Any]] = []
    quote_coverage = {}
    coverage = []
    curr_etf_date = etf_prev_date
    curr_etf_snap = etf_prev_snap

    if args.mode == "daily":
        funds = cfg.get("active_etfs_ark", [])
        if funds:
            _, fetched_snap = fetch_ark_holdings_snapshot(funds)
            curr_etf_snap, etf_deltas, coverage = reconcile_ark_snapshots(etf_prev_snap, fetched_snap, funds)
            curr_etf_date = max((str(row["date"]) for fund in curr_etf_snap.values()
                                 for row in fund.values() if row.get("date")), default=etf_prev_date)
            ark_trades = fetch_ark_recent_trades(funds, coverage)

    cluster_path = os.path.join(STATE_DIR, "us_cluster.json")
    clusters = read_json(cluster_path, {})
    bundle, updated_seen, updated_13dg = run_sec_analysis(
        client=client,
        cfg=cfg,
        seen_accessions=seen_set,
        history_13dg=hist_13dg,
        etf_deltas=etf_deltas,
        ark_trades=ark_trades,
        days_back=lookback,
        mode=args.mode,
        cluster_state=clusters,
    )

    bundle.coverage_notes.extend(coverage)

    # Pluggable Phase 1 providers: SEC Form 8-K (real-time Atom Feed) & VIX fear index
    f8k_signals, f8k_seen = collect_8k_signals(
        client=client,
        cfg=cfg,
        seen_accessions=updated_seen,
        days_back=lookback,
        mode=args.mode,
        coverage_notes=bundle.coverage_notes,
    )
    updated_seen |= f8k_seen
    merge_provider_signals(bundle, f8k_signals)

    vix_signals, vix_snapshot, updated_vix_state = collect_vix_signals(cfg=cfg, prev_state=vix_state)
    if vix_snapshot.get("coverage"):
        bundle.coverage_notes.append(vix_snapshot["coverage"])
    elif not vix_snapshot and cfg.get("vix_config", {}).get("enabled", True):
        bundle.coverage_notes.append("VIX 未取得有效收盘序列")
    bundle.vix_snapshot = vix_snapshot
    merge_provider_signals(bundle, vix_signals)

    if args.mode == "intraday":
        core_tickers = list(cfg.get("watchlist", {}).get("core_tickers", []))
        price_signals = collect_price_anomaly_signals("us", core_tickers, cfg=cfg, coverage=quote_coverage)
        merge_provider_signals(bundle, price_signals)

    # Threshold radar: NVDA / tech basket / QQQ / VOO / SMH + ANT (Anthropic via ARK holdings).
    # Daily digest reports the latest completed US session; intraday only fires during live trading.
    radar_signals, radar_snapshot, radar_state = collect_market_radar_signals(
        radar_cfg,
        prev_state=radar_state,
        etf_snapshot=curr_etf_snap if args.mode == "daily" else None,
        etf_deltas=etf_deltas if args.mode == "daily" else None,
        allow_closed=args.mode == "daily",
        prev_snapshot=radar_prev_snapshot,
    )
    if radar_signals:
        if any(sig.source == "ANT_RADAR" for sig in radar_signals):
            # The dedicated ANT threshold alert replaces the generic ARK consensus card.
            for attr in ("watchlist_signals", "non_watchlist_consensus", "opportunity_signals", "risk_signals"):
                setattr(bundle, attr, [s for s in getattr(bundle, attr)
                                       if not (s.ticker == "ANT" and s.source in {"ETF_DIFF", "ETF_CONSENSUS"})])
        merge_provider_signals(bundle, radar_signals)
    if radar_snapshot.get("coverage_notes"):
        bundle.coverage_notes.extend(str(n) for n in radar_snapshot["coverage_notes"])

    if args.mode == "daily":
        cal_signals, upcoming_events = collect_calendar_signals(
            cfg=cfg,
            macro_events_path=MACRO_EVENTS_PATH,
            coverage_notes=bundle.coverage_notes,
            local_config_path=LOCAL_CONFIG_PATH,
        )
        bundle.upcoming_events = upcoming_events
        merge_provider_signals(bundle, cal_signals)

        opt_signals, opt_snap = collect_options_sentiment(cfg=cfg)
        if opt_snap.get("coverage"):
            bundle.coverage_notes.append(opt_snap["coverage"])
        elif not opt_snap and cfg.get("options_sentiment_config", {}).get("enabled", True):
            bundle.coverage_notes.append("Put/Call 未取得有效背景数据")
        bundle.options_sentiment = opt_snap
        merge_provider_signals(bundle, opt_signals)
        spotlight_tickers = cfg.get("watchlist", {}).get("spotlight_tickers", [])
        bundle.spotlight_profiles = collect_spotlight_profiles(
            client=client,
            tickers=spotlight_tickers,
            etf_snapshot=curr_etf_snap,
            ark_trades=ark_trades,
            cfg=cfg,
            cache_13f=cache_13f,
        )

    queue = process_bundle("us", args.mode, cfg, bundle, STATE_DIR, REPORTS_DIR,
                           LOCAL_CONFIG_PATH, summarize_with_fallback,
                           preview=preview, enable_llm=not args.no_llm and not preview,
                           replay=args.ignore_seen)
    if preview:
        return 0
    merged_seen = seen_list + sorted(updated_seen.difference(seen_list))
    save_json(SEEN_PATH, merged_seen[-10000:])
    save_json(HIST_13DG_PATH, updated_13dg)
    save_json(VIX_STATE_PATH, updated_vix_state)
    save_json(RADAR_STATE_PATH, radar_state)
    save_json(RADAR_SNAPSHOT_PATH, radar_snapshot)
    save_json(cluster_path, clusters)
    if args.mode == "daily":
        save_json(CACHE_13F_PATH, cache_13f)
        if curr_etf_snap:
            prev_same = etf_prev_blob.get("previous_holdings", {})
            prior_snap = etf_prev_snap if (etf_prev_snap and curr_etf_date > etf_prev_date) else prev_same
            prior_date = etf_prev_date if (etf_prev_snap and curr_etf_date > etf_prev_date) else str(etf_prev_blob.get("previous_date") or "")
            save_json(
                ETF_PREV_PATH,
                {
                    "date": curr_etf_date,
                    "holdings": curr_etf_snap,
                    "previous_date": prior_date,
                    "previous_holdings": prior_snap,
                },
            )
    if backfill:
        save_json(migrated, {"first_daily": market_day("us")})
    record_scan(ROOT_DIR, "us", cfg, mode=args.mode, quotes=quote_coverage, notes=bundle.coverage_notes)
    return 0 if args.prepare_only else queue.drain()


if __name__ == "__main__":
    sys.exit(main())
