"""Quiet receipts（无事回执）：让订阅者分清「系统挂了」和「市场真没事」。

付费用户流失最快的时刻不是错过行情，而是整整一天没收到任何消息——他无法判断是
管线断了还是今天确实没有值得提醒的事。这里在每个时段收尾补一条「无事回执」：

  - close_cn   A 股收盘后（15:00 之后 2 小时内）自选无异动
  - close_us   美股收盘后（美东 16:00 之后 2 小时内）隔夜自选无触发
  - policy_day A 股政策窗口收尾（15:30 之后）今日无一级政策

三条规则同样重要：
  1. 只发给「本时段一条真实消息都没收到」的用户，避免和真实信号重复刷屏；
  2. 内容里必须写清「扫描了什么、覆盖哪段时间、结论是没有」——空话没有安抚作用；
  3. 靠 delivery_logs 唯一键幂等，多条 cron 重试、主节点与哨兵同时跑都不会重复。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from src.notifier import fragments, send_fragment
from src.saas.dispatcher import _expiry_footer, build_target_for_user, _pace, target_identity, with_store_quota
from src.saas.dispatch_journal import Journal
from src.saas.dispatcher import live_authorizer, inactive_recipients
from src.saas.delivery_scope import captured_scope, symbol_set
from src.saas.scan_coverage import windows, read_evidence, quality
from src.saas.store import SqliteSaasStore, SupabaseSaasStore, Subscriber, _iso, _utc_now

CST = timezone(timedelta(hours=8))
US_EASTERN = ZoneInfo("America/New_York")

KINDS: dict[str, dict[str, str]] = {
    "close_cn": {"market": "cn", "prefix": "cn:receipt", "label": "A股收盘回执"},
    "close_us": {"market": "us", "prefix": "us:receipt", "label": "美股收盘回执"},
    "policy_day": {"market": "cn", "prefix": "policy:receipt", "label": "政策线日间回执"},
    "policy_night": {"market": "cn", "prefix": "policy:night:receipt", "label": "政策线夜间回执"},
}

POLICY_KINDS = ("policy_day", "policy_night")

# 收盘后多久之内允许补发回执（分钟）：太早没意义，太晚就成了第二天的噪音
RECEIPT_WINDOW_START_MIN = 2
RECEIPT_WINDOW_END_MIN = 120


def _market_symbols(user: Subscriber, market: str, urgent_only: bool = False) -> list[str]:
    out: list[str] = []
    for w in user.watchlists:
        if w.get("market") != market:
            continue
        if urgent_only and int(w.get("urgent") or 0) != 1:
            continue
        sym = str(w.get("symbol") or "").strip().upper()
        if sym and sym not in out:
            out.append(sym)
    return out


def session_close_cst(market: str, now: datetime | None = None) -> datetime | None:
    """最近一次（<= now）收盘时间，统一换算成 CST。周末自动回退到上一个交易日。"""
    ref = now or datetime.now(CST)
    if market not in {"us","cn"}:
        return None
    spans = windows("close_"+market,ref)
    return spans[-1][1].astimezone(CST) if spans else None


def in_receipt_window(market: str, now: datetime | None = None) -> bool:
    """当前是否处于「刚收盘、该发无事回执」的窗口内。"""
    close = session_close_cst(market, now)
    if close is None:
        return False
    ref = (now or datetime.now(CST)).astimezone(CST)
    minutes = (ref - close).total_seconds() / 60
    return RECEIPT_WINDOW_START_MIN <= minutes <= RECEIPT_WINDOW_END_MIN


def in_policy_receipt_window(now: datetime | None = None) -> bool:
    """政策窗口 15:30 收尾之后的补发窗口（15:32-16:30，仅工作日）。"""
    ref = (now or datetime.now(CST)).astimezone(CST)
    if ref.weekday() >= 5:
        return False
    mins = ref.hour * 60 + ref.minute
    return 15 * 60 + 32 <= mins <= 16 * 60 + 30


def in_policy_night_receipt_window(now: datetime | None = None) -> bool:
    """晚间政策窗口 21:30 收尾之后的补发窗口（21:32-22:30，仅工作日）。"""
    ref = (now or datetime.now(CST)).astimezone(CST)
    if ref.weekday() >= 5:
        return False
    mins = ref.hour * 60 + ref.minute
    return 21 * 60 + 32 <= mins <= 22 * 60 + 30


def policy_window_start(kind: str, now: datetime | None = None) -> datetime:
    """回执所覆盖窗口的起点（回执只反映这个窗口内「有没有事」）。"""
    ref = (now or datetime.now(CST)).astimezone(CST)
    if kind == "policy_night":
        return ref.replace(hour=18, minute=0, second=0, microsecond=0)
    if kind == "policy_day":
        return ref.replace(hour=9, minute=30, second=0, microsecond=0)
    return ref.replace(hour=0, minute=0, second=0, microsecond=0)


def build_quiet_receipt(
    user: Subscriber,
    kind: str,
    now: datetime | None = None,
    renew_url: str = "",
    evidence: str = "gap",
) -> tuple[str, str] | None:
    """Build the (title, body) of a quiet receipt; None when this user is out of scope."""
    spec = KINDS.get(kind)
    if spec is None:
        raise ValueError(f"未知回执类型: {kind}")
    market = spec["market"]
    ref = (now or datetime.now(CST)).astimezone(CST)
    day = ref.strftime("%m-%d")
    date_full = ref.strftime("%Y-%m-%d")

    if not user.is_active(now=ref):
        return None
    symbols = _market_symbols(user,market)
    if kind in POLICY_KINDS and not user.policy_alert_enabled or kind not in POLICY_KINDS and not symbols:
        return None
    label=spec["label"]
    spans=windows(kind,ref)
    times="、".join(f"{a:%m-%d %H:%M}–{b:%H:%M %Z}" for a,b in spans)
    if evidence=="quiet":
        result={"policy_day":"日间无一级政策","policy_night":"今晚无重大政策",
                "close_cn":"自选无异动","close_us":"自选无触发"}[kind]
        conclusion="登记的各采集时点均有范围内来源记录，没有匹配到提醒条件。"
    elif evidence in {"failed","hit"}:
        result="发现命中，投递待核对"
        conclusion="本时段存在匹配记录。尚未确认收齐提醒，请核对投递记录。"
    else:
        result="扫描覆盖待核验"
        conclusion="部分时点或来源缺少完整记录，目前无法确认该时段是否有信号。"
    title=f"{day} {label}｜{result}"
    lines=[f"# {label}（{date_full}）", "", f"- **观察时段**：{times}",
           f"- **监测范围**：{'、'.join(symbols) if kind not in POLICY_KINDS else '东方财富、新浪财经'}",
           f"- **核对结果**：{conclusion}"]
    footer = _expiry_footer(user, renew_url, now=ref)
    if footer:
        lines += ["", footer]
    return title, "\n".join(lines)


def dispatch_quiet_receipts(
    store: SqliteSaasStore | SupabaseSaasStore,
    kind: str,
    dry_run: bool = False,
    now: datetime | None = None,
    renew_url: str = "",
) -> dict[str, int]:
    """Fan out quiet receipts to subscribers who heard nothing this session."""
    import os

    spec = KINDS.get(kind)
    if spec is None:
        raise ValueError(f"未知回执类型: {kind}")
    market = spec["market"]
    ref_now = _utc_now(now)
    cst_now = ref_now.astimezone(CST)
    day = cst_now.strftime("%Y-%m-%d")
    batch_id = f"{spec['prefix']}:{day}"
    spans, observations = read_evidence(store, kind, ref_now)
    in_window = bool(spans and spans[-1][1] <= ref_now <= spans[-1][1] + timedelta(hours=2))
    since_iso = _iso(spans[0][0].astimezone(timezone.utc)) if spans else ""
    end_iso = _iso(ref_now)
    journal = Journal(store)
    renew = renew_url or os.getenv("SAAS_RENEW_URL", "").strip()
    active = store.list_active_users(now=ref_now)
    users = active if dry_run else [*active, *inactive_recipients(store, market, "receipt", active)]
    totals = dict(active_users=len(active), sent_parts=0, skipped_quiet=0, skipped_locked=0,
                  failed_parts=0, unknown_parts=0, pending_parts=0, cancelled_parts=0, no_channel=0)
    for user in users:
        target = build_target_for_user(user)
        destination = target_identity(target) if target else None
        if not dry_run:
            for row in journal.rows("dispatch_manifests", dict(user_id=user.id, market=market, mode="receipt", unfinished=1)):
                key = dict(user_id=user.id, market=market, batch_id=row["batch_id"])
                result = journal.send(key, "receipt", ref_now, destination, None, audit_only=True,
                                      authorize=live_authorizer(store,user,destination),clock=lambda:_utc_now(now))
                totals["cancelled_parts"] += result["cancelled_parts"]
                totals["unknown_parts"] += result["unknown_parts"]
        if not in_window or not user.is_active(ref_now):
            continue
        if target is None:
            totals["no_channel"] += 1
            continue
        if kind in POLICY_KINDS:
            if not bool(user.policy_alert_enabled):
                totals["skipped_quiet"] += 1
                continue
        elif not _market_symbols(user, market):
            # 没有该市场自选，日报已经覆盖「今天没事」，不必再补一条回执
            totals["skipped_quiet"] += 1
            continue
        evidence=quality(kind,user,observations)
        history=journal.session_deliveries(user.id,market,since_iso,end_iso)
        relevant=[statuses for batch,statuses in history
                  if ":receipt" not in batch and (kind in POLICY_KINDS) == batch.startswith("policy:")]
        if any(statuses-{"accepted"} for statuses in relevant):
            evidence="failed"
        elif any("accepted" in statuses for statuses in relevant):
            totals["skipped_quiet"] += 1
            continue

        built = build_quiet_receipt(user, kind, now=ref_now, renew_url=renew,evidence=evidence)
        if built is None:
            totals["skipped_quiet"] += 1
            continue
        title, body = built
        parts=fragments(target.channel,title,body)
        if dry_run:
            totals["sent_parts"]+=len(parts)
            continue
        key=dict(user_id=user.id,market=market,batch_id=batch_id)
        totals["skipped_locked"]+=journal.register(key,"receipt",ref_now,[("report",None)],lambda _: parts,
                                                 target_identity(target),journal.legacy(key),
                scope=lambda _: captured_scope(user, market, "receipt", target_identity(target), ref_now,
                                               policy=kind in POLICY_KINDS,
                                               symbols=() if kind in POLICY_KINDS else symbol_set(user,market)))
        def send(title,body,verify):
            with_store_quota(store, _pace, target)
            verify()
            return send_fragment(target,title,body,market)
        progress=journal.send(key,"receipt",ref_now,target_identity(target),send,
                              authorize=live_authorizer(store,user,target_identity(target)),clock=lambda:_utc_now(now))
        for name,value in progress.items():
            totals[name]=totals.get(name,0)+value
    return totals


def receipt_batch_id(kind: str, now: datetime | None = None) -> str:
    day = _utc_now(now).astimezone(CST).strftime("%Y-%m-%d")
    return f"{KINDS[kind]['prefix']}:{day}"
