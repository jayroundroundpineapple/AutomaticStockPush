"""Main CLI entrypoint for AutomaticStockPush (US Smart Money + Fast/Slow Dual Channel)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.analyzer import collect_spotlight_profiles, merge_provider_signals, run_sec_analysis  # noqa: E402
from src.etf_tracker import (  # noqa: E402
    EtfHoldingDelta,
    diff_etf_snapshots,
    fetch_ark_holdings_snapshot,
    fetch_ark_recent_trades,
)
from src.llm_summarizer import render_fast_alert_markdown, summarize_with_fallback  # noqa: E402
from src.notifier import dispatch_daily_report, dispatch_fast_alert  # noqa: E402
from src.providers.calendar import collect_calendar_signals  # noqa: E402
from src.providers.options_sentiment import collect_options_sentiment  # noqa: E402
from src.providers.sec_8k import collect_8k_signals  # noqa: E402
from src.providers.vix import collect_vix_signals  # noqa: E402
from src.sec_client import SecClient  # noqa: E402


CONFIG_PATH = os.path.join(ROOT_DIR, "config", "watchlist.json")
MACRO_EVENTS_PATH = os.path.join(ROOT_DIR, "config", "macro_events.json")
LOCAL_CONFIG_PATH = os.path.join(ROOT_DIR, "config.local.json")
STATE_DIR = os.path.join(ROOT_DIR, "state")
REPORTS_DIR = os.path.join(ROOT_DIR, "reports")

SEEN_PATH = os.path.join(STATE_DIR, "seen_accessions.json")
HIST_13DG_PATH = os.path.join(STATE_DIR, "sec_13dg_history.json")
CACHE_13F_PATH = os.path.join(STATE_DIR, "sec_13f_cache.json")
VIX_STATE_PATH = os.path.join(STATE_DIR, "vix_state.json")
ETF_PREV_PATH = os.path.join(STATE_DIR, "etf_holdings_prev.json")
LATEST_REPORT_PATH = os.path.join(REPORTS_DIR, "latest.md")

CST = timezone(timedelta(hours=8))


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
        json.dump(data, f, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SEC Smart Money & Active ETF Monitor")
    ap.add_argument("--mode", choices=["daily", "intraday"], default="daily")
    ap.add_argument("--lookback-days", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true", help="Do not send notifications")
    ap.add_argument("--no-save-state", action="store_true", help="Do not overwrite state files")
    ap.add_argument("--no-llm", action="store_true", help="Force deterministic Markdown template")
    ap.add_argument("--ignore-seen", action="store_true", help="Rescan filings ignoring seen_accessions cache")
    args = ap.parse_args(argv)

    cfg = _load_json(CONFIG_PATH, {})
    user_agent = os.environ.get("SEC_USER_AGENT") or cfg.get("sec_user_agent", "")
    client = SecClient(user_agent=user_agent)

    seen_list: list[str] = _load_json(SEEN_PATH, [])
    seen_set = set() if args.ignore_seen else set(seen_list)
    hist_13dg: dict[str, dict[str, Any]] = _load_json(HIST_13DG_PATH, {})
    cache_13f: dict[str, Any] = _load_json(CACHE_13F_PATH, {})
    vix_state: dict[str, Any] = _load_json(VIX_STATE_PATH, {})
    etf_prev_blob: dict[str, Any] = _load_json(ETF_PREV_PATH, {})
    etf_prev_snap = etf_prev_blob.get("holdings", {})
    etf_prev_date = str(etf_prev_blob.get("date") or "")

    lookback = args.lookback_days if args.lookback_days is not None else (1 if args.mode == "intraday" else 2)

    etf_deltas: list[EtfHoldingDelta] = []
    ark_trades: list[dict[str, Any]] = []
    curr_etf_date = etf_prev_date
    curr_etf_snap = etf_prev_snap

    if args.mode == "daily":
        funds = cfg.get("active_etfs_ark", [])
        if funds:
            curr_etf_date, fetched_snap = fetch_ark_holdings_snapshot(funds)
            if fetched_snap:
                if etf_prev_snap and curr_etf_date != etf_prev_date:
                    etf_deltas = diff_etf_snapshots(etf_prev_snap, fetched_snap, fallback_date=curr_etf_date)
                curr_etf_snap = fetched_snap
            ark_trades = fetch_ark_recent_trades(funds)

    bundle, updated_seen, updated_13dg = run_sec_analysis(
        client=client,
        cfg=cfg,
        seen_accessions=seen_set,
        history_13dg=hist_13dg,
        etf_deltas=etf_deltas,
        ark_trades=ark_trades,
        days_back=lookback,
        mode=args.mode,
    )

    # Pluggable Phase 1 providers: SEC Form 8-K (real-time Atom Feed) & VIX fear index
    f8k_signals, f8k_seen = collect_8k_signals(
        client=client,
        cfg=cfg,
        seen_accessions=updated_seen,
        days_back=lookback,
        mode=args.mode,
    )
    updated_seen |= f8k_seen
    merge_provider_signals(bundle, f8k_signals)

    vix_signals, vix_snapshot, updated_vix_state = collect_vix_signals(cfg=cfg, prev_state=vix_state)
    bundle.vix_snapshot = vix_snapshot
    merge_provider_signals(bundle, vix_signals)

    if args.mode == "daily":
        cal_signals, upcoming_events = collect_calendar_signals(
            cfg=cfg,
            macro_events_path=MACRO_EVENTS_PATH,
            local_config_path=LOCAL_CONFIG_PATH,
        )
        bundle.upcoming_events = upcoming_events
        merge_provider_signals(bundle, cal_signals)

        opt_signals, opt_snap = collect_options_sentiment(cfg=cfg)
        bundle.options_sentiment = opt_snap
        merge_provider_signals(bundle, opt_signals)
        spotlight_tickers = cfg.get("watchlist", {}).get("spotlight_tickers", ["NVDA", "MU", "SPCX"])
        bundle.spotlight_profiles = collect_spotlight_profiles(
            client=client,
            tickers=spotlight_tickers,
            etf_snapshot=curr_etf_snap,
            ark_trades=ark_trades,
            cfg=cfg,
            cache_13f=cache_13f,
        )

    fast_cfg = cfg.get("fast_channel", {})
    fast_min_score = int(fast_cfg.get("min_score", 85))
    skip_llm_intraday = bool(fast_cfg.get("skip_llm_in_intraday", True))

    if args.mode == "intraday":
        has_p0 = bool(
            [s for s in bundle.watchlist_signals if s.score >= 70]
            or [s for s in bundle.non_watchlist_consensus if s.score >= fast_min_score]
            or [s for s in bundle.opportunity_signals if s.source in ("SC13D", "FORM8K") and s.score >= fast_min_score]
            or [s for s in bundle.risk_signals if s.score >= fast_min_score]
        )
        if not has_p0:
            print("[Main] Intraday scan finished: no high-priority P0 signals, skipping alert.")
            if not args.no_save_state:
                merged_seen = seen_list + [a for a in updated_seen if a not in seen_set]
                _save_json(SEEN_PATH, merged_seen[-3000:])
                _save_json(HIST_13DG_PATH, updated_13dg)
                _save_json(VIX_STATE_PATH, updated_vix_state)
            return 0

    if args.mode == "intraday" and (skip_llm_intraday or args.no_llm):
        markdown_body = render_fast_alert_markdown(bundle, min_score=fast_min_score)
        engine_used = "fast_channel"
    else:
        markdown_body, engine_used = summarize_with_fallback(
            bundle,
            mode=args.mode,
            enable_llm=not args.no_llm,
        )
    print(f"[Main] Report generated via [{engine_used}], stats={bundle.stats}")

    os.makedirs(REPORTS_DIR, exist_ok=True)
    with open(LATEST_REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(markdown_body + "\n")

    if not args.no_save_state:
        merged_seen = seen_list + [a for a in updated_seen if a not in seen_set]
        _save_json(SEEN_PATH, merged_seen[-3000:])
        _save_json(HIST_13DG_PATH, updated_13dg)
        _save_json(VIX_STATE_PATH, updated_vix_state)
        if args.mode == "daily":
            _save_json(CACHE_13F_PATH, cache_13f)
            if curr_etf_snap:
                _save_json(ETF_PREV_PATH, {"date": curr_etf_date, "holdings": curr_etf_snap})

    today_cn = datetime.now(CST).strftime("%m-%d")
    if args.mode == "intraday":
        title = f"⚡ {today_cn} 美股聪明钱异动快讯"
        dispatch_fast_alert(
            title=title,
            fast_markdown=markdown_body,
            local_config_path=LOCAL_CONFIG_PATH,
            dry_run=args.dry_run,
        )
    else:
        title = f"📊 {today_cn} 美股聪明钱每日汇总"
        dispatch_daily_report(
            title=title,
            markdown_content=markdown_body,
            local_config_path=LOCAL_CONFIG_PATH,
            dry_run=args.dry_run,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
