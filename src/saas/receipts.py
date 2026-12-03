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
from src.saas.dispatcher import _expiry_footer, _part_hash, build_target_for_user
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
    ref = (now or datetime.now(CST)).astimezone(CST)
    if market == "cn":
        cand = ref.replace(hour=15, minute=0, second=0, microsecond=0)
        while cand.weekday() >= 5 or cand > ref:
            cand -= timedelta(days=1)
        return cand
    if market == "us":
        et = ref.astimezone(US_EASTERN)
        cand_et = et.replace(hour=16, minute=0, second=0, microsecond=0)
        while cand_et.weekday() >= 5 or cand_et > et:
            cand_et -= timedelta(days=1)
        return cand_et.astimezone(CST)
    return None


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
) -> tuple[str, str] | None:
    """Build the (title, body) of a quiet receipt; None when this user is out of scope."""
    spec = KINDS.get(kind)
    if spec is None:
        raise ValueError(f"未知回执类型: {kind}")
    market = spec["market"]
    ref = (now or datetime.now(CST)).astimezone(CST)
    day = ref.strftime("%m-%d")
    date_full = ref.strftime("%Y-%m-%d")

    if kind in POLICY_KINDS:
        if not bool(user.policy_alert_enabled):
            return None
        if kind == "policy_day":
            title = f"🏛️ {day} 政策线回执｜日间无一级政策"
            lines = [
                f"# 🏛️ 政策线回执（{date_full} 日间）",
                "",
                f"- **监听时段**：{date_full} 09:30–15:30，东方财富 + 新浪财经双源，5 分钟一轮",
                "- **日间结论**：没有出现**一级政策**（重要会议、部委发文）或资金确认信号，"
                "**没有需要提醒你的政策**。",
                "- **下一个窗口**：今晚 18:00–21:30 继续监听，出现重大政策立即快讯。",
                "",
                "> 这条是「无事回执」：政策线在正常跑，只是日间没有值得打扰你的政策。",
            ]
        else:
            title = f"🏛️ {day} 政策线回执｜今晚无重大政策"
            lines = [
                f"# 🏛️ 政策线回执（{date_full} 夜间）",
                "",
                f"- **监听时段**：{date_full} 18:00–21:30，东方财富 + 新浪财经双源，5 分钟一轮",
                "- **今晚结论**：没有出现**重大政策**（会议通稿、部委发文、央地新政）或资金确认信号，"
                "**没有需要提醒你的政策**。",
                "- **下一个窗口**：明日 09:30 继续监听。",
                "",
                "> 这条是「无事回执」：政策线在正常跑，只是今晚没有值得打扰你的政策，可以安心休息。",
            ]
    else:
        syms = _market_symbols(user, market)
        if not user.is_active(now=ref):
            return None
        urgent = _market_symbols(user, market, urgent_only=True)
        if kind == "close_cn":
            if not syms:
                return None
            title = f"✅ {day} A股收盘回执｜自选无异动"
            lines = [
                f"# ✅ A股收盘回执（{date_full}）",
                "",
                f"- **自选扫描**：{'、'.join(f'`{s}`' for s in syms)}（共 {len(syms)} 只）",
                "- **覆盖时段**：09:30–15:00，行情每 90 秒一轮、公告每 5 分钟一次全量扫描",
            ]
            if urgent:
                lines.append(f"- **盘中急跌提醒**：{'、'.join(f'`{s}`' for s in urgent)} 已开启，今日未触发")
            lines += [
                "- **今日结论**：没有达到提醒阈值的公告或异动，**今天没有需要提醒你的信号**。",
                "",
                "> 这条是「无事回执」：系统正常在跑，只是没有值得打扰你的事。"
                "下一个交易日 09:30 继续盯盘，17:30 照常发每日汇总。",
            ]
        else:  # close_us
            if not syms:
                return None
            title = f"✅ {day} 美股收盘回执｜自选无触发"
            lines = [
                f"# ✅ 美股收盘回执（{date_full}）",
                "",
                "- **覆盖时段**：昨夜 22:30 – 今晨 05:00（美东 09:30–16:00 全时段）",
                f"- **自选扫描**：{'、'.join(f'`{s}`' for s in syms)}（共 {len(syms)} 只）",
            ]
            if urgent:
                lines.append(f"- **盘中急跌提醒**：{'、'.join(f'`{s}`' for s in urgent)} 已开启，隔夜未触发")
            lines += [
                "- **今日结论**：无新增 8-K / 13F 触发项，自选未出现急跌或异常放量，"
                "**今天没有触发提醒**。",
                "",
                "> 这条是「无事回执」：美股盘中每 90 秒轮询一次，今天没有值得打扰你的异动。"
                "每日汇总照常在北京时间 09:17 发送。",
            ]

    footer = _expiry_footer(user, renew_url, now=ref)
    if footer:
        lines += ["", footer]
    return title, "\n".join(lines)


def _already_notified(
    store: SqliteSaasStore | SupabaseSaasStore,
    user: Subscriber,
    kind: str,
    since_iso: str,
) -> bool:
    """本时段是否已经收到过真实消息（回执自身不计入）。"""
    market = KINDS[kind]["market"]
    if kind in POLICY_KINDS:
        return store.has_delivery_since(user.id, market, since_iso, batch_like="policy:*")
    return store.has_delivery_since(user.id, market, since_iso, batch_not_like="*:receipt*")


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
    # 政策回执只反映「本窗口内」有没有政策，不能用当天 0 点当起点，否则早间政策会吞掉晚间回执
    since_iso = _iso(policy_window_start(kind, cst_now) if kind in POLICY_KINDS else cst_now.replace(hour=0, minute=0, second=0, microsecond=0))
    renew = renew_url or os.getenv("SAAS_RENEW_URL", "").strip()

    totals = {
        "active_users": 0,
        "sent_parts": 0,
        "skipped_quiet": 0,
        "skipped_locked": 0,
        "failed_parts": 0,
        "no_channel": 0,
    }
    for user in store.list_active_users(now=ref_now):
        totals["active_users"] += 1
        target = build_target_for_user(user)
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
        if _already_notified(store, user, kind, since_iso):
            totals["skipped_quiet"] += 1
            continue

        built = build_quiet_receipt(user, kind, now=ref_now, renew_url=renew)
        if built is None:
            totals["skipped_quiet"] += 1
            continue
        title, body = built
        for frag_title, frag_body in fragments(target.channel, title, body):
            phash = _part_hash(frag_title, frag_body)
            if dry_run:
                totals["sent_parts"] += 1
                continue
            if not store.claim_delivery_lock(user.id, batch_id, market, phash, now=ref_now):
                totals["skipped_locked"] += 1
                continue
            receipt = send_fragment(target, frag_title, frag_body, market)
            status = receipt.status if receipt.status in {"accepted", "retry", "failed"} else "failed"
            store.update_delivery_status(user.id, batch_id, market, phash, status, receipt.code, now=ref_now)
            if status == "accepted":
                totals["sent_parts"] += 1
            else:
                totals["failed_parts"] += 1
    return totals


def receipt_batch_id(kind: str, now: datetime | None = None) -> str:
    day = _utc_now(now).astimezone(CST).strftime("%Y-%m-%d")
    return f"{KINDS[kind]['prefix']}:{day}"
