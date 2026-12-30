"""Multi-tenant inverted-index router, 9.9/19.9 tier renderer, expiry reminder, and idempotent dispatcher."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import threading
import time
from typing import Any

from src.saas.dispatch_journal import Journal, MANIFESTS
from src.saas.delivery_scope import captured_scope, cancellation_reason, symbol_set
from src.analyzer import SmartSignal
from src.notifier import PUSHPLUS_ENDPOINT, Receipt, Target, _split_utf8_bytes, card_blocks, fragments, send_fragment
from src.providers.volatility import render_volatility_card
from src.saas.store import reuse_sqlite, PLAN_LIMITS, SqliteSaasStore, Subscriber, SupabaseSaasStore, _utc_now
from src.v1_format import (
    UNIFIED_DISCLAIMER,
    evidence_emoji_for_source,
    mmdd_from_iso,
    normalize_time_token,
    split_leading_v1_header,
)

DISCLAIMER_LINE = UNIFIED_DISCLAIMER

CST = timezone(timedelta(hours=8))

_WECOM_PACE_LOCK = threading.Lock()
_WECOM_SENT_TS: dict[str, list[float]] = {}
_WECOM_MAX_PER_MIN = 18
_WECOM_RETRY_SLEEP_SEC = 16.0
_QUOTA_STORE = ContextVar("dispatch_quota_store", default=None)
_SUBMIT_GUARD = ContextVar("dispatch_submit_guard", default=None)


def _pace(target: Target) -> None:
    """Rate-limit WeCom webhook calls (<20/min) and retry once on retryable throttle receipts."""
    if target.channel == "wecom" and _WECOM_MAX_PER_MIN > 0:
        store = _QUOTA_STORE.get()
        if store is not None:
            journal = Journal(store)
            while True:
                version, old = journal.previous("quota:wecom", target_identity(target))
                now = time.time()
                history = [t for t in old.get("times", []) if now - t < 61]
                if len(history) >= _WECOM_MAX_PER_MIN:
                    time.sleep(max(0.2, min(62, 61.5 - (now - history[0]))))
                elif journal.save_checkpoint("quota:wecom", target_identity(target), version, {"times": [*history, now]}):
                    return
        while True:
            wait_sec = 0.0
            with _WECOM_PACE_LOCK:
                now_ts = time.monotonic()
                hist = [t for t in _WECOM_SENT_TS.get(target.url, []) if now_ts - t < 61.0]
                if len(hist) >= _WECOM_MAX_PER_MIN:
                    wait_sec = max(0.2, 61.5 - (now_ts - hist[0]))
                else:
                    hist.append(now_ts)
                    _WECOM_SENT_TS[target.url] = hist
            if wait_sec <= 0:
                break
            time.sleep(min(wait_sec, 62.0))

def target_identity(target):
    identity = "\x00".join([target.channel, target.url, target.token, target.chat])
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def with_store_quota(store, sender, *args, authorize=None):
    context = _QUOTA_STORE.set(store)
    guard_context = _SUBMIT_GUARD.set(authorize)
    try:
        return sender(*args)
    finally:
        _SUBMIT_GUARD.reset(guard_context)
        _QUOTA_STORE.reset(context)


def _send_with_pacing(target: Target, title: str, body: str, market: str) -> Receipt:
    _pace(target)
    if guard := _SUBMIT_GUARD.get():
        guard()
    receipt = send_fragment(target, title, body, market)
    if receipt.status == "retry":
        if _WECOM_RETRY_SLEEP_SEC > 0:
            time.sleep(_WECOM_RETRY_SLEEP_SEC)
        _pace(target)
        if guard := _SUBMIT_GUARD.get():
            guard()
        receipt = send_fragment(target, title, body, market)
    return receipt


def _cst_day_tag(now: datetime) -> tuple[str, str]:
    """返回（北京时间当日 0 点的 UTC ISO 字符串, YYYY-MM-DD）。"""
    local = now.astimezone(CST) if now.tzinfo else now.replace(tzinfo=timezone.utc).astimezone(CST)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).replace(microsecond=0).isoformat(), start.date().isoformat()


def _part_hash(title: str, body: str) -> str:
    raw = f"{title}\n{body}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _norm_ticker(market: str, ticker: str) -> str:
    sym = str(ticker or "").strip().upper()
    return sym.replace(".", "-") if market == "us" else sym


def _signal_part_hash(sig: SmartSignal) -> str:
    mkt = "cn" if str(sig.source).startswith("CN_") else "us"
    norm_sym = _norm_ticker(mkt, sig.ticker)
    if sig.source in {"PRICE_ANOMALY", "CN_PRICE_ANOMALY"} and sig.source_id:
        # 盘中价格异动的 price/summary 每 90 秒都会跳动，必须只按 source_id（含标的+交易日+方向）去重，
        # 否则每轮报价微调都会算出新 hash，导致 90 秒循环刷屏。
        identity_fields: tuple[str, ...] = (sig.source, norm_sym, sig.source_id)
    else:
        identity_fields = (
            sig.source,
            norm_sym,
            sig.source_id,
            sig.event_date,
            sig.filing_date,
            sig.actor,
            sig.action_label,
            sig.summary,
        )
    raw = "|".join(str(x or "") for x in identity_fields).encode("utf-8")
    return "sig:" + hashlib.sha256(raw).hexdigest()[:16]


def _safe_markdown_excerpt(body: str, max_chars: int = 900) -> str:
    """Truncate Markdown along card/line boundaries without slicing mid-link."""
    text = (body or "").strip()
    if len(text) <= max_chars:
        return text
    acc: list[str] = []
    used = 0
    for block in card_blocks(text):
        if acc and used + len(block) > max_chars:
            break
        if not acc and len(block) > max_chars:
            lines = block.splitlines()
            for ln in lines:
                if acc and used + len(ln) + 1 > max_chars:
                    break
                if not acc and len(ln) > max_chars:
                    return ln[:max_chars].rstrip()
                acc.append(ln + "\n")
                used += len(ln) + 1
            break
        acc.append(block)
        used += len(block)
    return "".join(acc).rstrip()


def merge_config_with_subscribers(
    base_cfg: dict[str, Any],
    store: SqliteSaasStore | SupabaseSaasStore,
    market: str,
    now: datetime | None = None,
    *, watches=None,
) -> dict[str, Any]:
    """Return a copy of scanner config whose watchlist includes the union of all active Pro users' symbols."""
    cfg = deepcopy(base_cfg)
    wl = cfg.setdefault("watchlist", {})
    if watches is None:
        extra_syms = store.merged_watchlist_symbols(market, now=now)
        extra_spotlights = store.merged_spotlight_symbols(now=now) if market == "us" and hasattr(store, "merged_spotlight_symbols") else set()
    else:
        extra_syms = {w["symbol"] for w in watches}
        extra_spotlights = {w["symbol"] for w in watches if market == "us" and w.get("spotlight")}
    if not extra_syms and not extra_spotlights:
        return cfg

    if market == "us":
        existing = [_norm_ticker("us", t) for t in wl.get("core_tickers", [])]
        seen = set(existing)
        for sym in sorted(extra_syms | extra_spotlights):
            norm = _norm_ticker("us", sym)
            if norm and norm not in seen:
                existing.append(norm)
                seen.add(norm)
        wl["core_tickers"] = existing

        if extra_spotlights:
            spot_list = [_norm_ticker("us", t) for t in wl.get("spotlight_tickers", [])]
            spot_seen = set(spot_list)
            for sym in sorted(extra_spotlights):
                norm = _norm_ticker("us", sym)
                if norm and norm not in spot_seen:
                    spot_list.append(norm)
                    spot_seen.add(norm)
            wl["spotlight_tickers"] = spot_list
    elif market == "cn":
        existing_stocks: list[dict[str, Any]] = list(wl.get("core_stocks", []))
        seen_codes = {str(s.get("code") or "").strip() for s in existing_stocks}
        for sym in sorted(extra_syms):
            if sym not in seen_codes:
                existing_stocks.append({"code": sym, "name": sym, "sector": "订阅自选"})
                seen_codes.add(sym)
        wl["core_stocks"] = existing_stocks
    return cfg


