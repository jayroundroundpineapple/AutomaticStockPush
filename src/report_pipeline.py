"""Remember each evidence revision independently of the scanner and of channel receipts."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, fields, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.analyzer import SmartSignal
from src.cn_analyzer import DELISTING_RISK_KWS
from src.delivery import (DeliveryQueue, archive_report, fingerprint, notification_body, now_utc,
                          read_json, save_json)
from src.watchlist_config import config_version, fast_alert_enabled, routing_settings

GROUPS = ("watchlist_signals", "non_watchlist_consensus", "opportunity_signals", "risk_signals", "elite_13f_alerts", "market_news")
LABEL = {"cn": "A股", "us": "美股"}


def market_day(market):
    # 美股早报与 A 股晚报均按北京时间向国内用户推送，统一按北京时间划分批次日期，
    # 避免北京时间下午（纽约当日凌晨）手动/补发提前占掉次日早报的批次号。
    del market
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def identity(sig):
    source_id = sig.source_id or fingerprint(sig.sec_url, sig.actor, sig.event_date,
                                              sig.filing_date, sig.action_label, sig.summary)
    return fingerprint(sig.source, sig.ticker, source_id)


def collect_records(bundle, ledger, day):
    """Group one event once; keep older facts available when a source publishes a correction."""
    found = {}
    for group in GROUPS:
        for sig in getattr(bundle, group, []):
            key = identity(sig)
            if key not in found:
                found[key] = (sig, [])
            if group not in found[key][1]:
                found[key][1].append(group)
    for key, (sig, groups) in found.items():
        data = asdict(sig)
        # The typed evidence mirrors fields already rendered by the collectors.
        # Adding it to older ledger entries must not create a new alert.
        evidence = {k: v for k, v in data.items() if k not in {"score", "is_watchlist", "signal_type", "evidence"}}
        revision = fingerprint(evidence)
        versions = ledger.setdefault(key, [])
        if versions and versions[-1]["revision"] == revision:
            versions[-1].update(groups=groups, signal=data)
            continue
        versions.append({"revision": revision, "first_seen": now_utc(), "day": day,
                         "signal": data, "groups": groups, "supersedes": len(versions),
                         "daily": "", "fast": ""})


def _signal(rec, queue=None):
    names = {f.name for f in fields(SmartSignal)}
    sig = SmartSignal(**{k: v for k, v in rec["signal"].items() if k in names})
    labels = []
    if rec.get("supersedes"):
        labels.append("资料更新")
    if queue and rec["fast"]:
        labels.append("已发快讯（渠道受理）" if queue.accepted(rec["fast"]) else "快讯已登记")
    if labels:
        sig = replace(sig, summary="【" + " · ".join(labels) + "】" + sig.summary)
    return sig


def _card(market, sig):
    if market == "cn":
        from src.cn_summarizer import _format_cn_card
        return "\n".join(_format_cn_card(sig))
    from src.llm_summarizer import _format_signal_card
    return "\n".join(_format_signal_card(sig))


def is_cn_delisting_notice(signal_data: dict) -> bool:
    """A-share delisting risk notices (终止上市/退市风险) are no longer pushed to subscribers."""
    if signal_data.get("source") != "CN_NOTICE":
        return False
    label = str(signal_data.get("action_label") or "")
    return label.startswith("风险公告（") and any(k in label for k in DELISTING_RISK_KWS)


def _quiet_hours(cfg):
    # Times are local to the reader. A block may span midnight.
    quiet = routing_settings(cfg).get("quiet_hours")
    if not quiet:
        return False
    now = datetime.now(ZoneInfo(quiet.get("zone", "Asia/Shanghai"))).strftime("%H:%M")
    start, end = quiet["start"], quiet["end"]
    return start <= now < end if start <= end else (now >= start or now < end)


def _fast_groups(rows, cfg, day):
    batches = defaultdict(list)
    quiet = _quiet_hours(cfg)
    settings = routing_settings(cfg)
    threshold = int(settings.get("min_score", 85))
    gap = int(settings.get("group_minutes", 15))
    cutoff = (datetime.fromisoformat(now_utc()) - timedelta(minutes=gap)).isoformat()
    recent = {(r["signal"]["ticker"], r["signal"]["source"]) for _, r in rows
              if r.get("fast_at", "") > cutoff}
    for ref, rec in rows:
        s = rec["signal"]
        group = (s["ticker"], s["source"])
        carry = rec.get("held_in_quiet") and rec["day"] == (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        if (rec["day"] != day and not carry) or rec["fast"] or rec["daily"] or not fast_alert_enabled(cfg, s["ticker"]):
            continue
        if s["score"] < (70 if s["is_watchlist"] else threshold) or not s["sec_url"]:
            continue
        if quiet:
            rec["held_in_quiet"] = True
            continue
        if group in recent and not rec.get("supersedes"):
            continue
        batches[group].append((ref, rec))
    return batches


def _daily_body(bundle, rows, queue, market, summarizer, enable_llm):
    groups = {g: [] for g in GROUPS if hasattr(bundle, g)}
    signals = []
    for _, record in rows:
        sig = _signal(record, queue)
        signals.append(sig)
        for g in record["groups"]:
            if g in groups:
                groups[g].append(sig)
    bundle = replace(bundle, **groups, stats=dict(bundle.stats))
    for group, count in (("watchlist_signals", "watchlist_hits"), ("risk_signals", "risks"),
                         ("opportunity_signals", "opportunities"), ("non_watchlist_consensus", "non_watchlist_consensus")):
        bundle.stats[count] = len(groups.get(group, []))
    body, engine = summarizer(bundle, mode="daily", enable_llm=enable_llm)
    # Summary sections may rank only the top three; keep each other distinct fact accessible.
    missing = [_card(market, s) for s in signals if s.summary and s.summary not in body]
    if missing:
        body += "\n\n### 其余事件与时间明细\n\n" + "\n\n".join(missing)
    return body, engine


def process_bundle(market, mode, cfg, bundle, state_dir, reports_dir, local_config,
                   summarizer, preview=False, enable_llm=True, day=None, replay=False, require_ai=False):
    day = day or market_day(market)
    path = Path(state_dir) / f"{market}_events.json"
    ledger = {} if preview and replay else read_json(path, {})
    queue = DeliveryQueue(state_dir, market, local_config)
    intent_path = Path(state_dir) / f"{market}_report_intent.json"

    def finish(intent):
        batch, kind, report_day = intent["batch"], intent["kind"], intent["day"]
        body = intent["body"]
        engine = intent.get("engine", "unknown")
        if require_ai and engine not in {"gemini", "deepseek"}:
            raise RuntimeError("本次要求 AI 解读，待发内容没有可确认的模型来源")
        record = queue.enqueue(batch, intent["title"], notification_body(body, market, report_day, kind, batch),
                               kind=kind, metadata={"events": intent["events"],
                                                    "config_version": intent["version"], "report": body,
                                                    "summary_engine": engine})
        archive_report(reports_dir, market, report_day, kind, batch, record["metadata"]["report"])
        for ref in record["metadata"]["events"]:
            key, rev = ref.split("/", 1)
            for rec in reversed(ledger.get(key, [])):
                if rec["revision"] == rev:
                    rec["daily" if kind == "daily" else "fast"] = batch
                    if kind == "intraday":
                        rec.setdefault("fast_at", record["created_at"])
                    break
        save_json(path, ledger)
        intent_path.unlink(missing_ok=True)

    if not preview and intent_path.exists():
        finish(read_json(intent_path, {}))
    collect_records(bundle, ledger, day)
    if not preview:
        save_json(path, ledger)  # Only then may the scanner advance its source cursors.
    rows = [(f"{key}/{history[-1]['revision']}", history[-1]) for key, history in ledger.items()]
    if market == "cn":
        rows = [(key, rec) for key, rec in rows if not is_cn_delisting_notice(rec["signal"])]
    rows.sort(key=lambda row: (row[1]["signal"]["score"], row[1]["signal"]["value_usd"]), reverse=True)

    def publish(batch, title, body, selected, engine):
        if require_ai and engine not in {"deepseek", "gemini"}:
            raise RuntimeError("未取得有效的 AI 解读，本次通知尚未登记投递")
        if preview:
            print(title + "\n" + body)
            return
        intent = {"batch": batch, "kind": mode, "day": day, "title": title, "body": body,
                  "events": [key for key, _ in selected], "version": config_version(cfg), "engine": engine}
        save_json(intent_path, intent)
        finish(intent)

    if mode == "daily":
        batch = f"{market}:daily:{day}"
        rows_for_daily = [(k, r) for k, r in rows if not r["daily"] or preview and r["daily"] == batch]
        existing = read_json(queue.path(batch), None) if not preview else None
        if existing:
            # A restart after enqueue uses precisely the original membership. Later arrivals roll forward.
            if require_ai and existing["metadata"].get("summary_engine") not in {"deepseek", "gemini"}:
                raise RuntimeError("已有批次未记录有效 AI 解读，不能作为本次 AI 通知投递")
            archive_report(reports_dir, market, day, mode, batch, existing["metadata"]["report"])
        else:
            body, engine = _daily_body(bundle, rows_for_daily, queue, market, summarizer, enable_llm)
            count = sum("watchlist_signals" in rec["groups"] for _, rec in rows_for_daily)
            title = f"{LABEL[market]}{'晚报' if market == 'cn' else '早报'}｜自选 {count} 项更新 · {day}"
            if market == "cn" and engine in {"deepseek", "gemini"}:
                title = f"A股晚报｜AI 解读买卖与影响 · {day}"
            publish(batch, title, body, rows_for_daily, engine)
    else:
        grouped = _fast_groups(rows, cfg, day)
        for selected in list(grouped.values())[:8]:
            first = _signal(selected[0][1])
            title = f"{LABEL[market]}｜{first.company or first.ticker} {first.action_label or first.source_label}"
            if len(selected) > 1:
                title += f" · {len(selected)} 项"
            signals = [_signal(rec) for _, rec in selected]
            if market == "cn":
                from src.cn_summarizer import compact_cn_intraday
                use_ai = enable_llm and not cfg.get("fast_channel", {}).get("skip_llm_in_intraday", False)
                body, engine = compact_cn_intraday(signals, enable_llm=use_ai)
            else:
                body = "\n\n".join(_card(market, s) for s in signals)
                engine = "template"
            batch = f"{market}:intraday:{fingerprint(sorted(key for key, _ in selected))}"
            publish(batch, title, body, selected, engine)
        if not preview:
            save_json(path, ledger)
        if not grouped:
            print(f"[{market}] 暂无需要立即提醒的新增事件")
    return queue
