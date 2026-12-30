"""Independent CLI entrypoint for China A-share Smart Money Monitor (separated from US pipeline)."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.analyzer import merge_provider_signals  # noqa: E402
from src.cn_analyzer import run_cn_analysis  # noqa: E402
from src.cn_client import CnMarketClient  # noqa: E402
from src.cn_summarizer import summarize_cn_with_fallback  # noqa: E402
from src.providers.price_anomaly import collect_price_anomaly_signals  # noqa: E402
from src.delivery import (add_delivery_arguments, exclusive, preview_only, read_json, save_json)  # noqa: E402
from src.report_pipeline import market_day, process_bundle  # noqa: E402
from src.watchlist_config import record_scan  # noqa: E402


CN_CONFIG_PATH = os.path.join(ROOT_DIR, "config", "cn_watchlist.json")
LOCAL_CONFIG_PATH = os.path.join(ROOT_DIR, "config.local.json")
STATE_DIR = os.path.join(ROOT_DIR, "state")
REPORTS_DIR = os.path.join(ROOT_DIR, "reports")

CN_SEEN_PATH = os.path.join(STATE_DIR, "cn_seen_events.json")
CN_ETF_PREV_PATH = os.path.join(STATE_DIR, "cn_etf_shares_prev.json")

def retained_keys(previous, updated):
    ordered = previous + sorted(updated.difference(previous))
    cursor = max((key for key in ordered if key.startswith("notice_cursor:")), default="")
    feeds = {}
    events = []
    old_head = ""
    for key in ordered:
        if key.startswith("watermark:feed:"):
            source, day = key.rsplit(":", 1)
            feeds[source] = max(day, feeds.get(source, ""))
        elif key.startswith("watermark:notice:"):
            old_head = max(old_head, key)
        elif not key.startswith("notice_cursor:"):
            events.append(key)
    state = events[-10000:] + [f"{name}:{day}" for name, day in sorted(feeds.items())]
    if cursor or old_head:
        state.append(cursor or old_head)
    return state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="China A-Share Smart Money Monitor (Independent Channel)")
    ap.add_argument("--mode", choices=["daily", "intraday"], default="daily")
    ap.add_argument("--dry-run", action="store_true", help="Do not send notifications")
    ap.add_argument("--no-save-state", action="store_true", help="Do not overwrite state files")
    ap.add_argument("--no-llm", action="store_true", help="Force deterministic Markdown template")
    ap.add_argument("--require-ai", action="store_true", help="只接受包含有效模型解读的日报，无法生成时停止投递")
    ap.add_argument("--ignore-seen", action="store_true", help="Rescan ignoring cn_seen_events cache")
    add_delivery_arguments(ap)
    args = ap.parse_args(argv)
    if args.require_ai and (args.no_llm or args.mode != "daily"):
        ap.error("--require-ai 仅适用于启用模型的日报")
    with exclusive(os.path.join(STATE_DIR, "cn-scan")):
        return scan(args)


def scan(args) -> int:
    preview = preview_only(args)

    cfg = read_json(CN_CONFIG_PATH, None)
    if not cfg or "watchlist" not in cfg:
        raise ValueError("缺少 A 股自选配置")
    client = CnMarketClient(endpoints=cfg.get("endpoints"))

    seen_list: list[str] = read_json(CN_SEEN_PATH, [])
    migrated = os.path.join(STATE_DIR, "cn_ledger_initialized.json")
    backfill = args.mode == "daily" and not os.path.exists(migrated)
    seen_set = set() if args.ignore_seen or backfill else set(seen_list)
    prev_etf_blob: dict[str, Any] = read_json(CN_ETF_PREV_PATH, {})
    prev_etf_snap = prev_etf_blob.get("holdings", {})

    bundle, updated_seen, curr_etf_snap = run_cn_analysis(
        client=client,
        cfg=cfg,
        seen_events=seen_set,
        prev_etf_snap=prev_etf_snap,
        mode=args.mode,
    )
    quote_coverage = {}
    cn_codes = [str(s.get("code") or "").strip() for s in cfg.get("watchlist", {}).get("core_stocks", []) if s.get("code")]
    if args.mode == "intraday":
        price_signals = collect_price_anomaly_signals("cn", cn_codes, cfg=cfg, coverage=quote_coverage)
        merge_provider_signals(bundle, price_signals)
    elif cn_codes:
        # 日报是收盘后的复盘，允许把当日收盘价异动并入正文，文案为「收盘异动」而非「盘中急跌」
        closed_signals = collect_price_anomaly_signals("cn", cn_codes, cfg=cfg, coverage=quote_coverage, allow_closed=True)
        merge_provider_signals(bundle, closed_signals)

    queue = process_bundle("cn", args.mode, cfg, bundle, STATE_DIR, REPORTS_DIR,
                           LOCAL_CONFIG_PATH, summarize_cn_with_fallback,
                           preview=preview, enable_llm=not args.no_llm and (not preview or args.require_ai),
                           replay=args.ignore_seen, require_ai=args.require_ai)
    if preview:
        return 0
    save_json(CN_SEEN_PATH, retained_keys(seen_list, updated_seen))
    if args.mode == "daily" and curr_etf_snap:
        save_json(CN_ETF_PREV_PATH, {"date": market_day("cn"), "holdings": curr_etf_snap})
    if backfill:
        save_json(migrated, {"first_daily": market_day("cn")})
    record_scan(ROOT_DIR, "cn", cfg, mode=args.mode, quotes=quote_coverage, sources=bundle.coverage)
    return 0 if args.prepare_only else queue.drain()


if __name__ == "__main__":
    sys.exit(main())