def build_target_for_user(user: Subscriber) -> Target | None:
    """Convert a decrypted subscriber channel binding into a notifier Target."""
    ctype = (user.channel_type or "").strip().lower()
    val = (user.channel_target or "").strip()
    if not ctype or not val:
        return None
    if ctype == "pushplus":
        return Target("pushplus", PUSHPLUS_ENDPOINT, token=val)
    if ctype in {"feishu", "wecom", "bark"}:
        return Target(ctype, val)
    return None


def _format_personal_signal(sig: SmartSignal, fallback_day: str = "") -> str:
    day = normalize_time_token(sig.event_date or sig.filing_date or "", fallback_date=fallback_day)
    when = f"{sig.period_start} ~ {day}" if sig.period_start and sig.event_date and sig.period_start != sig.event_date else day
    if sig.filing_at:
        when = f"{when}｜披露 {sig.filing_at}"
    link = f" · [查看原文]({sig.sec_url})" if sig.sec_url else ""
    label = sig.action_label or sig.source_label or sig.source
    ev_emoji = evidence_emoji_for_source(sig.source)
    return f"- {ev_emoji} **{sig.ticker} {sig.company}**｜`{label}`（`{when}`）\n  - {sig.actor}：{sig.summary}{link}"


def _expiry_footer(user: Subscriber, renew_url: str, now: datetime | None = None) -> str:
    days_left = user.days_remaining(now=now)
    if days_left > 3:
        return ""
    if days_left <= 1:
        hint = f"⏳ **订阅即将到期提醒**：您的订阅剩余不足 **1 天**，到期后将自动暂停推送（自选配置为您保留）。"
    else:
        hint = f"⏳ **续费提醒**：您的订阅剩余 **{days_left} 天**到期。"
    if renew_url:
        hint += f" [点此获取续费卡密]({renew_url})"
    return hint


