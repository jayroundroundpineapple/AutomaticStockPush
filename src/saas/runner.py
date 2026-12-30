"""SaaS jobs for GitHub Actions and standalone installations."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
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
from src.saas.dispatch_journal import Journal
from src.saas.crypto import decrypt_secret, encrypt_secret
from src.saas.digest_scope import filings_complete, pool, public_bundle, subscriber_notes
from src.saas.scan_coverage import record_scan
from src.saas.dispatcher import dispatch_to_subscribers, merge_config_with_subscribers  # noqa: E402
from src.saas.store import SqliteSaasStore, SupabaseSaasStore, _parse_iso, _utc_now, load_local_env, open_saas_store  # noqa: E402
from src.sec_client import SecClient  # noqa: E402

CST = timezone(timedelta(hours=8))


def _batch_day(market: str, mode: str, now: datetime | None = None) -> str:
    """Keep one deduplication key across Beijing midnight in a US session."""
    zone = US_EASTERN if (market, mode) == ("us", "intraday") else CST
    return (now or datetime.now(zone)).astimezone(zone).date().isoformat()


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


def delivery_status(stats):
    if stats.get("unknown_parts"):
        return "unknown"
    if stats.get("exhausted_parts"):
        return "failed"
    if stats.get("failed_parts") or stats.get("pending_parts"):
        return "partial"
    if stats.get("cancelled_parts"):
        return "cancelled"
    return "ok"


def _active_intraday_window_start(market: str, ref_now: datetime) -> datetime | None:
    """Return current session's opening timestamp in UTC if market's daemon is active right now, else None."""
    mkt = str(market or "").strip().lower()
    if mkt in {"us","cn"}:
        from src.market_sessions import ZONES, session_intervals
        day=ref_now.astimezone(ZONES[mkt.upper()]).date()
        return next((a.astimezone(timezone.utc) for a,b in session_intervals(mkt,day) if a<=ref_now<=b),None)
    if mkt == "policy":
        cst = ref_now.astimezone(CST)
        if cst.weekday() >= 5:
            return None
        mins = cst.hour * 60 + cst.minute
        if 18 * 60 <= mins <= 21 * 60 + 30:
            return cst.replace(hour=18, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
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
    if mode in {"daily", "weekly", "trigger"} and runner_role:
        if mode=="trigger" and Journal(store).previous("completed",batch_id)[1]:
            return "skip", f"定投批次 {batch_id} 已完成"
        self_hb = store.get_heartbeat(runner_role, market)
        if self_hb is not None and str(self_hb.get("batch_id") or "") == batch_id and str(self_hb.get("status") or "") == "ok":
            return "skip", f"兜底节点（{runner_role}）已完成批次 {batch_id}，哨兵静默跳过"

    hb = store.get_heartbeat("primary", market)
    if hb is None:
        # No primary server deployed yet -> serverless mode, Actions runs directly
        return "run", "未检测到主服务器心跳（无服务器过渡模式），由 Actions 直接执行分发"

    if mode in {"daily", "weekly", "trigger"}:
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
    if market == "policy" and ref_now.astimezone(CST).hour >= 18:
        return "run", "夜间政策窗口主节点心跳过期，接管本时点采集"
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


def _cloud_cluster(store):
    """Keep the cross-session stock universe out of shared Actions caches."""
    journal = Journal(store)
    version, previous = journal.previous("market-cache", "us-cluster")
    state = (json.loads(decrypt_secret(previous["data"], store.secret_key)) if version else
             _load_json(ROOT_DIR / "state" / "us_cluster.json", {}))

    def save():
        payload = encrypt_secret(json.dumps(state, separators=(",", ":")), store.secret_key)
        if not journal.save_checkpoint("market-cache", "us-cluster", version, {"data": payload}):
            raise RuntimeError("美股缓存已更新，稍后重新采集")

    return state, save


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
    scan_evidence=None,
    session="",
) -> tuple[str, list[SmartSignal], str, bool, dict[str, Any] | None, str]:
    """Run one single shared market scan covering default pool + union of all active subscribers.

    Returns (title, signals, public_body, should_dispatch, dca_payload, alt_body).

    `alt_body` is the AI-enhanced CN digest; only users with `ai_analysis_enabled` receive it.
    Subscriber deliveries use persistent per-recipient manifests, separate from personal Git state.
    """
    today_cn = datetime.now(CST).strftime("%m-%d")
    evidence = scan_evidence if scan_evidence is not None else {}
    quote_evidence = evidence.setdefault("quotes", {})

    if market in {"us", "cn"}:
        # A single snapshot determines the scan scope. Delivery reloads live
        # entitlements after collection and again at each fragment boundary.
        active = store.list_active_users()
        watches = [w for u in active for w in u.watchlists if w.get("market") == market]
        watched = sorted({str(w["symbol"]).strip().upper() for w in watches})
        urgent = {str(w["symbol"]).strip().upper() for w in watches if w.get("urgent")}
        path = "watchlist.json" if market == "us" else "cn_watchlist.json"
        base_cfg = _load_json(ROOT_DIR / "config" / path, {})
        if market == "us":
            base_cfg.setdefault("watchlist", {}).setdefault("spotlight_tickers", ["NVDA", "MU", "SPCX"])
        cfg = merge_config_with_subscribers(base_cfg, store, market, watches=watches)

        def add_prices(bundle, quick=False):
            symbols = sorted(urgent) if quick else watched
            if symbols:
                prices = collect_price_anomaly_signals(market, symbols, cfg=cfg, coverage=quote_evidence)
                evidence["price_hits"] = [s.ticker.upper() for s in prices]
                merge_provider_signals(bundle, [s for s in prices if s.ticker.upper() in urgent])

    if market == "us":
        if mode == "intraday" and price_only:
            bundle = AnalysisBundle(
                generated_at=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
                lookback_window=datetime.now(CST).strftime("%Y-%m-%d"),
            )
            add_prices(bundle, quick=True)
            body = render_fast_alert_markdown(public_bundle(bundle, "us", base_cfg, cfg, mode), min_score=int(cfg.get("fast_channel", {}).get("min_score", 85)))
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
        if isinstance(store, SupabaseSaasStore):
            cluster_state, save_cluster = _cloud_cluster(store)
        else:
            cluster_state = _load_json(cluster_path, None)
            if not isinstance(cluster_state, dict):
                cluster_state = _load_json(ROOT_DIR / "state" / "us_cluster.json", {})

            def save_cluster():
                _save_json(cluster_path, cluster_state)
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
            save_cluster()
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
            shared = public_bundle(bundle, "us", base_cfg, cfg, mode)
            evidence["spotlight_profiles"] = bundle.spotlight_profiles
            body, _ = summarize_with_fallback(shared, mode="daily", enable_llm=False, compact_digest=True)
            if enable_llm and any(u.ai_analysis_enabled for u in active):
                alt_body, _ = summarize_with_fallback(shared, mode="daily", enable_llm=True, compact_digest=True)
            title = _title_from_body(body, f"📊 {today_cn} 美股聪明钱早报｜核心池汇总")
        else:
            add_prices(bundle)
            body = render_fast_alert_markdown(public_bundle(bundle, "us", base_cfg, cfg, mode), min_score=int(cfg.get("fast_channel", {}).get("min_score", 85)))
            title = f"⚡ {today_cn} 美股聪明钱异动快讯"

        all_sigs = (
            bundle.watchlist_signals
            + bundle.opportunity_signals
            + bundle.risk_signals
            + bundle.non_watchlist_consensus
            + bundle.elite_13f_alerts
        )
        evidence["filings"] = filings_complete(bundle.coverage_notes, getattr(client, "efts_coverage", []),
                                               datetime.now(US_EASTERN).date().isoformat())
        return title, all_sigs, body, True, None, alt_body

    if market == "cn":
        if notice_pages is not None:
            cfg.setdefault("thresholds", {})["max_notice_pages"] = int(notice_pages)
        if mode == "weekly":
            # 周报：把一周的龙虎榜/大宗/增减持/风险公告聚合成复盘，确定性渲染、不调 LLM
            from src.cn_weekly import build_cn_weekly

            digest = build_cn_weekly(cfg=base_cfg, watch_symbols=watched)
            return digest.title, digest.signals, digest.markdown, True, None, ""
        if price_only:
            # 轻量轮询：只打一次批量行情接口，不扫公告，供 60-90 秒级的价格异动使用
            bundle = CnAnalysisBundle(
                generated_at=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
                lookback_window=datetime.now(CST).strftime("%Y-%m-%d"),
                core_stocks=list((cfg.get("watchlist") or {}).get("core_stocks") or []),
            )
            add_prices(bundle, quick=True)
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
                add_prices(bundle)
            else:
                all_cn = sorted(pool(base_cfg, "cn").union(watched))
                if all_cn:
                    merge_provider_signals(
                        bundle,
                        collect_price_anomaly_signals("cn", all_cn, cfg=cfg, allow_closed=True, coverage=quote_evidence),
                    )
            use_llm = enable_llm and not (mode == "intraday" and cfg.get("fast_channel", {}).get("skip_llm_in_intraday", False))
        shared = public_bundle(bundle, "cn", base_cfg, cfg, mode)
        alt_body = ""
        if mode == "daily":
            # 默认发规则版（确定性、零成本、精简高信噪比）；AI 深度解读是付费加购项，只有开通的用户拿 alt_body
            body, _ = summarize_cn_with_fallback(shared, mode="daily", enable_llm=False, deep=True, compact_digest=True)
            if use_llm and any(u.ai_analysis_enabled for u in active):
                alt_body, _ = summarize_cn_with_fallback(shared, mode="daily", enable_llm=True, deep=True, compact_digest=True)
            title = _title_from_body(body, f"📊 {today_cn} A股聪明钱晚报｜核心池汇总")
        else:
            body, _ = summarize_cn_with_fallback(shared, mode=mode, enable_llm=use_llm)
            title = f"⚡ {today_cn} A股异动快讯"
        all_sigs = (
            bundle.watchlist_signals
            + bundle.opportunity_signals
            + bundle.risk_signals
            + bundle.non_watchlist_consensus
            + bundle.market_news
        )
        notice_status=bundle.coverage.get("公告","")
        evidence["filings"] = notice_status.startswith("已扫描") and "待补采" not in notice_status
        return title, all_sigs, body, True, None, alt_body

    # DCA weekly / trigger report evaluates live market closes first, falling back to latest archive on failure
    dca_mode = "weekly" if mode == "weekly" else "trigger"
    session=session or ("us" if datetime.now(CST).hour < 12 else "cn")
    revision, prior = Journal(store).previous("dca-trigger",session) if dca_mode=="trigger" else (0,{})
    evaluated=evaluate_dca_report(mode=dca_mode,market=session if dca_mode=="trigger" else "all",prior_state=prior)
    if evaluated is not None and dca_mode=="trigger" and "updated_state" in evaluated:
        evidence["dca"]=(session,revision,evaluated["updated_state"])
    if evaluated is not None:
        metrics = evaluated.get("metrics_list", [])
        expected = set(evaluated.get("expected_tickers", []))
        fresh = {m.ticker for m in metrics if not getattr(m, "freshness", "")}
        if expected - fresh or evaluated.get("missing_tickers") or any(getattr(m,"freshness","") for m in metrics):
            evidence["data_gap"] = True
        mark = "🌡️" if dca_mode == "weekly" else "🚨"
        dca_payload = {
            "metrics": list(evaluated.get("metrics_list") or []),
            "day": today_cn,
            # 早上跑只发美股、收盘后跑只发 A 股，避免同一份数据一天内推两次
            "session": session,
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
    evidence["data_gap"] = True
    if dca_mode == "weekly":
        dca_path = ROOT_DIR / "reports" / "dca_latest.md"
        if dca_path.exists():
            return f"🌡️ {today_cn} 指数历史归档（本次数据缺失）", [], "本次未获得可验证数据。以下为历史归档：\n\n"+dca_path.read_text(encoding="utf-8"), True, None, ""
    return f"🌡️ {today_cn} 指数监控", [], "", False, None, ""


def _run_policy_once(
    store: SqliteSaasStore | SupabaseSaasStore,
    role: str,
    dry_run: bool = False,
) -> int:
    day_str = datetime.now(CST).strftime("%Y-%m-%d")
    rules_path = ROOT_DIR / "config" / "policy_rules.json"
    state_path = ROOT_DIR / "state" / "policy_state.json"
    coverage={}
    journal=Journal(store)
    version,checkpoint=journal.previous("policy","collector")
    previous=checkpoint.get("scanner", _load_json(state_path,{}))
    with TemporaryDirectory() as tmp:
        draft=Path(tmp)/"scanner.json"
        _save_json(draft,previous)
        current=run_policy_cycle(rules_path=rules_path,state_path=draft,save_state=True,coverage=coverage)
        next_state=_load_json(draft,previous)
    outbox={ev["event_key"]:ev for ev in [*checkpoint.get("events",[]),*current]}
    events=list(outbox.values())
    if not dry_run:
        if not journal.save_checkpoint("policy","collector",version,{"scanner":next_state,"events":events}):
            return 1
        version+=1
    if not dry_run:
        now=datetime.now(CST)
        complete=set()
        for name,info in coverage.items():
            if info.get("status")=="ok" and info.get("oldest_at") and info.get("as_of"):
                oldest=_parse_iso(info["oldest_at"])
                latest=_parse_iso(info["as_of"])
                if oldest<=now-timedelta(minutes=30) and now-timedelta(minutes=30)<=latest<=now+timedelta(minutes=2):
                    complete.add(name)
        record_scan(store,"policy",now,complete,["policy"] if current else [])
    delivery="ok"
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
        if delivery_status(stats)!="ok":
            delivery=delivery_status(stats)
        print(f"[SaaS-Policy] role={role} stage={ev['stage']} batch={ev_batch} stats={stats}")
    if not dry_run:
        if delivery=="ok" and events:
            journal.save_checkpoint("policy","collector",version,{"scanner":next_state,"events":[]})
        store.record_heartbeat(role, "policy", f"policy:wire:{day_str}", status=delivery)
    return int(delivery!="ok")


def _in_policy_trading_window(now: datetime | None = None) -> bool:
    """Return True during A-share weekday policy window: Mon-Fri 09:00-15:30 and 18:00-21:30 CST."""
    cst = (now or datetime.now(CST)).astimezone(CST)
    if cst.weekday() >= 5:
        return False
    mins = cst.hour * 60 + cst.minute
    return 9 * 60 <= mins <= 15 * 60 + 30 or 18 * 60 <= mins <= 21 * 60 + 30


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
    if hb and hb.get("status")=="ok" and str(hb.get("batch_id") or "") == batch:
        return
    try:
        stats = dispatch_quiet_receipts(store, kind, dry_run=dry_run)
        print(f"[SaaS-Receipt] {kind} 收盘无事回执 stats={stats}", flush=True)
        if not dry_run:
            store.record_heartbeat(role, f"{market}:receipt", batch, status=delivery_status(stats))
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
    if hb and hb.get("status")=="ok" and str(hb.get("batch_id") or "") == batch:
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
            store.record_heartbeat(role, "cn:weekly", batch, status=delivery_status(stats))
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
        if hb and hb.get("status")=="ok" and str(hb.get("batch_id") or "") == batch:
            continue
        try:
            stats = dispatch_quiet_receipts(store, kind, dry_run=dry_run)
            print(f"[SaaS-Receipt] {kind} 政策线无事回执 stats={stats}", flush=True)
            if not dry_run:
                store.record_heartbeat(role, f"policy:{kind}", batch, status=delivery_status(stats))
        except Exception as exc:  # noqa: BLE001
            print(f"[SaaS-Receipt] {kind} 回执异常: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _due_index_brief_slots(now: datetime | None = None) -> list[tuple[str, str, str]]:
    """Choose the exchange's open-minus-15 or close-plus-30 minute window."""
    from src.market_sessions import ZONES, session_intervals

    ref=now or datetime.now(CST)
    if ref.tzinfo is None:
        ref=ref.replace(tzinfo=CST)
    due=[]
    for market in ("cn","us"):
        day=ref.astimezone(ZONES[market.upper()]).date()
        spans=session_intervals(market,day)
        if spans:
            starts={"pre_open":spans[0][0]-timedelta(minutes=15),"post_close":spans[-1][1]+timedelta(minutes=30)}
            due.extend((market,slot,day.isoformat()) for slot,start in starts.items()
                       if start<=ref<start+timedelta(minutes=15))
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

    evaluated = evaluate_dca_report(mode="weekly", market=session, prior_state={}, now=ref)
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
    if not dry_run:
        store.record_heartbeat(role, f"dca:brief:{session}:{slot}", batch_id, status=delivery_status(stats))
    return int(delivery_status(stats)!="ok")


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
    parser.add_argument("--role", choices=["primary", "fallback", "cloud"], default="primary")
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
        help="When --daemon is set, only poll during Mon-Fri 09:00-15:30 and 18:00-21:30 CST (sleeps quietly off-hours)",
    )
    parser.add_argument("--db", default=None, help="Explicit local SQLite path")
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
        return int(args.role == "cloud")

    from src.saas.release import authorize_runner
    store = open_saas_store(db_path=args.db)
    authorize_runner(store, args)
    day_str = _batch_day(args.market, args.mode)
    batch_id = f"{args.market}:{args.mode}:{day_str}"
    if args.market == "dca" and args.mode == "trigger":
        # 早盘（美股收盘后）与午后（A股收盘后）是两条独立批次，便于分别去重
        session=args.session or ("us" if datetime.now(CST).hour < 12 else "cn")
        batch_id = f"dca:trigger:{session}:{day_str}"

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
            receipt_key = f"receipt:{kind}" if args.role == "cloud" else f"{args.market}:receipt"
            store.record_heartbeat(args.role, receipt_key, receipt_batch_id(kind), status=delivery_status(stats))
        return int(delivery_status(stats)!="ok")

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
            window_note = "（仅工作日 09:00-15:30、18:00-21:30 CST 轮询）" if args.trading_hours_only else "（7×24 全天轮询）"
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
        return _run_policy_once(store, role=args.role, dry_run=args.dry_run)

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

    journal = Journal(store)
    pushed_path = ROOT_DIR / "state" / "sec_13f_pushed.json"
    today = datetime.now(CST).date()
    quarter_start = today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1)
    expected_period = (quarter_start - timedelta(days=1)).isoformat()

    def deliver_wave(period, wave, version, released):
        """Resume the saved message and filing versions without rebuilding the profile."""
        result = dispatch_to_subscribers(
            store=store, market="us", mode="13f", batch_id=wave["id"],
            base_title=wave["title"], public_body=wave["body"], alt_body=wave["alt"],
            signals=[SmartSignal(**item) for item in wave["signals"]], dry_run=args.dry_run,
        )
        status = delivery_status(result)
        print(f"[SaaS-13F] batch={wave['id']} coverage={wave['coverage']} delivery={status} stats={result}")
        if args.dry_run:
            return 0
        if status in {"ok", "cancelled"}:
            updated = dict(released)
            for cik, filings in wave["versions"].items():
                updated[cik] = sorted(set(released.get(cik, ())) | set(filings))
            settled = {"released": updated, "last_wave": {"id": wave["id"], "delivery": status}}
            if not journal.save_checkpoint("13f", period, version, settled):
                # Another worker may have settled this exact wave; do not
                # publish a success for a competing or unfinished checkpoint.
                _, other = journal.previous("13f", period)
                return int(other.get("last_wave") != settled["last_wave"] or status != "ok")
            written = _load_json(pushed_path, {})
            written[period] = sorted(updated)
            _save_json(pushed_path, written)
        store.record_heartbeat(args.role, "us:13f", f"us:13f:{period}",
                               status=wave["coverage"] if status == "ok" else status)
        return int(status != "ok")

    version, ledger = journal.previous("13f", expected_period)
    if ledger.get("pending"):
        return deliver_wave(expected_period, ledger["pending"], version, ledger.get("released", {}))

    base_cfg = _load_json(ROOT_DIR / "config" / "watchlist.json", {})
    cfg = merge_config_with_subscribers(base_cfg, store, "us")
    ua = os.getenv("SEC_USER_AGENT") or cfg.get("sec_user_agent", "AutomaticStockPush contact@automaticstockpush.org")
    client = SecClient(user_agent=ua)

    table_path = ROOT_DIR / "state" / "sec_13f_tables.json"
    cusip_path = ROOT_DIR / "state" / "cusip_ticker_cache.json"
    table_cache = _load_json(table_path, {})
    cusip_cache = _load_json(cusip_path, {})
    pushed_state = _load_json(pushed_path, {})
    if not isinstance(pushed_state, dict):
        pushed_state = {}
    api_key = os.getenv(str(tcfg.get("openfigi_api_key_env") or "OPENFIGI_API_KEY"), "").strip()
    mapper = CusipMapper(cusip_cache, api_key=api_key)

    profile = build_thirteen_f_profile(cfg, tcfg, client, table_cache=table_cache, mapper=mapper)
    if not args.dry_run:
        if mapper.dirty:
            save_json(str(cusip_path), mapper.cache)
        save_json(str(table_path), table_cache)

    current_required = args.role == "cloud" and not args.force
    if not profile.period or (current_required and profile.period != expected_period):
        print(f"[SaaS-13F] 未取得 {expected_period} 的有效申报，本次不新建投递批次。", file=sys.stderr)
        if not args.dry_run:
            store.record_heartbeat(args.role, "us:13f:scan", batch_id, status="coverage_gap")
        return 1
    if not args.dry_run:
        store.record_heartbeat(args.role, "us:13f:scan", batch_id, status="ok")

    period_batch = f"us:13f:{profile.period}"
    version, ledger = journal.previous("13f", profile.period)
    released = ledger.get("released", {})
    if ledger.get("pending"):
        return deliver_wave(profile.period, ledger["pending"], version, released)
    fresh_set = set(
        profile.fresh_ciks
        or [f.cik for f in profile.funds if f.period == profile.period and not f.stale and not f.error]
    )
    total_funds = max(1, int(profile.stats.get("funds_total", 0)) or len(profile.funds))
    versions={f.cik:(f.filing_versions or [f.url or f.filed or f.period]) for f in profile.funds if f.cik in fresh_set}
    # Import the old CIK marker as an acknowledged baseline; historical cards stay quiet.
    if not version and not pushed_state.get(profile.period):
        old_heartbeat = any(h.get("market") == "us:13f" and h.get("batch_id") == period_batch
                            for h in store.get_all_heartbeats())
        if old_heartbeat or journal.legacy_period_sent(period_batch):
            print(f"[SaaS-13F] {profile.period} 已有旧投递记录，缺少机构清单。请从原节点恢复 state/sec_13f_pushed.json 后核对。", file=sys.stderr)
            return 1
    if not version and isinstance(pushed_state.get(profile.period), list):
        released={c:versions.get(c,["legacy"]) for c in pushed_state[profile.period]}
        if released and not args.dry_run:
            if not journal.save_checkpoint("13f",profile.period,0,{"released":released}):
                return 1
            version=1
    already_pushed=set(released)
    new_ciks = sorted(c for c in fresh_set if c not in released or (
        "legacy" not in released[c] and set(versions[c]) - set(released[c])))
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
    is_complete = len(fresh_set)>=total_funds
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

    revisions=[c for c in new_ciks if c in already_pushed]
    changes = {c: sorted(versions[c]) for c in (sorted(fresh_set) if args.force else new_ciks)}
    fingerprint = hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()[:24]
    wave_batch = f"{period_batch}:w{len(fresh_set)}:r{fingerprint}"
    if args.force:
        # A manual resend is a distinct persisted wave. Retries reuse this ID.
        from uuid import uuid4
        wave_batch += ":manual:" + uuid4().hex
    if revisions:
        title=f"{title}｜修订申报 {len(revisions)} 家"
    coverage="ok" if is_complete else f"partial:{len(fresh_set)}/{total_funds}"
    signals=build_signals(profile,only_ciks=only_ciks) if only_ciks is not None else profile.signals
    wave={"id":wave_batch,"title":title,"body":body,"alt":alt_body,"versions":changes,
          "coverage":coverage,"threshold_met":complete_ratio>=min_complete_ratio,
          "signals":[asdict(sig) for sig in signals]}
    if not args.dry_run:
        if not journal.save_checkpoint("13f",profile.period,version,{"released":released,"pending":wave}):
            return 1
        version+=1
    return deliver_wave(profile.period, wave, version, released)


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
    if args.role == "cloud":
        hb_market = f"{args.market}:{args.mode}"
        if args.mode == "trigger" and args.session:
            hb_market += ":" + args.session
    evidence={}
    title, signals, public_body, should_send, dca_payload, alt_body = _collect_market_payload(
        market=args.market,
        mode=args.mode,
        store=store,
        lookback_days=args.lookback_days,
        enable_llm=not args.no_llm,
        price_only=eff_price_only,
        notice_pages=notice_pages,
        save_state=not args.dry_run,
        cn_seen_state=cn_seen_state,scan_evidence=evidence,session=getattr(args,"session",""),
    )
    now=datetime.now(CST)
    if args.mode=="intraday" and not args.dry_run:
        sources={"quote:"+symbol for symbol,info in evidence.get("quotes",{}).items() if info.get("status")=="ok"}
        if evidence.get("filings"):
            sources.add("filings")
        record_scan(store,args.market,now,sources,{s.ticker.upper() for s in signals} | set(evidence.get("price_hits", [])))
    def save_dca():
        if not args.dry_run and "dca" in evidence:
            session,revision,state=evidence["dca"]
            journal=Journal(store)
            if not journal.save_checkpoint("dca-trigger",session,revision,state):
                _,other=journal.previous("dca-trigger",session)
                if other!=state:
                    raise RuntimeError("DCA checkpoint changed concurrently")
    vol_snaps: dict[str, dict[str, Any]] | None = None
    watchlist_analyses = None
    if args.market in {"us", "cn"} and args.mode == "daily":
        from src.ai_brief import generate_watchlist_analyses

        active_users = store.list_active_users()
        if args.market == "us" and any(u.plan == "pro_19_9" and u.vol_monitor_enabled for u in active_users):
            vol_snaps = collect_vix_vxn_snapshots()
        analyses = generate_watchlist_analyses(
            args.market,
            active_users,
            signals,
            enable_llm=not args.no_llm,
        )
        watchlist_analyses = subscriber_notes(args.market, active_users, signals, analyses,
                                             evidence.get("spotlight_profiles", []), not args.no_llm)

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
        resume_only=not should_send,
    )
    print(f"[SaaS-Runner] role={args.role} batch={batch_id} stats={stats}", flush=True)

    status=delivery_status(stats)
    if not args.dry_run:
        if status in {"ok", "cancelled"}:
            save_dca()
            if evidence.get("data_gap"):
                status="coverage_gap"
            if args.mode=="trigger" and status in {"ok", "cancelled"}:
                Journal(store).save_checkpoint("completed",batch_id,0,{"status":"ok"})
        store.record_heartbeat(args.role, hb_market, batch_id, status=status)
        if status=="ok" and args.role == "fallback" and store.get_heartbeat("primary", args.market) is not None:
            _notify_ops(
                f"🚨 哨兵已接管补发 ({args.market.upper()} {args.mode})",
                f"批次 `{batch_id}` 已由 GitHub Actions 哨兵完成兜底补发，统计：`{stats}`",
                dry_run=args.dry_run,
            )
    return int(status!="ok")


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
            current_day = _batch_day(args.market, "intraday")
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
