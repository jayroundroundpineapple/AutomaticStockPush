"""Independent CLI entrypoint for China A-share Smart Money Monitor (separated from US pipeline)."""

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

from src.cn_analyzer import run_cn_analysis  # noqa: E402
from src.cn_client import CnMarketClient  # noqa: E402
from src.cn_summarizer import render_cn_fast_alert_markdown, summarize_cn_with_fallback  # noqa: E402
from src.notifier import dispatch_daily_report, dispatch_fast_alert  # noqa: E402


CN_CONFIG_PATH = os.path.join(ROOT_DIR, "config", "cn_watchlist.json")
LOCAL_CONFIG_PATH = os.path.join(ROOT_DIR, "config.local.json")
STATE_DIR = os.path.join(ROOT_DIR, "state")
REPORTS_DIR = os.path.join(ROOT_DIR, "reports")

CN_SEEN_PATH = os.path.join(STATE_DIR, "cn_seen_events.json")
CN_ETF_PREV_PATH = os.path.join(STATE_DIR, "cn_etf_shares_prev.json")
CN_LATEST_REPORT_PATH = os.path.join(REPORTS_DIR, "cn_latest.md")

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
    ap = argparse.ArgumentParser(description="China A-Share Smart Money Monitor (Independent Channel)")
    ap.add_argument("--mode", choices=["daily", "intraday"], default="daily")
    ap.add_argument("--dry-run", action="store_true", help="Do not send notifications")
    ap.add_argument("--no-save-state", action="store_true", help="Do not overwrite state files")
    ap.add_argument("--no-llm", action="store_true", help="Force deterministic Markdown template")
    ap.add_argument("--ignore-seen", action="store_true", help="Rescan ignoring cn_seen_events cache")
    args = ap.parse_args(argv)

    cfg = _load_json(CN_CONFIG_PATH, {})
    client = CnMarketClient(endpoints=cfg.get("endpoints"))

    seen_list: list[str] = _load_json(CN_SEEN_PATH, [])
    seen_set = set() if args.ignore_seen else set(seen_list)
    prev_etf_blob: dict[str, Any] = _load_json(CN_ETF_PREV_PATH, {})
    prev_etf_snap = prev_etf_blob.get("holdings", {})

    bundle, updated_seen, curr_etf_snap = run_cn_analysis(
        client=client,
        cfg=cfg,
        seen_events=seen_set,
        prev_etf_snap=prev_etf_snap,
        mode=args.mode,
    )

    fast_cfg = cfg.get("fast_channel", {})
    fast_min_score = int(fast_cfg.get("min_score", 85))
    skip_llm_intraday = bool(fast_cfg.get("skip_llm_in_intraday", True))

    if args.mode == "intraday":
        has_p0 = bool(
            [s for s in bundle.watchlist_signals if s.score >= 70]
            or [s for s in bundle.non_watchlist_consensus if s.score >= fast_min_score]
            or [s for s in bundle.risk_signals if s.score >= fast_min_score]
            or [s for s in bundle.opportunity_signals if s.score >= fast_min_score]
        )
        if not has_p0:
            print("[CN-Main] Intraday scan finished: no high-priority A-share P0 signals, skipping alert.")
            if not args.no_save_state:
                merged_seen = seen_list + [a for a in updated_seen if a not in seen_set]
                _save_json(CN_SEEN_PATH, merged_seen[-3000:])
            return 0

    if args.mode == "intraday" and (skip_llm_intraday or args.no_llm):
        markdown_body = render_cn_fast_alert_markdown(bundle, min_score=fast_min_score)
        engine_used = "fast_channel"
    else:
        markdown_body, engine_used = summarize_cn_with_fallback(
            bundle,
            mode=args.mode,
            enable_llm=not args.no_llm,
        )
    print(f"[CN-Main] Report generated via [{engine_used}], stats={bundle.stats}")

    os.makedirs(REPORTS_DIR, exist_ok=True)
    with open(CN_LATEST_REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(markdown_body + "\n")

    if not args.no_save_state:
        merged_seen = seen_list + [a for a in updated_seen if a not in seen_set]
        _save_json(CN_SEEN_PATH, merged_seen[-3000:])
        if args.mode == "daily" and curr_etf_snap:
            _save_json(CN_ETF_PREV_PATH, {"date": datetime.now(CST).strftime("%Y-%m-%d"), "holdings": curr_etf_snap})

    today_cn = datetime.now(CST).strftime("%m-%d")
    if args.mode == "intraday":
        title = f"⚡ {today_cn} A股聪明钱异动快讯"
        dispatch_fast_alert(
            title=title,
            fast_markdown=markdown_body,
            local_config_path=LOCAL_CONFIG_PATH,
            dry_run=args.dry_run,
        )
    else:
        title = f"📊 {today_cn} A股聪明钱每日汇总"
        dispatch_daily_report(
            title=title,
            markdown_content=markdown_body,
            local_config_path=LOCAL_CONFIG_PATH,
            dry_run=args.dry_run,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