def _dedupe_signals(signals: list[SmartSignal]) -> list[SmartSignal]:
    out: list[SmartSignal] = []
    seen: set[str] = set()
    for sig in signals:
        key = _signal_part_hash(sig)
        if key not in seen:
            seen.add(key)
            out.append(sig)
    return out


class SignalIndex:
    """Normalize and hash each signal once for a full subscriber fan-out."""

    def __init__(self, market, signals):
        self.by_symbol = {}
        for order, signal in enumerate(_dedupe_signals(signals)):
            symbol = _norm_ticker(market, signal.ticker)
            self.by_symbol.setdefault(symbol, []).append((order, signal))

    def match(self, symbols):
        rows = [row for symbol in symbols for row in self.by_symbol.get(symbol, ())]
        rows.sort(key=lambda row: row[0])
        return [signal for _, signal in rows]


def _match_user_signals(
    user: Subscriber,
    market: str,
    signals: list[SmartSignal],
    urgent_only: bool = False,
) -> list[SmartSignal]:
    if market not in {"us", "cn"}:
        return []
    syms = {
        _norm_ticker(market, str(w["symbol"]))
        for w in user.watchlists
        if w.get("market") == market and (not urgent_only or int(w.get("urgent") or 0) == 1)
    }
    if not syms:
        return []
    if isinstance(signals, SignalIndex):
        return signals.match(syms)
    matched = [s for s in signals if _norm_ticker(market, s.ticker) in syms]
    return _dedupe_signals(matched)


def _append_dca_footer(chosen_title: str, chosen_body: str, user: Subscriber, renew_url: str, now: datetime | None) -> tuple[str, str]:
    sections = [chosen_body.rstrip()]
    if DISCLAIMER_LINE not in chosen_body and "不构成任何投资建议" not in chosen_body:
        sections.append(DISCLAIMER_LINE)
    footer = _expiry_footer(user, renew_url, now=now)
    if footer:
        sections.append(footer)
    return chosen_title, "\n\n".join(sections)


