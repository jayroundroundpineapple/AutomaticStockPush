"""Unified primary/fallback SaaS runner shared by cloud server (primary) and GitHub Actions sentinel (fallback)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.analyzer import AnalysisBundle, SmartSignal, collect_spotlight_profiles, merge_provider_signals, run_sec_analysis  # noqa: E402
from src.cn_analyzer import CnAnalysisBundle, run_cn_analysis  # noqa: E402
from src.cn_client import CnMarketClient  # noqa: E402
from src.cn_summarizer import summarize_cn_with_fallback  # noqa: E402
from src.dca_monitor import evaluate_dca_report  # noqa: E402
from src.etf_tracker import _fund_date, fetch_ark_holdings_snapshot, fetch_ark_recent_trades, reconcile_ark_snapshots  # noqa: E402
from src.llm_summarizer import render_fast_alert_markdown, summarize_with_fallback  # noqa: E402
from src.notifier import send_webhook  # noqa: E402
from src.providers.calendar import collect_calendar_signals  # noqa: E402
from src.providers.options_sentiment import collect_options_sentiment  # noqa: E402
from src.providers.policy_wire import run_policy_cycle  # noqa: E402
from src.providers.price_anomaly import US_EASTERN, collect_price_anomaly_signals, market_is_open  # noqa: E402
from src.providers.sec_8k import collect_8k_signals  # noqa: E402
from src.providers.vix import collect_vix_signals  # noqa: E402
from src.providers.volatility import collect_vix_vxn_snapshots  # noqa: E402
from src.saas.dispatcher import dispatch_to_subscribers, merge_config_with_subscribers  # noqa: E402
from src.saas.store import SqliteSaasStore, SupabaseSaasStore, _parse_iso, _utc_now, load_local_env, open_saas_store  # noqa: E402
from src.sec_client import SecClient  # noqa: E402

CST = timezone(timedelta(hours=8))


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _active_intraday_window_start(market: str, ref_now: datetime) -> datetime | None:
    """Return current session's opening timestamp in UTC if market's daemon is active right now, else None."""
    mkt = str(market or "").strip().lower()
    if mkt == "cn":
        cst = ref_now.astimezone(CST)
        if cst.weekday() >= 5:
            return None
        mins = cst.hour * 60 + cst.minute
        if 9 * 60 + 30 <= mins <= 11 * 60 + 30:
            return cst.replace(hour=9, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
        if 13 * 60 <= mins <= 15 * 60:
            return cst.replace(hour=13, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        return None
    if mkt == "us":
        et = ref_now.astimezone(US_EASTERN)
        if et.weekday() >= 5:
            return None
        mins = et.hour * 60 + et.minute
        if 9 * 60 + 30 <= mins <= 16 * 60:
            return et.replace(hour=9, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
        return None
    if mkt == "policy":
        cst = ref_now.astimezone(CST)
        if cst.weekday() >= 5:
            return None
        mins = cst.hour * 60 + cst.minute
        if 9 * 60 <= mins <= 15 * 60 + 30:
            return cst.replace(hour=9, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        return None
    return None


def should_fallback_takeover(
    store: SqliteSaasStore | SupabaseSaasStore,
    market: str,
    mode: str,
    batch_id: str,
    stale_minutes: int = 45,
    now: datetime | None = None,
    runner_role: str = "fallback",
) -> tuple[str, str]:
    """Decide sentinel action: returns (action, reason) where action in {'run', 'skip', 'alert_only'}."""
    ref_now = _utc_now(now)
    if mode in {"daily", "weekly"} and runner_role:
        self_hb = store.get_heartbeat(runner_role, market)
        if self_hb is not None and str(self_hb.get("batch_id") or "") == batch_id and str(self_hb.get("status") or "") == "ok":
            return "skip", f"兜底节点（{runner_role}）已完成批次 {batch_id}，哨兵静默跳过"

    hb = store.get_heartbeat("primary", market)
    if hb is None:
        # No primary server deployed yet -> serverless mode, Actions runs directly
        return "run", "未检测到主服务器心跳（无服务器过渡模式），由 Actions 直接执行分发"

    if mode in {"daily", "weekly"}:
        if str(hb.get("batch_id") or "") == batch_id and str(hb.get("status") or "") == "ok":
            return "skip", f"主服务器已完成批次 {batch_id}，哨兵静默跳过"
        return "run", f"主服务器未完成当日批次 {batch_id}（最近心跳: {hb.get('batch_id')} @ {hb.get('updated_at')}），哨兵接管补发"

    # Intraday mode with an active primary server: never race-send from Actions; only alert ops if stale
    updated_raw = str(hb.get("updated_at") or "")
    try:
        age = ref_now - _parse_iso(updated_raw)
    except ValueError:
        return "alert_only", f"主服务器心跳时间异常（{updated_raw}），请检查服务器进程"

    if age <= timedelta(minutes=stale_minutes):
        return "skip", f"主服务器盘中心跳正常（{int(age.total_seconds() // 60)} 分钟前更新）"

    window_start = _active_intraday_window_start(market, ref_now)
    if window_start is None:
        return "skip", "当前非交易时段，主节点静默休眠，哨兵跳过不告警"
    if ref_now - window_start <= timedelta(minutes=stale_minutes):
        return "skip", f"刚进入交易时段（<{stale_minutes} 分钟），等待主服务器首轮心跳"

    mins = int(age.total_seconds() // 60)
    return "alert_only", f"主服务器已连续 {mins} 分钟无心跳（阈值 {stale_minutes} 分钟），请登录检查"


def _notify_ops(title: str, body: str, dry_run: bool = False) -> bool:
    ops_url = os.getenv("OPS_ALERT_WEBHOOK", "").strip() or os.getenv("FAST_WEBHOOK_URL", "").strip()
    if not ops_url:
        print(f"[SaaS-Ops] {title}: {body}", file=sys.stderr)
        return False
    return send_webhook(title, body, ops_url, dry_run=dry_run)


def _title_from_body(body: str, fallback: str) -> str:
    """Use the leading v1 H1 headline when rendered so title + body conclusion match verbatim."""
    for ln in (body or "").lstrip().splitlines():
        s = ln.strip()
        if s.startswith("# "):
            return s[2:].strip()
        if s:
            break
    return fallback


def _collect_market_payload(
    market: str,
    mode: str,
    store: SqliteSaasStore | SupabaseSaasStore,
    lookback_days: int = 2,
    enable_llm: bool = True,
    price_only: bool = False,
    notice_pages: int | None = None,
    save_state: bool = True,
    cn_seen_state: set[str] | None = None,
) -> tuple[str, list[SmartSignal], str, bool, dict[str, Any] | None, str]:
    """Run one single shared market scan covering default pool + union of all active subscribers.

    Returns (title, signals, public_body, should_dispatch, dca_payload, alt_body).

    `alt_body` is the AI-enhanced CN digest; only users with `ai_analysis_enabled` receive it.
    Note: SaaS always scans with an empty seen-set and relies on DB atomic delivery_logs locks
    for exact-once per-user idempotency, avoiding cross-interference with single-user Git state.
    """
    today_cn = datetime.now(CST).strftime("%m-%d")

    if market == "us":
        base_cfg = _load_json(ROOT_DIR / "config" / "watchlist.json", {})
        cfg = merge_config_with_subscribers(base_cfg, store, "us")
        if mode == "intraday" and price_only:
            urgent_us = sorted(
                {
                    str(w.get("symbol") or "").strip().upper()
                    for u in store.list_active_users()
                    for w in u.watchlists
                    if w.get("market") == "us" and int(w.get("urgent") or 0) == 1
                }
            )
            bundle = AnalysisBundle(
                generated_at=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
                lookback_window=datetime.now(CST).strftime("%Y-%m-%d"),
            )
            if urgent_us:
                merge_provider_signals(bundle, collect_price_anomaly_signals("us", urgent_us, cfg=cfg))
            body = render_fast_alert_markdown(bundle, min_score=int(cfg.get("fast_channel", {}).get("min_score", 85)))
            title = f"⚡ {today_cn} 美股聪明钱异动快讯"
            all_sigs = list(bundle.watchlist_signals)
            return title, all_sigs, body, bool(all_sigs), None, ""
        ua = os.getenv("SEC_USER_AGENT") or cfg.get("sec_user_agent", "AutomaticStockPush contact@automaticstockpush.org")
        client = SecClient(user_agent=ua)
        etf_deltas = []
        ark_trades = []
        curr_etf_snap: dict[str, Any] = {}
        coverage: list[str] = []
        alt_body = ""
        if mode == "daily":
            funds = cfg.get("active_etfs_ark", [])
            prev_blob = _load_json(ROOT_DIR / "state" / "etf_holdings_prev.json", {})
            prev_snap = prev_blob.get("holdings", {})
            prior_snap = prev_blob.get("previous_holdings", {})
            if funds:
                _, fetched = fetch_ark_holdings_snapshot(funds)
                effective_prev: dict[str, Any] = {}
                for fund in funds:
                    p_fund = prev_snap.get(fund, {})
                    f_fund = fetched.get(fund, {})
                    if p_fund and f_fund and _fund_date(p_fund) == _fund_date(f_fund) and prior_snap.get(fund):
                        effective_prev[fund] = prior_snap[fund]
                    elif p_fund:
                        effective_prev[fund] = p_fund
                curr_etf_snap, etf_deltas, coverage = reconcile_ark_snapshots(effective_prev, fetched, funds)
                ark_trades = fetch_ark_recent_trades(funds, coverage)

        hist_13dg = _load_json(ROOT_DIR / "state" / "sec_13dg_history.json", {})
        cluster_path = ROOT_DIR / "state" / "saas_us_cluster.json"
        cluster_state = _load_json(cluster_path, None)
        if not isinstance(cluster_state, dict):
            cluster_state = _load_json(ROOT_DIR / "state" / "us_cluster.json", {})
        bundle, updated_seen, _ = run_sec_analysis(
            client=client,
            cfg=cfg,
            seen_accessions=set(),
            history_13dg=hist_13dg,
            etf_deltas=etf_deltas,
            ark_trades=ark_trades,
            cluster_state=cluster_state,
            days_back=lookback_days,
            mode=mode,
        )
        if save_state:
            _save_json(cluster_path, cluster_state)
        bundle.coverage_notes.extend(coverage)
        f8k_sigs, _ = collect_8k_signals(
            client,
            cfg,
            updated_seen,
            days_back=lookback_days,
            mode=mode,
            coverage_notes=bundle.coverage_notes,
        )
        merge_provider_signals(bundle, f8k_sigs)
        vix_sigs, vix_snap, _ = collect_vix_signals(cfg, _load_json(ROOT_DIR / "state" / "vix_state.json", {}))
        bundle.vix_snapshot = vix_snap
        merge_provider_signals(bundle, vix_sigs)

        if mode == "daily":
            cal_sigs, upcoming = collect_calendar_signals(
                cfg,
                str(ROOT_DIR / "config" / "macro_events.json"),
                coverage_notes=bundle.coverage_notes,
                local_config_path=str(ROOT_DIR / "config.local.json"),
            )
            bundle.upcoming_events = upcoming
            merge_provider_signals(bundle, cal_sigs)
            opt_sigs, opt_snap = collect_options_sentiment(cfg)
            bundle.options_sentiment = opt_snap
            merge_provider_signals(bundle, opt_sigs)
            cache_13f = _load_json(ROOT_DIR / "state" / "sec_13f_cache.json", {})
            bundle.spotlight_profiles = collect_spotlight_profiles(
                client,
                cfg.get("watchlist", {}).get("spotlight_tickers", ["NVDA", "MU", "SPCX"]),
                etf_snapshot=curr_etf_snap,
                ark_trades=ark_trades,
                cfg=cfg,
                cache_13f=cache_13f,
            )
            # 规则版给所有人（确定性、零成本、精简高信噪比）；AI 版只给开通 ai_analysis 的用户。
            # 无任何用户开通时整轮不调 LLM，避免拿不到收益的 token 消耗。
            body, _ = summarize_with_fallback(bundle, mode="daily", enable_llm=False, compact_digest=True)
            if enable_llm and any(u.ai_analysis_enabled for u in store.list_active_users()):
                alt_body, _ = summarize_with_fallback(bundle, mode="daily", enable_llm=True, compact_digest=True)
            title = _title_from_body(body, f"📊 {today_cn} 美股聪明钱早报｜核心池汇总")
        else:
            urgent_us = sorted(
                {
                    str(w.get("symbol") or "").strip().upper()
                    for u in store.list_active_users()
                    for w in u.watchlists
                    if w.get("market") == "us" and int(w.get("urgent") or 0) == 1
                }
            )
            if urgent_us:
                merge_provider_signals(bundle, collect_price_anomaly_signals("us", urgent_us, cfg=cfg))
            body = render_fast_alert_markdown(bundle, min_score=int(cfg.get("fast_channel", {}).get("min_score", 85)))
            title = f"⚡ {today_cn} 美股聪明钱异动快讯"

        all_sigs = (
            bundle.watchlist_signals
            + bundle.opportunity_signals
            + bundle.risk_signals
            + bundle.non_watchlist_consensus
            + bundle.elite_13f_alerts
        )
        return title, all_sigs, body, True, None, alt_body

    if market == "cn":
        base_cfg = _load_json(ROOT_DIR / "config" / "cn_watchlist.json", {})
        cfg = merge_config_with_subscribers(base_cfg, store, "cn")
        if notice_pages is not None:
            cfg.setdefault("thresholds", {})["max_notice_pages"] = int(notice_pages)
        if mode == "weekly":
            # 周报：把一周的龙虎榜/大宗/增减持/风险公告聚合成复盘，确定性渲染、不调 LLM
            from src.cn_weekly import build_cn_weekly

            watch_symbols = sorted(
                {
                    str(w.get("symbol") or "").strip()
                    for u in store.list_active_users()
                    for w in u.watchlists
                    if w.get("market") == "cn"
                }
            )
            digest = build_cn_weekly(cfg=cfg, watch_symbols=watch_symbols)
            return digest.title, digest.signals, digest.markdown, True, None, ""
        urgent_cn = sorted(
            {
                str(w.get("symbol") or "").strip()
                for u in store.list_active_users()
                for w in u.watchlists
                if w.get("market") == "cn" and int(w.get("urgent") or 0) == 1
            }
        )
        if price_only:
            # 轻量轮询：只打一次批量行情接口，不扫公告，供 60-90 秒级的价格异动使用
            bundle = CnAnalysisBundle(
                generated_at=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
                lookback_window=datetime.now(CST).strftime("%Y-%m-%d"),
                core_stocks=list((cfg.get("watchlist") or {}).get("core_stocks") or []),
            )
            if urgent_cn:
                merge_provider_signals(bundle, collect_price_anomaly_signals("cn", urgent_cn, cfg=cfg))
            use_llm = False
        else:
            client = CnMarketClient(endpoints=cfg.get("endpoints"))
            prev_etf = _load_json(ROOT_DIR / "state" / "cn_etf_shares_prev.json", {}).get("holdings", {})
            seen_in = set(cn_seen_state) if cn_seen_state is not None else set()
            bundle, next_seen_cn, _ = run_cn_analysis(client, cfg, seen_in, prev_etf, mode=mode)
            if cn_seen_state is not None:
                cn_seen_state.clear()
                cn_seen_state.update(next_seen_cn)
            if mode == "intraday":
                if urgent_cn:
                    merge_provider_signals(bundle, collect_price_anomaly_signals("cn", urgent_cn, cfg=cfg))
            else:
                all_cn = sorted(
                    {
                        str(w.get("symbol") or "").strip()
                        for u in store.list_active_users()
                        for w in u.watchlists
                        if w.get("market") == "cn"
                    }
                )
                if all_cn:
                    merge_provider_signals(
                        bundle,
                        collect_price_anomaly_signals("cn", all_cn, cfg=cfg, allow_closed=True),
                    )
            use_llm = enable_llm and not (mode == "intraday" and cfg.get("fast_channel", {}).get("skip_llm_in_intraday", False))
        alt_body = ""
        if mode == "daily":
            # 默认发规则版（确定性、零成本、精简高信噪比）；AI 深度解读是付费加购项，只有开通的用户拿 alt_body
            body, _ = summarize_cn_with_fallback(bundle, mode="daily", enable_llm=False, deep=True, compact_digest=True)
            if use_llm and any(u.ai_analysis_enabled for u in store.list_active_users()):
                alt_body, _ = summarize_cn_with_fallback(bundle, mode="daily", enable_llm=True, deep=True, compact_digest=True)
            title = _title_from_body(body, f"📊 {today_cn} A股聪明钱晚报｜核心池汇总")
        else:
            body, _ = summarize_cn_with_fallback(bundle, mode=mode, enable_llm=use_llm)
            title = f"⚡ {today_cn} A股异动快讯"
        all_sigs = (
            bundle.watchlist_signals
            + bundle.opportunity_signals
            + bundle.risk_signals
            + bundle.non_watchlist_consensus
            + bundle.market_news
        )
        return title, all_sigs, body, True, None, alt_body

    # DCA weekly / trigger report evaluates live market closes first, falling back to latest archive on failure
    dca_mode = "weekly" if mode == "weekly" else "trigger"
    # SaaS 端不持久化 dca_state，trigger 模式按"当前档位≥1 即触发"评估，再由 dispatcher 按天去重。
    evaluated = evaluate_dca_report(mode=dca_mode, ignore_state=(dca_mode == "trigger"))
    if evaluated is not None:
        mark = "🌡️" if dca_mode == "weekly" else "🚨"
        dca_payload = {
            "metrics": list(evaluated.get("metrics_list") or []),
            "day": today_cn,
            # 早上跑只发美股、收盘后跑只发 A 股，避免同一份数据一天内推两次
            "session": "us" if datetime.now(CST).hour < 12 else "cn",
            "markdown": str(evaluated.get("markdown") or ""),
            "cn_should_push": bool(evaluated.get("cn_should_push", evaluated.get("should_push"))),
            "cn_title": f"{mark} {today_cn} {evaluated.get('cn_title') or evaluated['title']}",
            "cn_markdown": str(evaluated.get("cn_markdown") or evaluated.get("markdown") or ""),
            "us_should_push": bool(evaluated.get("us_should_push", False)),
            "us_title": f"{mark} {today_cn} {evaluated.get('us_title') or evaluated['title']}",
            "us_markdown": str(evaluated.get("us_markdown") or ""),
        }
        return (
            f"{mark} {today_cn} {evaluated['title']}",
            [],
            str(evaluated["markdown"]),
            bool(evaluated["should_push"]),
            dca_payload,
            "",
        )
    if dca_mode == "weekly":
        dca_path = ROOT_DIR / "reports" / "dca_latest.md"
        if dca_path.exists():
            return f"🌡️ {today_cn} 美股&A股宽基定投体温计", [], dca_path.read_text(encoding="utf-8"), True, None, ""
    return f"🌡️ {today_cn} 指数监控", [], "", False, None, ""


def _run_policy_once(
    store: SqliteSaasStore | SupabaseSaasStore,
    role: str,
    dry_run: bool = False,
) -> int:
    day_str = datetime.now(CST).strftime("%Y-%m-%d")
    rules_path = ROOT_DIR / "config" / "policy_rules.json"
    state_path = ROOT_DIR / "state" / "policy_state.json"
    events = run_policy_cycle(rules_path=rules_path, state_path=state_path, save_state=not dry_run)
    if not events:
        print(f"[SaaS-Policy] role={role} 无新顶层政策或待确认资金信号")
    for ev in events:
        ev_batch = f"policy:{ev['event_key']}"
        stats = dispatch_to_subscribers(
            store=store,
            market="cn",
            mode="policy",
            batch_id=ev_batch,
            base_title=str(ev["title"]),
            signals=[],
            public_body=str(ev["markdown"]),
            dry_run=dry_run,
        )
        print(f"[SaaS-Policy] role={role} stage={ev['stage']} batch={ev_batch} stats={stats}")
    if not dry_run:
        store.record_heartbeat(role, "policy", f"policy:wire:{day_str}", status="ok")
    return len(events)


def _in_policy_trading_window(now: datetime | None = None) -> bool:
    """Return True during A-share weekday policy window: Mon-Fri 09:00-15:30 CST."""
    cst = (now or datetime.now(CST)).astimezone(CST)
    if cst.weekday() >= 5:
        return False
    mins = cst.hour * 60 + cst.minute
    return 9 * 60 <= mins <= 15 * 60 + 30


def _maybe_quiet_receipt(
    store: SqliteSaasStore | SupabaseSaasStore,
    market: str,
    role: str,
    dry_run: bool = False,
) -> None:
    """Send the post-close "nothing happened" receipt once per day when the session just ended."""
    from src.saas.receipts import dispatch_quiet_receipts, in_receipt_window, receipt_batch_id

    kind = {"cn": "close_cn", "us": "close_us"}.get(market)
    if not kind or not in_receipt_window(market):
        return
    batch = receipt_batch_id(kind)
    hb = store.get_heartbeat(role, f"{market}:receipt")
    if hb and str(hb.get("batch_id") or "") == batch:
        return
    try:
        stats = dispatch_quiet_receipts(store, kind, dry_run=dry_run)
        print(f"[SaaS-Receipt] {kind} 收盘无事回执 stats={stats}", flush=True)
        if not dry_run:
            store.record_heartbeat(role, f"{market}:receipt", batch, status="ok")
    except Exception as exc:  # noqa: BLE001
        print(f"[SaaS-Receipt] {kind} 回执异常: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _in_cn_weekly_window(now: datetime | None = None) -> bool:
    """A 股周报窗口：周五 18:00 之后发布，周六中午 12:00 前允许补发。"""
    cst = (now or datetime.now(CST)).astimezone(CST)
    if cst.weekday() == 4 and cst.hour >= 18:
        return True
    return cst.weekday() == 5 and cst.hour < 12


def _maybe_cn_weekly(
    store: SqliteSaasStore | SupabaseSaasStore,
    role: str,
    dry_run: bool = False,
    now: datetime | None = None,
) -> None:
    """周五收盘后发一次 A 股周报（周末窗口内只发一次，靠心跳去重）。"""
    from src.cn_weekly import week_range

    if not _in_cn_weekly_window(now):
        return
    _, week_end = week_range(now)
    batch = f"cn:weekly:{week_end.isoformat()}"
    hb = store.get_heartbeat(role, "cn:weekly")
    if hb and str(hb.get("batch_id") or "") == batch:
        return
    try:
        title, signals, body, should_send, _, _ = _collect_market_payload("cn", "weekly", store)
        if not should_send:
            return
        stats = dispatch_to_subscribers(
            store=store,
            market="cn",
            mode="weekly",
            batch_id=batch,
            base_title=title,
            signals=signals,
            public_body=body,
            dry_run=dry_run,
        )
        print(f"[SaaS-Weekly] {batch} stats={stats}", flush=True)
        if not dry_run:
            store.record_heartbeat(role, "cn:weekly", batch, status="ok")
    except Exception as exc:  # noqa: BLE001
        print(f"[SaaS-Weekly] 周报异常: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _maybe_policy_receipt(
    store: SqliteSaasStore | SupabaseSaasStore,
    role: str,
    dry_run: bool = False,
) -> None:
    """Send the "no policy" receipt once per policy window (day 15:30 / night 21:30 close)."""
    from src.saas.receipts import (
        dispatch_quiet_receipts,
        in_policy_night_receipt_window,
        in_policy_receipt_window,
        receipt_batch_id,
    )

    for kind, window_open in (
        ("policy_day", in_policy_receipt_window),
        ("policy_night", in_policy_night_receipt_window),
    ):
        if not window_open():
            continue
        batch = receipt_batch_id(kind)
        hb = store.get_heartbeat(role, f"policy:{kind}")
        if hb and str(hb.get("batch_id") or "") == batch:
            continue
        try:
            stats = dispatch_quiet_receipts(store, kind, dry_run=dry_run)
            print(f"[SaaS-Receipt] {kind} 政策线无事回执 stats={stats}", flush=True)
            if not dry_run:
                store.record_heartbeat(role, f"policy:{kind}", batch, status="ok")
        except Exception as exc:  # noqa: BLE001
            print(f"[SaaS-Receipt] {kind} 回执异常: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


_BRIEF_SCHEDULE = (
    ("cn", "pre_open", "Asia/Shanghai", 9 * 60 + 15, 9 * 60 + 30),
    ("cn", "post_close", "Asia/Shanghai", 15 * 60 + 30, 15 * 60 + 45),
    ("us", "pre_open", "America/New_York", 9 * 60 + 15, 9 * 60 + 30),
    ("us", "post_close", "America/New_York", 16 * 60 + 30, 16 * 60 + 45),
)


def _due_index_brief_slots(now: datetime | None = None) -> list[tuple[str, str, str]]:
    """Return scheduled ``(session, slot, local_day)`` entries currently in their 15m dispatch window."""
    from zoneinfo import ZoneInfo

    from src.market_sessions import is_trading_day

    ref = now or datetime.now(CST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=CST)
    due: list[tuple[str, str, str]] = []
    for session, slot, tz_name, start_m, end_m in _BRIEF_SCHEDULE:
        local_dt = ref.astimezone(ZoneInfo(tz_name))
        if not is_trading_day(session, local_dt):
            continue
        mins = local_dt.hour * 60 + local_dt.minute
        if start_m <= mins < end_m:
            due.append((session, slot, local_dt.strftime("%Y-%m-%d")))
    return due


def _infer_index_brief_slot(
    session: str = "",
    slot: str = "",
    now: datetime | None = None,
) -> tuple[str, str]:
    """Resolve ``(session, slot)`` for single-shot brief runs when CLI flags are omitted."""
    due = _due_index_brief_slots(now)
    eff_session = session.strip().lower()
    eff_slot = slot.strip().lower()
    if due and not eff_session and not eff_slot:
        return due[0][0], due[0][1]
    ref_cst = (now or datetime.now(CST))
    if ref_cst.tzinfo is None:
        ref_cst = ref_cst.replace(tzinfo=CST)
    ref_cst = ref_cst.astimezone(CST)
    if not eff_session:
        if 8 <= ref_cst.hour < 19:
            eff_session = "cn"
        else:
            eff_session = "us"
    if not eff_slot:
        if eff_session == "cn":
            eff_slot = "pre_open" if ref_cst.hour < 12 else "post_close"
        else:
            eff_slot = "pre_open" if ref_cst.hour >= 18 else "post_close"
    return eff_session, eff_slot


def _run_index_brief_once(
    store: SqliteSaasStore | SupabaseSaasStore,
    role: str,
    session: str,
    slot: str,
    dry_run: bool = False,
    now: datetime | None = None,
) -> int:
    """Evaluate indices + VIX/VXN and dispatch one scheduled pre-open / post-close brief."""
    from zoneinfo import ZoneInfo

    ref = now or datetime.now(CST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=CST)
    tz_name = "Asia/Shanghai" if session == "cn" else "America/New_York"
    local_day = ref.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    batch_id = f"dca:brief:{session}:{slot}:{local_day}"

    evaluated = evaluate_dca_report(mode="weekly", ignore_state=True, now=ref)
    metrics = list(evaluated.get("metrics_list") or []) if evaluated is not None else []

    vol_snaps: dict[str, dict[str, Any]] | None = None
    if session == "us" and any(u.plan == "pro_19_9" and u.vol_monitor_enabled for u in store.list_active_users()):
        vol_snaps = collect_vix_vxn_snapshots(now=ref)

    if not metrics and not vol_snaps:
        print(f"[SaaS-Brief] role={role} batch={batch_id} 无可用指数与恐慌指数数据，跳过。", flush=True)
        return 1

    dca_payload = {
        "metrics": metrics,
        "day": local_day,
        "session": session,
        "slot": slot,
    }
    stats = dispatch_to_subscribers(
        store=store,
        market="dca",
        mode="brief",
        batch_id=batch_id,
        base_title=f"📊 {local_day} 宽基指数简报",
        signals=[],
        public_body="",
        dry_run=dry_run,
        dca_payload=dca_payload,
        volatility_snapshots=vol_snaps,
    )
    print(f"[SaaS-Brief] role={role} session={session} slot={slot} batch={batch_id} stats={stats}", flush=True)
    if not dry_run and (stats.get("sent", 0) > 0 or stats.get("failed", 0) == 0):
        store.record_heartbeat(role, f"dca:brief:{session}:{slot}", batch_id, status="ok")
    return 0


def _run_index_brief_daemon(
    store: SqliteSaasStore | SupabaseSaasStore,
    args: Any,
) -> int:
    """Resident scheduler for fixed CN (09:15/15:30 CST) & US (09:15/16:30 ET) index + VIX briefs."""
    interval = max(15, int(getattr(args, "interval", 30)))
    print(
        f"[SaaS-Brief] 宽基指数 & VIX 定时简报常驻已启动：轮询 {interval}s，"
        f"A股 09:15/15:30 CST，美股 09:15/16:30 ET（仅交易日触发，Ctrl+C 退出）",
        flush=True,
    )
    while True:
        try:
            for session, slot, local_day in _due_index_brief_slots():
                batch_id = f"dca:brief:{session}:{slot}:{local_day}"
                hb_key = f"dca:brief:{session}:{slot}"
                hb = store.get_heartbeat(args.role, hb_key)
                if hb and str(hb.get("batch_id") or "") == batch_id:
                    continue
                _run_index_brief_once(
                    store=store,
                    role=args.role,
                    session=session,
                    slot=slot,
                    dry_run=bool(args.dry_run),
                )
        except Exception as exc:  # noqa: BLE001
            print(f"[SaaS-Brief] 轮询异常: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        time.sleep(interval)



def main(argv: list[str] | None = None) -> int:
    load_local_env(ROOT_DIR)
    parser = argparse.ArgumentParser(description="AutoPush SaaS Multi-Tenant Runner (Primary / Fallback Sentinel)")
    parser.add_argument("--market", choices=["us", "cn", "dca", "policy"], required=True)
    parser.add_argument(
        "--mode",
        choices=["daily", "intraday", "weekly", "trigger", "policy", "receipt", "brief", "13f"],
        default="daily",
    )
    parser.add_argument(
        "--session",
        choices=["cn", "us", ""],
        default="",
        help="--mode brief 时指定市场会话：cn / us",
    )
    parser.add_argument(
        "--slot",
        choices=["pre_open", "post_close", ""],
        default="",
        help="--mode brief 时指定时段：pre_open（开盘前15分钟）/ post_close（收盘后30分钟）",
    )
    parser.add_argument(
        "--kind",
        choices=["close_cn", "close_us", "policy_day", "policy_night"],
        default="",
        help="--mode receipt 时指定回执类型：收盘无事回执 / 政策线日间、夜间无事回执",
    )
    parser.add_argument("--role", choices=["primary", "fallback"], default="primary")
    parser.add_argument("--lookback-days", type=int, default=2)
    parser.add_argument("--stale-minutes", type=int, default=45)
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="常驻轮询：policy 政策线，或 cn/us 盘中快讯（放本机或云服务器，替代 Actions 定时）",
    )
    parser.add_argument("--interval", type=int, default=90, help="Polling interval in seconds when --daemon is set")
    parser.add_argument(
        "--full-interval",
        type=int,
        default=300,
        help="--daemon 下每隔多少秒做一次全量公告扫描（其余轮次只扫行情，省接口额度）",
    )
    parser.add_argument(
        "--trading-hours-only",
        action="store_true",
        help="When --daemon is set, only poll during Mon-Fri 09:00-15:30 CST (sleeps quietly off-hours)",
    )
    parser.add_argument("--db", default=None, help="Optional local SQLite path when Supabase is not configured")
    parser.add_argument(
        "--price-only",
        action="store_true",
        help="仅扫描实时行情价格异动（跳过 SEC/公告全量扫描，适合美股本地极速行情预警）",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-llm", action="store_true")
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略批次/报告期心跳去重，强制重发一次（仅用于人工验证推送效果）",
    )
    args = parser.parse_args(argv)

    if not os.getenv("SAAS_SECRET_KEY", "").strip():
        print("[SaaS-Runner] 未配置 SAAS_SECRET_KEY，跳过多用户 SaaS 分发。")
        return 0

    store = open_saas_store(db_path=args.db)
    day_str = datetime.now(CST).strftime("%Y-%m-%d")
    batch_id = f"{args.market}:{args.mode}:{day_str}"
    if args.market == "dca" and args.mode == "trigger":
        # 早盘（美股收盘后）与午后（A股收盘后）是两条独立批次，便于分别去重
        batch_id = f"dca:trigger:{'us' if datetime.now(CST).hour < 12 else 'cn'}:{day_str}"

    # 无事回执（"今天没有信号"）走独立批次，先于心跳/兜底判断处理，避免被 intraday 语义误伤。
    if args.mode == "receipt":
        from src.saas.receipts import dispatch_quiet_receipts, receipt_batch_id

        kind = args.kind or {"cn": "close_cn", "us": "close_us"}.get(args.market, "")
        if not kind:
            print(f"[SaaS-Receipt] 未指定 --kind（market={args.market}），跳过。")
            return 0
        stats = dispatch_quiet_receipts(store, kind, dry_run=args.dry_run)
        print(f"[SaaS-Receipt] role={args.role} kind={kind} stats={stats}", flush=True)
        if not args.dry_run:
            store.record_heartbeat(args.role, f"{args.market}:receipt", receipt_batch_id(kind), status="ok")
        return 0

    if args.market == "policy":
        if args.role == "fallback":
            action, reason = should_fallback_takeover(
                store, market="policy", mode="intraday", batch_id=batch_id, stale_minutes=args.stale_minutes
            )
            print(f"[SaaS-Sentinel] action={action} reason={reason}")
            if action == "skip":
                return 0
            if action == "alert_only":
                _notify_ops("🚨 政策监听主节点心跳告警", reason, dry_run=args.dry_run)
                return 0
        if args.daemon:
            interval = max(30, int(args.interval))
            window_note = "（仅工作日 09:00-15:30 CST 轮询）" if args.trading_hours_only else "（7×24 全天轮询）"
            print(f"[SaaS-Policy] 常驻监听已启动：间隔 {interval}s {window_note}，按 Ctrl+C 退出", flush=True)
            try:
                while True:
                    if args.trading_hours_only and not _in_policy_trading_window():
                        _maybe_policy_receipt(store, args.role, args.dry_run)
                        time.sleep(300)
                        continue
                    try:
                        _run_policy_once(store, role=args.role, dry_run=args.dry_run)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[SaaS-Policy] 轮询异常: {exc}", file=sys.stderr)
                    _maybe_policy_receipt(store, args.role, args.dry_run)
                    time.sleep(interval)
            except KeyboardInterrupt:
                return 0
        _run_policy_once(store, role=args.role, dry_run=args.dry_run)
        return 0

    if args.role == "fallback":
        action, reason = should_fallback_takeover(
            store,
            market=args.market,
            mode=args.mode,
            batch_id=batch_id,
            stale_minutes=args.stale_minutes,
            runner_role=args.role,
        )
        print(f"[SaaS-Sentinel] action={action} reason={reason}")
        if action == "skip":
            return 0
        if action == "alert_only":
            _notify_ops(f"🚨 主服务器心跳告警 ({args.market.upper()})", reason, dry_run=args.dry_run)
            return 0

    if args.daemon and args.market in {"cn", "us"}:
        args.mode = "intraday"
        return _run_intraday_daemon(store, args)

    if args.market == "dca" and args.mode == "brief":
        if args.daemon:
            return _run_index_brief_daemon(store, args)
        eff_session, eff_slot = _infer_index_brief_slot(session=args.session, slot=args.slot)
        return _run_index_brief_once(
            store=store,
            role=args.role,
            session=eff_session,
            slot=eff_slot,
            dry_run=args.dry_run,
        )

    if args.market == "us" and args.mode == "13f":
        return _run_thirteen_f_cycle(store, args, batch_id)

    return _run_market_cycle(store, args, batch_id)


def _run_thirteen_f_cycle(
    store: SqliteSaasStore | SupabaseSaasStore,
    args: Any,
    batch_id: str,
) -> int:
    """13F 季度画像：完整度达标才锁季；早交先发首轮，晚交（如巴菲特）增量补发，不重不漏。"""
    from src.sec13f import (
        CusipMapper,
        ai_conclusion,
        build_signals,
        build_thirteen_f_profile,
        quarter_label,
        render_profile_markdown,
        save_json,
    )

    tcfg = _load_json(ROOT_DIR / "config" / "thirteen_f.json", {})
    if not tcfg.get("enabled", True):
        print("[SaaS-13F] 配置未启用，跳过。")
        return 0

    base_cfg = _load_json(ROOT_DIR / "config" / "watchlist.json", {})
    cfg = merge_config_with_subscribers(base_cfg, store, "us")
    ua = os.getenv("SEC_USER_AGENT") or cfg.get("sec_user_agent", "AutomaticStockPush contact@automaticstockpush.org")
    client = SecClient(user_agent=ua)

    table_path = ROOT_DIR / "state" / "sec_13f_tables.json"
    cusip_path = ROOT_DIR / "state" / "cusip_ticker_cache.json"
    pushed_path = ROOT_DIR / "state" / "sec_13f_pushed.json"
    table_cache = _load_json(table_path, {})
    cusip_cache = _load_json(cusip_path, {})
    pushed_state = _load_json(pushed_path, {})
    if not isinstance(pushed_state, dict):
        pushed_state = {}
    api_key = os.getenv(str(tcfg.get("openfigi_api_key_env") or "OPENFIGI_API_KEY"), "").strip()
    mapper = CusipMapper(cusip_cache, api_key=api_key)

    profile = build_thirteen_f_profile(cfg, tcfg, client, table_cache=table_cache, mapper=mapper)
    if mapper.dirty:
        save_json(str(cusip_path), mapper.cache)
    save_json(str(table_path), table_cache)

    if not profile.period:
        print("[SaaS-13F] 本次没有取到 13F-HR，跳过（可能处于披露空窗期）。")
        return 0

    period_batch = f"us:13f:{profile.period}"
    if not args.dry_run and not args.force:
        completed_before = any(
            str(h.get("market") or "") == "us:13f"
            and str(h.get("batch_id") or "") == period_batch
            and str(h.get("status") or "") == "ok"
            for h in store.get_all_heartbeats()
        )
        if completed_before:
            print(f"[SaaS-13F] 报告期 {profile.period} 已完整推送（status=ok），跳过。")
            return 0

    fresh_set = set(
        profile.fresh_ciks
        or [f.cik for f in profile.funds if f.period == profile.period and not f.stale and not f.error]
    )
    total_funds = max(1, int(profile.stats.get("funds_total", 0)) or len(profile.funds))
    already_pushed = {str(c) for c in (pushed_state.get(profile.period) or []) if str(c)}
    new_ciks = sorted(fresh_set - already_pushed)
    if not new_ciks and not args.force:
        print(
            f"[SaaS-13F] 报告期 {profile.period} 本轮无新增交表机构（已推 {len(already_pushed)}/{total_funds}），跳过。"
        )
        return 0

    min_complete_ratio = float(tcfg.get("min_complete_ratio", 0.85))
    min_initial_funds = int(tcfg.get("min_initial_funds", 3))
    if not already_pushed and not args.force:
        initial_floor = min(max(1, min_initial_funds), total_funds)
        if len(fresh_set) < initial_floor and datetime.now(CST).day < 18:
            print(
                f"[SaaS-13F] 首轮仅 {len(fresh_set)}/{total_funds} 家当期已交表（门槛 {initial_floor}），暂存待后续汇合。"
            )
            return 0

    complete_ratio = len(fresh_set) / total_funds
    is_complete = complete_ratio >= min_complete_ratio
    is_partial = not is_complete
    is_incremental = bool(already_pushed) and not args.force
    only_ciks = set(new_ciks) if is_incremental else None

    body = render_profile_markdown(profile, only_ciks=only_ciks, is_partial=is_partial)
    # AI 版只给开通 AI 加购的用户；规则版（确定性）给所有 19.9 用户，零成本。
    alt_body = ""
    if not args.no_llm and tcfg.get("ai_conclusion", True):
        deepseek_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        if (deepseek_key or gemini_key) and any(u.ai_analysis_enabled for u in store.list_active_users()):
            ai_lines = ai_conclusion(profile, deepseek_key, gemini_key=gemini_key)
            if ai_lines and ai_lines != profile.ai_lines:
                snapshot = profile.ai_lines
                profile.ai_lines = ai_lines
                alt_body = render_profile_markdown(profile, only_ciks=only_ciks, is_partial=is_partial)
                profile.ai_lines = snapshot

    resonance_n = len(profile.resonance)
    min_funds = profile.resonance_min
    if is_incremental:
        title = (
            f"🏦 {quarter_label(profile.period)}(截至{profile.period[5:]}) 13F 晚交机构增补｜"
            f"+{len(new_ciks)} 家（累计 {len(fresh_set)}/{total_funds}）"
        )
    else:
        title = f"🏦 {quarter_label(profile.period)}(截至{profile.period[5:]}) 13F 季度画像｜{len(fresh_set)}/{total_funds} 家已披露"
        if resonance_n:
            title += f" · {resonance_n} 只标的被 {min_funds} 家以上同向"
        if is_partial:
            title += "（首轮）"

    wave_batch = period_batch if args.force else f"{period_batch}:w{len(fresh_set)}"
    signals_to_send = build_signals(profile, only_ciks=only_ciks) if only_ciks is not None else profile.signals

    stats = dispatch_to_subscribers(
        store=store,
        market="us",
        mode="13f",
        batch_id=wave_batch,
        base_title=title,
        signals=signals_to_send,
        public_body=body,
        dry_run=args.dry_run,
        alt_body=alt_body,
        force=args.force,
    )
    hb_status = "ok" if is_complete else f"partial:{len(fresh_set)}/{total_funds}"
    print(f"[SaaS-13F] role={args.role} period={profile.period} status={hb_status} wave={wave_batch} stats={stats}", flush=True)
    if not args.dry_run:
        pushed_state[profile.period] = sorted(already_pushed | fresh_set)
        _save_json(pushed_path, pushed_state)
        store.record_heartbeat(args.role, "us:13f", period_batch, status=hb_status)
    return 0


def _run_market_cycle(
    store: SqliteSaasStore | SupabaseSaasStore,
    args: Any,
    batch_id: str,
    price_only: bool = False,
    notice_pages: int | None = None,
    cn_seen_state: set[str] | None = None,
) -> int:
    """One full scan + dispatch cycle. Shared by single-shot and --daemon modes."""
    arg_price_only = bool(getattr(args, "price_only", False))
    eff_price_only = arg_price_only or price_only
    hb_market = f"{args.market}:price" if arg_price_only else args.market
    title, signals, public_body, should_send, dca_payload, alt_body = _collect_market_payload(
        market=args.market,
        mode=args.mode,
        store=store,
        lookback_days=args.lookback_days,
        enable_llm=not args.no_llm,
        price_only=eff_price_only,
        notice_pages=notice_pages,
        save_state=not args.dry_run,
        cn_seen_state=cn_seen_state,
    )
    if not should_send:
        print(f"[SaaS-Runner] role={args.role} batch={batch_id} 无触发信号，静默跳过。")
        if not args.dry_run:
            store.record_heartbeat(args.role, hb_market, batch_id, status="ok")
        return 0

    vol_snaps: dict[str, dict[str, Any]] | None = None
    watchlist_analyses: dict[int, str] | None = None
    if args.market in {"us", "cn"} and args.mode == "daily":
        from src.ai_brief import generate_watchlist_analyses

        active_users = store.list_active_users()
        if args.market == "us" and any(u.plan == "pro_19_9" and u.vol_monitor_enabled for u in active_users):
            vol_snaps = collect_vix_vxn_snapshots()
        watchlist_analyses = generate_watchlist_analyses(
            args.market,
            active_users,
            signals,
            enable_llm=not args.no_llm,
        )

    stats = dispatch_to_subscribers(
        store=store,
        market=args.market,
        mode=args.mode,
        batch_id=batch_id,
        base_title=title,
        signals=signals,
        public_body=public_body,
        dry_run=args.dry_run,
        dca_payload=dca_payload,
        volatility_snapshots=vol_snaps,
        alt_body=alt_body,
        watchlist_analyses=watchlist_analyses,
    )
    print(f"[SaaS-Runner] role={args.role} batch={batch_id} stats={stats}", flush=True)

    if not args.dry_run:
        store.record_heartbeat(args.role, hb_market, batch_id, status="ok")
        if args.role == "fallback" and store.get_heartbeat("primary", args.market) is not None:
            _notify_ops(
                f"🚨 哨兵已接管补发 ({args.market.upper()} {args.mode})",
                f"批次 `{batch_id}` 已由 GitHub Actions 哨兵完成兜底补发，统计：`{stats}`",
                dry_run=args.dry_run,
            )
    return 0


def _run_intraday_daemon(
    store: SqliteSaasStore | SupabaseSaasStore,
    args: Any,
) -> int:
    """Resident intraday loop for a machine that is always on (Mac mini / laptop / VPS).

    GitHub Actions cron is minute-granular only and drops most triggers, so time-sensitive
    intraday alerts must come from a local process. The loop is a no-op outside trading
    hours and keeps the daily batch_id, relying on delivery_logs for exactly-once per signal.
    """
    interval = max(30, int(args.interval))
    full_interval = max(interval, int(getattr(args, "full_interval", 300)))
    print(
        f"[SaaS-Daemon] {args.market.upper()} 盘中常驻启动：行情轮询 {interval}s，"
        f"全量公告扫描 {full_interval}s，仅在交易时段运行（Ctrl+C 退出）",
        flush=True,
    )
    last_full = 0.0
    watermark_day = ""
    cn_intraday_seen: set[str] = set()
    while True:
        try:
            current_day = datetime.now(CST).strftime("%Y-%m-%d")
            if current_day != watermark_day:
                watermark_day = current_day
                cn_intraday_seen.clear()
            cycle_batch = f"{args.market}:intraday:{current_day}"
            if not market_is_open(args.market):
                # 收盘后 2 小时内补一条「今天没有信号」回执，避免用户以为订阅被坑。
                _maybe_quiet_receipt(store, args.market, args.role, args.dry_run)
                if args.market == "cn":
                    # 周五收盘后补一份周报（周末窗口内只发一次）
                    _maybe_cn_weekly(store, args.role, args.dry_run)
                time.sleep(60)
                continue
            price_only = bool(getattr(args, "price_only", False)) or ((time.time() - last_full) < full_interval)
            _run_market_cycle(
                store,
                args,
                cycle_batch,
                price_only=price_only,
                notice_pages=None if price_only else 15,
                cn_seen_state=cn_intraday_seen if args.market == "cn" and not price_only else None,
            )
            if not price_only:
                last_full = time.time()
        except Exception as exc:  # noqa: BLE001
            print(f"[SaaS-Daemon] 本轮异常: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