def _build_dca_messages(
    user: Subscriber,
    mode: str,
    base_title: str,
    public_body: str,
    renew_url: str,
    now: datetime | None,
    dca_payload: dict[str, Any],
    volatility_snapshots: dict[str, dict[str, Any]] | None,
) -> list[tuple[str, str]]:
    if mode == "brief":
        session = str(dca_payload.get("session") or "").upper()
        slot = str(dca_payload.get("slot") or "").strip() or "pre_open"
        mmdd = mmdd_from_iso(str(dca_payload.get("day") or "").strip(), now=now)
        if session == "US" and user.plan != "pro_19_9":
            return []
        metrics = dca_payload.get("metrics") or []
        selected = set(user.dca_selected())
        mine = [m for m in metrics if str(getattr(m, "ticker", "")) in selected]
        if session in {"US", "CN"}:
            mine = [m for m in mine if str(getattr(m, "market", "")).upper() == session]
        if user.plan != "pro_19_9":
            mine = [m for m in mine if str(getattr(m, "market", "")) != "US"]

        parts: list[str] = []
        if mine:
            from src.dca_monitor import render_dca_brief_markdown

            rendered = render_dca_brief_markdown(mine, session=session, slot=slot).rstrip()
            if rendered:
                parts.append(rendered)

        vol_red = False
        if session == "US" and user.vol_monitor_enabled and volatility_snapshots:
            vol_card, vol_red = render_volatility_card(volatility_snapshots)
            if vol_card.strip():
                parts.append(vol_card.strip())

        if not parts:
            return []

        chosen_body = "\n\n---\n\n".join(parts)
        slot_label = "开盘前15分钟" if slot == "pre_open" else "收盘后30分钟"
        if session == "US":
            if mine and len(parts) > 1:
                scope_label = "美股宽基&恐慌温度"
            elif mine:
                scope_label = "美股宽基温度"
            else:
                scope_label = "VIX/VXN恐慌温度"
            top_sig = f"VIX/VXN标红 · {slot_label}" if vol_red else f"{slot_label}读数"
        else:
            scope_label = "A股宽基温度"
            top_sig = f"{slot_label}读数"
        mark = "🔴" if vol_red else ("🔔" if slot == "pre_open" else "📊")
        chosen_title = f"{mark} {mmdd} {scope_label}｜{top_sig}".replace("  ", " ").strip()
        return [_append_dca_footer(chosen_title, chosen_body, user, renew_url, now)]

    metrics = dca_payload.get("metrics") or []
    weekly = mode == "weekly"
    slot = "weekly" if weekly else "trigger"
    mark = "🌡️" if weekly else "🚨"
    mmdd = mmdd_from_iso(str(dca_payload.get("day") or "").strip(), now=now)
    session = str(dca_payload.get("session") or "").upper()
    out: list[tuple[str, str]] = []

    if metrics:
        from src.dca_monitor import dca_title, render_dca_markdown

        selected = set(user.dca_selected())
        mine_all = [m for m in metrics if str(getattr(m, "ticker", "")) in selected]
        if user.plan != "pro_19_9":
            mine_all = [m for m in mine_all if str(getattr(m, "market", "")) != "US"]
        target_sessions = ("US", "CN") if (weekly or session not in {"US", "CN"}) else (session,)
        for mkt_code in target_sessions:
            mine = [m for m in mine_all if str(getattr(m, "market", "")).upper() == mkt_code]
            if not mine:
                continue
            if not weekly and not any(bool(getattr(m, "has_event", getattr(m, "triggered_new_level", False))) for m in mine):
                continue
            chosen_title = f"{mark} {mmdd} {dca_title(mine, slot)}".replace("  ", " ").strip()
            chosen_body = render_dca_markdown(mine, mode=slot)
            if chosen_body.strip():
                out.append(_append_dca_footer(chosen_title, chosen_body, user, renew_url, now))
        return out

    allow_us = user.plan == "pro_19_9" and bool(user.us_dca_enabled)
    cn_push = bool(dca_payload.get("cn_should_push"))
    us_push = allow_us and bool(dca_payload.get("us_should_push"))
    if us_push:
        us_body = str(dca_payload.get("us_markdown") or public_body)
        if us_body.strip():
            out.append(_append_dca_footer(str(dca_payload.get("us_title") or base_title), us_body, user, renew_url, now))
    if cn_push:
        cn_body = str(dca_payload.get("cn_markdown") or public_body)
        if cn_body.strip():
            out.append(_append_dca_footer(str(dca_payload.get("cn_title") or base_title), cn_body, user, renew_url, now))
    return out


def build_user_messages(
    user: Subscriber,
    market: str,
    mode: str,
    base_title: str,
    signals: list[SmartSignal],
    public_body: str,
    renew_url: str = "",
    now: datetime | None = None,
    dca_payload: dict[str, Any] | None = None,
    volatility_snapshots: dict[str, dict[str, Any]] | None = None,
    alt_body: str = "",
    watchlist_ai_note: str = "",
) -> list[tuple[str, str]]:
    """Build 0..N personalized (title, markdown_body) messages for a subscriber.

    Splits US and CN index DCA alerts/weeklies into independent messages per Spec 4.1.
    """
    if market == "dca" and dca_payload is not None:
        return _build_dca_messages(user, mode, base_title, public_body, renew_url, now, dca_payload, volatility_snapshots)
    single = build_user_message(
        user=user,
        market=market,
        mode=mode,
        base_title=base_title,
        signals=signals,
        public_body=public_body,
        renew_url=renew_url,
        now=now,
        dca_payload=dca_payload,
        volatility_snapshots=volatility_snapshots,
        alt_body=alt_body,
        watchlist_ai_note=watchlist_ai_note,
    )
    return [single] if single is not None else []


def build_user_message(
    user: Subscriber,
    market: str,
    mode: str,
    base_title: str,
    signals: list[SmartSignal],
    public_body: str,
    renew_url: str = "",
    now: datetime | None = None,
    dca_payload: dict[str, Any] | None = None,
    volatility_snapshots: dict[str, dict[str, Any]] | None = None,
    alt_body: str = "",
    watchlist_ai_note: str = "",
) -> tuple[str, str] | None:
    """Build personalized (title, markdown_body) for a single subscriber; return None if nothing to send.

    `alt_body` is the AI-enhanced version of the same digest; only users who paid for
    `ai_analysis_enabled` get it, everyone else keeps the deterministic rule-based body.
    """
    limits = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["basic_9_9"])
    us_full = bool(limits.get("us_full_access", False))
    if alt_body and bool(user.ai_analysis_enabled):
        public_body = alt_body

    # 0) Index drawdown DCA alerts & scheduled index briefs
    if market == "dca" and dca_payload is not None:
        msgs = _build_dca_messages(user, mode, base_title, public_body, renew_url, now, dca_payload, volatility_snapshots)
        return msgs[0] if msgs else None

    # 0.5) Top-level policy flash & capital confirmation broadcast (admin opt-in per user)
    if mode == "policy":
        if not bool(user.policy_alert_enabled):
            return None
        body_clean = (public_body or "").strip()
        if not body_clean:
            return None
        sections = [body_clean]
        if DISCLAIMER_LINE not in body_clean and "不构成任何投资建议" not in body_clean:
            sections.append(DISCLAIMER_LINE)
        footer = _expiry_footer(user, renew_url, now=now)
        if footer:
            sections.append(footer)
        return base_title, "\n\n".join(sections)

    # 0.6) 13F 季度画像：美股专属（9.9 无美股），只在命中自选时追加置顶块
    if mode == "13f":
        if not us_full or user.plan != "pro_19_9":
            return None
        body_clean = (public_body or "").strip()
        if not body_clean:
            return None
        sections: list[str] = []
        matched = _match_user_signals(user, market, signals, urgent_only=False)
        if matched:
            block = "\n".join(
                [f"## 🎯 你的自选命中（{len(matched)} 项出现在大佬本季动作里）", ""]
                + [_format_personal_signal(s) for s in matched[:6]]
            )
            sections.append(block)
        sections.append(body_clean)
        if DISCLAIMER_LINE not in body_clean and "不构成任何投资建议" not in body_clean:
            sections.append(DISCLAIMER_LINE)
        footer = _expiry_footer(user, renew_url, now=now)
        if footer:
            sections.append(footer)
        return base_title, "\n\n".join(sections)

    # 1) Intraday fast alerts are exclusive to pro_19_9 users & only fire when their urgent=1 stocks match
    if mode == "intraday":
        if not us_full or user.plan != "pro_19_9":
            return None
        matched = _match_user_signals(user, market, signals, urgent_only=True)
        if not matched:
            return None
        lines = [
            f"# ⚡ 自选盘中提醒（{market.upper()}）",
            "",
            *[_format_personal_signal(s) for s in matched[:6]],
            "",
            DISCLAIMER_LINE,
        ]
        footer = _expiry_footer(user, renew_url, now=now)
        if footer:
            lines.extend(["", footer])
        title = f"⚡ 自选快讯｜{matched[0].ticker} {matched[0].action_label or matched[0].source_label}"
        if len(matched) > 1:
            title += f" 等 {len(matched)} 项"
        return title, "\n".join(lines)

    # 2) Daily / weekly digest mode
    sections: list[str] = []
    final_title = base_title
    vol_md = ""
    vol_red = False
    if (
        market == "us"
        and mode == "daily"
        and user.plan == "pro_19_9"
        and bool(user.vol_monitor_enabled)
        and volatility_snapshots
    ):
        vol_md, vol_red = render_volatility_card(volatility_snapshots)

    if market == "us" and not us_full:
        # 9.9 标准版不再包含任何美股内容（连摘要也不发），美股仅 19.9 专业版可见
        return None
    else:
        # 9.9 档也送 3 只 A 股自选，命中同样要置顶；没有自选才降级成提示
        market_syms_now = [
            str(w.get("symbol") or "").strip()
            for w in user.watchlists
            if w.get("market") == market and str(w.get("symbol") or "").strip()
        ]
        fallback_day = (now or datetime.now(CST)).astimezone(CST).strftime("%Y-%m-%d")
        personal_sections: list[str] = []
        if market in {"us", "cn"} and (user.plan == "pro_19_9" or market_syms_now):
            market_syms = [
                _norm_ticker(market, str(w["symbol"]))
                for w in user.watchlists
                if w.get("market") == market and str(w.get("symbol") or "").strip()
            ]
            matched = _match_user_signals(user, market, signals, urgent_only=False)
            if matched:
                hit_syms = {_norm_ticker(market, s.ticker) for s in matched}
                quiet_syms = [s for s in market_syms if s not in hit_syms]
                personal_parts = [
                    f"## 🎯 我的自选关注与专属解读（命中 {len(matched)} 项）",
                    "",
                ]
                personal_parts.extend([_format_personal_signal(s, fallback_day=fallback_day) for s in matched[:8]])
                if quiet_syms:
                    personal_parts.append(f"- 📌 其余自选（{'、'.join(quiet_syms[:10])}）在本报告中没有匹配条目，扫描范围请参阅来源记录。")
                personal_sections.append("\n".join(personal_parts))
            elif market_syms:
                shown = "、".join(f"`{sym}`" for sym in market_syms[:10])
                personal_sections.append(
                    "\n".join(
                        [
                            "## 🎯 我的自选关注（本报告未匹配）",
                            "",
                            f"- 📌 本报告未包含 {shown}（共 {len(market_syms)} 只）的匹配条目；完整覆盖情况需查看对应时段的扫描记录。",
                        ]
                    )
                )
        elif market in {"us", "cn"}:
            if user.plan == "pro_19_9":
                mkt_name = "美股" if market == "us" else "A股"
                personal_sections.append(
                    f"> 📌 提示：您尚未在控制台添加{mkt_name}自选，绑定后可获得专属异动置顶与盘中预警。"
                )
            else:
                personal_sections.append(
                    "> 📌 提示：9.9 元 A 股标准版含 **3 只 A 股自选**额度，添加后日报会置顶命中项；"
                    "美股自选与盘中预警属于 19.9 专业版。"
                )

        if market_syms_now and watchlist_ai_note.strip():
            personal_sections.append(watchlist_ai_note.strip())

        v1_header, rest_public = split_leading_v1_header(public_body)
        if v1_header:
            # Keep Spec 4.6 top-3 header lines in Part 1 *before* personal watchlist block
            sections.append(v1_header)
            if vol_md and vol_red:
                sections.append(vol_md)
                if not final_title.startswith("🔴"):
                    final_title = f"🔴 {final_title}"
            sections.extend(personal_sections)
            if vol_md and not vol_red:
                sections.append(vol_md)
            if rest_public:
                sections.append(rest_public)
        else:
            if vol_md and vol_red:
                sections.append(vol_md)
                if not final_title.startswith("🔴"):
                    final_title = f"🔴 {final_title}"
            sections.extend(personal_sections)
            if vol_md and not vol_red:
                sections.append(vol_md)
            sections.append(public_body.rstrip())

    # 标题钩子：把「自选命中几项」写进标题，比中性标题更容易被点开。
    # 只在真命中时追加，没命中就保持干净标题，不硬凑数字。
    if market in {"us", "cn"} and mode in {"daily", "weekly"}:
        hits = len(_match_user_signals(user, market, signals, urgent_only=False))
        if hits:
            word = "更新" if market == "us" else "命中"
            sep = " · " if "｜" in final_title else "｜"
            final_title = f"{final_title}{sep}自选 {hits} 项{word}"

    if DISCLAIMER_LINE not in public_body and "不构成任何投资建议" not in public_body:
        sections.append(DISCLAIMER_LINE)

    footer = _expiry_footer(user, renew_url, now=now)
    if footer:
        sections.append(footer)

    return final_title, "\n\n".join(s for s in sections if s)


def _format_13f_fragments(channel: str, title: str, body: str) -> list[tuple[str, str]]:
    """Split long 13F reports cleanly: carry period banner across all parts and restore fund header if split."""
    if channel == "bark":
        return fragments(channel, title, body)
    clean_title = " ".join(title.splitlines())[:76]
    limit = {"wecom": 4096, "telegram": 4096, "pushplus": 18000, "feishu": 16000}.get(channel, 3800)
    raw_frags = fragments(channel, clean_title, body)
    if len(raw_frags) <= 1:
        return raw_frags

    period_banner = ""
    for line in body.splitlines():
        if line.startswith("> 报告期末 "):
            period_banner = line.strip()
            break
    if not period_banner:
        return raw_frags

    # Re-chunk preserving card boundaries while reserving bytes for continuation headers
    reserve = len(period_banner.encode()) + 280
    budget = max(600, limit - len(clean_title.encode()) - 32 - reserve)
    parts = _split_utf8_bytes(body, budget)

    annotated: list[str] = []
    cur_fund_head = ""
    cur_fund_meta = ""
    for idx, part in enumerate(parts, 1):
        prefix_blocks: list[str] = []
        stripped = part.lstrip()
        if idx > 1:
            if period_banner not in part:
                prefix_blocks.append(period_banner)
            if cur_fund_head and stripped and not stripped.startswith(("# ", "## ", "### ", "> ⚠️", "⚠️")):
                cont = f"{cur_fund_head}（续）"
                if cur_fund_meta:
                    cont += f"\n{cur_fund_meta}"
                prefix_blocks.append(cont)
        annotated.append(("\n\n".join(prefix_blocks) + "\n\n" + stripped) if prefix_blocks else part)

        for ln in part.splitlines():
            if ln.startswith("## "):
                if ln.startswith("## 🔥") or ln.startswith("## 🧭") or ln.startswith("## 🎯"):
                    cur_fund_head = ""
                    cur_fund_meta = ""
                else:
                    cur_fund_head = ln.strip()
                    cur_fund_meta = ""
            elif ln.startswith("### "):
                cur_fund_head = ""
                cur_fund_meta = ""
            elif cur_fund_head and not cur_fund_meta and ln.startswith("> "):
                cur_fund_meta = ln.strip()

    return [
        (clean_title if len(annotated) == 1 else f"{clean_title} ({i}/{len(annotated)})", frag_body)
        for i, frag_body in enumerate(annotated, 1)
    ]


def live_authorizer(store, user, destination):
    def check(scope, now):
        live = store.get_user_by_sub_code(user.sub_code)
        target = build_target_for_user(live) if live else None
        current = target_identity(target) if target else None
        if current != destination:
            return "destination-changed"
        return cancellation_reason(scope, live, current, now)
    return check


def inactive_recipients(store, market, mode, active):
    journal = Journal(store)
    extra = []
    for uid in journal.pending_users(market, mode) - {u.id for u in active}:
        rows = journal.rows("users", {"id": uid})
        if rows:
            user = store.get_user_by_sub_code(rows[0]["sub_code"])
            if user:
                extra.append(user)
    return extra


@reuse_sqlite
def _send_one_user(
    store: SqliteSaasStore | SupabaseSaasStore,
    user: Subscriber,
    market: str,
    mode: str,
    batch_id: str,
    base_title: str,
    signals: list[SmartSignal],
    public_body: str,
    renew_url: str,
    dry_run: bool,
    now: datetime,
    dca_payload: dict[str, Any] | None = None,
    volatility_snapshots: dict[str, dict[str, Any]] | None = None,
    alt_body: str = "",
    force: bool = False,
    watchlist_ai_note: str = "",
    resume_only=False,
    clock=None,
) -> dict[str, int]:
    counts = dict(sent_parts=0, skipped_locked=0, failed_parts=0, no_match=0, no_channel=0,
                  pending_parts=0, unknown_parts=0, cancelled_parts=0)
    target = build_target_for_user(user)
    if hasattr(watchlist_ai_note, "current_for"):
        watchlist_ai_note = watchlist_ai_note.current_for(user)
    destination = target_identity(target) if target else None
    if resume_only or not target or not user.is_active(now):
        candidates = []
        counts["no_channel"] = int(not target)
    elif mode == "trigger" and dca_payload and dca_payload.get("metrics"):
        candidates = []
        for metric in dca_payload["metrics"]:
            if metric.ticker not in user.dca_selected() or getattr(metric, "freshness", ""):
                continue
            if not getattr(metric, "has_event", getattr(metric,"triggered_new_level",False)):
                continue
            identity = [metric.ticker, metric.latest_date, metric.current_level, sorted(metric.trigger_reasons)]
            key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
            candidates.append(("event:"+key, metric))
    elif mode == "intraday":
        matched = _match_user_signals(user, market, signals, urgent_only=True) if user.plan == "pro_19_9" else []
        candidates = [(_signal_part_hash(sig), sig) for sig in matched]
    else:
        candidates = [("report", None)]

    def guard(items):
        watched = set()
        if mode == "intraday":
            watched = {s.ticker.upper() for s in items}
        elif mode in {"daily", "weekly", "13f"} and market in {"us", "cn"}:
            watched = symbol_set(user, market)
        return captured_scope(
            user, market, mode, destination, now, symbols=watched, urgent=mode=="intraday",
            policy=mode=="policy", ai=bool((alt_body or watchlist_ai_note) and user.ai_analysis_enabled),
            volatility=bool(volatility_snapshots and user.vol_monitor_enabled), dca=market=="dca",
            spotlight=bool(watchlist_ai_note) and market=="us" and mode=="daily")

    def render(items):
        if mode == "intraday":
            message = build_user_message(user, market, mode, base_title, items, public_body, renew_url, now)
            messages = [message] if message else []
        else:
            payload = dca_payload
            if mode=="trigger" and items and items[0] is not None:
                payload = dict(dca_payload, metrics=items)
            messages = build_user_messages(user, market, mode, base_title, signals, public_body,
                                           renew_url, now, payload, volatility_snapshots,
                                           alt_body, watchlist_ai_note)
        fragment = _format_13f_fragments if mode == "13f" else fragments
        return [(ft, fb) for title, body in messages for ft, fb in fragment(target.channel, title, body)]

    if dry_run:
        values = [v for _,v in candidates]
        counts["sent_parts"] = sum(len(render(values[i:i+6])) for i in range(0, len(values), 6))
        counts["no_match"] = int(not counts["sent_parts"])
        return counts

    journal = Journal(store)
    key = dict(user_id=user.id, market=market, batch_id=batch_id)
    if candidates:
        counts["skipped_locked"] += journal.register(key, mode, now, candidates, render, destination, journal.legacy(key), scope=guard)
    else:
        counts["no_match"] = 1
    if candidates and counts["skipped_locked"]:
        counts.update(journal.cancelled_counts(key))
    pending = journal.rows(MANIFESTS, dict(user_id=user.id, market=market, mode=mode, unfinished=1))
    for row in sorted(pending, key=lambda row: row["created_at"]):
        progress = journal.send(
            dict(key, batch_id=row["batch_id"]), mode, now, destination,
            lambda title, body, verify: with_store_quota(store, _send_with_pacing, target, title, body, market,
                                                          authorize=verify),
            one_group=mode=="intraday", authorize=live_authorizer(store,user,destination), clock=clock)
        for name, value in progress.items():
            counts[name] += value
    if counts["cancelled_parts"]:
        counts["exhausted_parts"] = journal.cancelled_counts(key).get("exhausted_parts", 0)
    return counts


def dispatch_to_subscribers(
    store: SqliteSaasStore | SupabaseSaasStore,
    market: str,
    mode: str,
    batch_id: str,
    base_title: str,
    signals: list[SmartSignal],
    public_body: str,
    dry_run: bool = False,
    max_workers: int = 6,
    renew_url: str = "",
    now: datetime | None = None,
    dca_payload: dict[str, Any] | None = None,
    volatility_snapshots: dict[str, dict[str, Any]] | None = None,
    alt_body: str = "",
    force: bool = False,
    watchlist_analyses: dict[int, str] | None = None,
    resume_only=False,
    revision="",
) -> dict[str, int]:
    """Fan-out one scanned batch to all active subscribers concurrently with atomic DB anti-duplicate locks."""
    ref_now = _utc_now(now)
    if force or revision:
        from uuid import uuid4
        batch_id = f"{batch_id}:revision:{revision or uuid4().hex}"
    renew = renew_url or os.getenv("SAAS_RENEW_URL", "").strip()
    users = store.list_active_users(now=ref_now)
    if market in {"cn","us"}:
        signals = SignalIndex(market, signals)
    totals = {
        "active_users": len(users),
        "sent_parts": 0,
        "skipped_locked": 0,
        "failed_parts": 0,
        "unknown_parts": 0,
        "pending_parts": 0,
        "cancelled_parts": 0,
        "exhausted_parts": 0,
        "no_match": 0,
        "no_channel": 0,
    }
    if not dry_run:
        users = [*users, *inactive_recipients(store, market, mode, users)]
    if not users:
        return totals

    workers = max(1, min(max_workers, len(users)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(
                _send_one_user,
                store,
                user,
                market,
                mode,
                batch_id,
                base_title,
                signals,
                public_body,
                renew,
                dry_run,
                ref_now,
                dca_payload,
                volatility_snapshots,
                alt_body,
                force,
                (watchlist_analyses or {}).get(user.id, ""),
                resume_only,
                lambda: _utc_now(now),
            )
            for user in users
        ]
        for fut in as_completed(futs):
            res = fut.result()
            for k in res:
                totals[k] += res[k]
    return totals
