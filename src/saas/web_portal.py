"""Pure-stdlib multi-tenant SaaS self-service web portal & operator console (python3 -m src.saas.web_portal)."""

from __future__ import annotations

import argparse
from collections import defaultdict, deque
from datetime import datetime
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import webbrowser

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.admin_directory import directory as load_directory, find as find_directory  # noqa: E402
from src.notifier import PUSHPLUS_ENDPOINT, Target, fragments, send_fragment  # noqa: E402
from src.saas.crypto import mask_secret  # noqa: E402
from src.saas.dispatcher import DISCLAIMER_LINE, build_user_message  # noqa: E402
from src.saas.store import (  # noqa: E402
    PLAN_LIMITS,
    SqliteSaasStore,
    Subscriber,
    SupabaseSaasStore,
    _utc_now,
    _validate_channel,
    load_local_env,
    open_saas_store,
)

ASSETS_DIR = Path(__file__).with_name("portal_assets")
STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html"),
    "/portal.css": ("portal.css", "text/css"),
    "/portal.js": ("portal.js", "text/javascript"),
}
MAX_BODY_BYTES = 65536


class PortalError(Exception):
    """Structured HTTP-status-mapped error returned as JSON."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class SlidingRateLimiter:
    """Thread-safe in-memory per-key sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_sec: float = 60.0, now: float | None = None) -> bool:
        ts = now if now is not None else time.monotonic()
        cutoff = ts - window_sec
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(ts)
            return True


def _serialize_subscriber(
    store: SqliteSaasStore | SupabaseSaasStore,
    user: Subscriber,
    now: datetime | None = None,
    include_deliveries: bool = True,
) -> dict[str, Any]:
    ref_now = _utc_now(now)
    limits = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["basic_9_9"])
    deliveries: list[dict[str, Any]] = []
    if include_deliveries and hasattr(store, "list_recent_deliveries"):
        deliveries = store.list_recent_deliveries(user_id=user.id, limit=12)
    return {
        "sub_code": user.sub_code,
        "note": user.note,
        "us_dca_enabled": bool(user.us_dca_enabled),
        "vol_monitor_enabled": bool(user.vol_monitor_enabled),
        "policy_alert_enabled": bool(user.policy_alert_enabled),
        "plan": user.plan,
        "plan_label": limits["label"],
        "limits": {
            "max_watchlist": int(limits["max_watchlist"]),
            "max_urgent": int(limits["max_urgent"]),
            "us_full_access": bool(limits["us_full_access"]),
        },
        "status": user.status,
        "is_active": user.is_active(now=ref_now),
        "expires_at": user.expires_at,
        "days_remaining": user.days_remaining(now=ref_now),
        "channel_type": user.channel_type,
        "channel_configured": bool(user.channel_type and user.channel_target),
        "channel_target_masked": mask_secret(user.channel_target) if user.channel_target else "",
        "watchlists": list(user.watchlists),
        "recent_deliveries": deliveries,
    }


def _build_target(channel_type: str, channel_target: str) -> Target:
    ctype, target = _validate_channel(channel_type, channel_target)
    if ctype == "pushplus":
        return Target("pushplus", PUSHPLUS_ENDPOINT, token=target)
    return Target(ctype, target)


def _format_manual_candidate(market: str, query: str) -> list[dict[str, str]]:
    raw = str(query or "").strip().upper()
    if not raw:
        return []
    if market == "cn":
        if re.fullmatch(r"\d{6}", raw):
            ex = "SSE" if raw.startswith(("5", "6")) else ("SZSE" if raw.startswith(("0", "3")) else "BSE")
            return [{"market": "cn", "symbol": raw, "name": raw, "exchange": ex, "kind": "手动输入"}]
        return []
    norm = raw.replace(".", "-")
    if re.fullmatch(r"[A-Z][A-Z0-9-]{0,11}", norm):
        return [{"market": "us", "symbol": norm, "name": norm, "exchange": "US", "kind": "手动输入"}]
    return []


class PortalApp:
    """Testable SaaS portal application core backed by SqliteSaasStore or SupabaseSaasStore."""

    def __init__(
        self,
        store: SqliteSaasStore | SupabaseSaasStore,
        admin_token: str | None = None,
        cache_dir: Path | None = None,
        sec_user_agent: str | None = None,
        sender_fn: Any = send_fragment,
        reports_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.admin_token = (admin_token or os.getenv("SAAS_ADMIN_TOKEN", "")).strip() or secrets.token_urlsafe(24)
        self.cache_dir = cache_dir or (Path(tempfile.gettempdir()) / "autopush-saas-dir")
        self.sec_user_agent = (
            sec_user_agent
            or os.getenv("SEC_USER_AGENT", "").strip()
            or "AutomaticStockPush contact@automaticstockpush.org"
        )
        self.sender_fn = sender_fn
        self.reports_dir = reports_dir or (ROOT_DIR / "reports")
        self.limiter = SlidingRateLimiter()
        self._dir_lock = threading.Lock()
        self._dir_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _require_rate(self, client_ip: str, bucket: str, limit: int, window_sec: float = 60.0) -> None:
        if not self.limiter.allow(f"{bucket}:{client_ip}", limit=limit, window_sec=window_sec):
            raise PortalError(429, "操作过于频繁，请稍后再试")

    def _require_admin(self, auth_header: str) -> None:
        token = ""
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
        if not token or not hmac.compare_digest(token.encode("utf-8"), self.admin_token.encode("utf-8")):
            raise PortalError(401, "管理员认证失败，请使用有效口令")

    def _require_user(self, sub_code: Any) -> Subscriber:
        clean = str(sub_code or "").strip().upper()
        if not clean:
            raise PortalError(400, "请输入订阅码（如 AP-XXXX-XXXX）")
        user = self.store.get_user_by_sub_code(clean)
        if not user:
            raise PortalError(404, "未找到该订阅码，请核对是否输入有误")
        return user

    def _search_market(self, market: str, query: str) -> dict[str, Any]:
        m = str(market or "").strip().lower()
        if m not in {"us", "cn"}:
            raise PortalError(400, "market 仅支持 us 或 cn")
        term = str(query or "").strip()
        if not term:
            return {"market": m, "results": [], "warning": ""}

        now_ts = time.monotonic()
        cached_blob: dict[str, Any] | None = None
        with self._dir_lock:
            entry = self._dir_cache.get(m)
            if entry and now_ts - entry[0] < 6 * 3600:
                cached_blob = entry[1]

        warning = ""
        if cached_blob is None:
            try:
                cached_blob = load_directory(self.cache_dir, m, self.sec_user_agent)
                with self._dir_lock:
                    self._dir_cache[m] = (now_ts, cached_blob)
                warning = str(cached_blob.get("warning") or "")
            except Exception as exc:  # noqa: BLE001
                cached_blob = {"rows": []}
                warning = f"证券目录在线加载失败（{exc}），可直接输入标准代码添加。"

        rows = cached_blob.get("rows", [])
        matches = find_directory(rows, term) if rows else []
        results = [
            {
                "market": m,
                "symbol": str(r["symbol"]),
                "name": str(r.get("name") or r["symbol"]),
                "exchange": str(r.get("exchange") or ""),
                "kind": str(r.get("kind") or ""),
            }
            for r in matches[:15]
        ]
        if not results:
            results = _format_manual_candidate(m, term)
        return {"market": m, "results": results, "warning": warning}

    def _send_welcome_digest(self, user: Subscriber) -> dict[str, Any]:
        """Auto-send latest archived daily digest(s) on first channel bind so new subscribers hear immediately."""
        if not user.channel_type or not user.channel_target:
            return {"attempted": False, "ok": False, "sent_markets": [], "message": ""}
        try:
            target = _build_target(user.channel_type, user.channel_target)
        except ValueError as exc:
            return {"attempted": True, "ok": False, "sent_markets": [], "message": f"首期欢迎日报发送跳过：{exc}"}

        limits = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["basic_9_9"])
        us_full = bool(limits.get("us_full_access", False))
        # Prioritize US for 19.9 pro users and CN for 9.9 basic users
        candidates = (
            [("us", "latest.md", "📊 欢迎订阅 · 最新一期美股聪明钱早报"), ("cn", "cn_latest.md", "📊 欢迎订阅 · 最新一期A股聪明钱晚报")]
            if us_full
            else [("cn", "cn_latest.md", "📊 欢迎订阅 · 最新一期A股聪明钱晚报"), ("us", "latest.md", "📊 欢迎订阅 · 最新一期美股精选预览")]
        )
        sent_markets: list[str] = []
        any_failed = False
        for market, filename, base_title in candidates:
            report_path = self.reports_dir / filename
            if not report_path.exists():
                continue
            raw_md = report_path.read_text(encoding="utf-8").strip()
            if not raw_md:
                continue
            built = build_user_message(
                user=user,
                market=market,
                mode="daily",
                base_title=base_title,
                signals=[],
                public_body=raw_md,
            )
            if not built:
                continue
            title, body = built
            # Keep onboarding push crisp: send first fragment only so we never flood a new user's chat
            frags = list(fragments(target.channel, title, body))
            if not frags:
                continue
            receipt = self.sender_fn(target, frags[0][0], frags[0][1], f"saas-welcome-{market}")
            if receipt.status == "accepted":
                sent_markets.append(market.upper())
            else:
                any_failed = True

        if not sent_markets and not any_failed:
            # No archived report exists yet -> send a concise onboarding card
            title = "✅ 欢迎订阅 AutoPush · 通道已激活"
            body = "\n".join(
                [
                    f"- **订阅码**：`{user.sub_code}`",
                    f"- **当前套餐**：{limits['label']}（剩余 **{user.days_remaining()}** 天）",
                    "- **推送节奏**：每个交易日美股早报（09:17 CST）、A股晚报（17:30 CST），以及自选盘中异动提醒。",
                    "",
                    DISCLAIMER_LINE,
                ]
            )
            receipt = self.sender_fn(target, title, body, "saas-welcome")
            if receipt.status == "accepted":
                return {"attempted": True, "ok": True, "sent_markets": ["WELCOME"], "message": "已自动发送激活欢迎卡，请查看手机/群消息。"}
            return {"attempted": True, "ok": False, "sent_markets": [], "message": f"通道已保存，但欢迎卡发送失败（{receipt.code}），可点击「测试推送」核对。"}

        if sent_markets:
            mkt_text = " / ".join(sent_markets)
            return {
                "attempted": True,
                "ok": not any_failed,
                "sent_markets": sent_markets,
                "message": f"已自动补发最新一期 {mkt_text} 日报，请查收！",
            }
        return {"attempted": True, "ok": False, "sent_markets": [], "message": "通道已保存，但自动补发首期日报失败，请点击「测试推送」检查凭证。"}

    def handle_post(
        self,
        path: str,
        payload: dict[str, Any],
        client_ip: str = "127.0.0.1",
        auth_header: str = "",
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise PortalError(400, "请求体必须是 JSON 对象")

        if path == "/api/redeem":
            self._require_rate(client_ip, "auth", limit=20)
            code = str(payload.get("code") or "").strip()
            sub_code = str(payload.get("sub_code") or "").strip() or None
            try:
                user = self.store.redeem_code(code, sub_code=sub_code)
            except ValueError as exc:
                raise PortalError(400, str(exc)) from exc
            return 200, {
                "message": "续期升级成功！" if sub_code else f"激活成功！请务必妥善保存您的专属订阅码：{user.sub_code}",
                "subscriber": _serialize_subscriber(self.store, user),
            }

        if path == "/api/login":
            self._require_rate(client_ip, "auth", limit=30)
            user = self._require_user(payload.get("sub_code"))
            return 200, {"subscriber": _serialize_subscriber(self.store, user)}

        if path == "/api/search-stocks":
            self._require_rate(client_ip, "search", limit=60)
            return 200, self._search_market(str(payload.get("market") or ""), str(payload.get("query") or ""))

        if path == "/api/watchlist":
            self._require_rate(client_ip, "write", limit=30)
            user = self._require_user(payload.get("sub_code"))
            items = payload.get("items")
            if not isinstance(items, list):
                raise PortalError(400, "items 必须是数组")
            try:
                updated = self.store.set_watchlist(user.sub_code, items)
            except ValueError as exc:
                raise PortalError(400, str(exc)) from exc
            return 200, {
                "message": "自选股配置已保存，将在下次扫描自动生效。",
                "subscriber": _serialize_subscriber(self.store, updated),
            }

        if path == "/api/channel":
            self._require_rate(client_ip, "write", limit=20)
            user = self._require_user(payload.get("sub_code"))
            was_unbound = not bool(user.channel_target)
            ctype = str(payload.get("channel_type") or "").strip()
            ctarget = str(payload.get("channel_target") or "").strip()
            try:
                updated = self.store.bind_channel(user.sub_code, ctype, ctarget)
            except ValueError as exc:
                raise PortalError(400, str(exc)) from exc
            welcome_info: dict[str, Any] = {"attempted": False, "ok": False, "sent_markets": [], "message": ""}
            if (was_unbound or bool(payload.get("send_welcome"))) and updated.is_active():
                welcome_info = self._send_welcome_digest(updated)
            msg = "接收通道已加密保存。"
            if welcome_info["attempted"]:
                msg += " " + welcome_info["message"]
            return 200, {
                "message": msg,
                "welcome_push": welcome_info,
                "subscriber": _serialize_subscriber(self.store, updated),
            }

        if path == "/api/status":
            self._require_rate(client_ip, "write", limit=20)
            user = self._require_user(payload.get("sub_code"))
            paused = bool(payload.get("paused"))
            target_status = "paused" if paused else "active"
            try:
                updated = self.store.set_user_status(user.sub_code, target_status)
            except ValueError as exc:
                raise PortalError(400, str(exc)) from exc
            msg = "已暂停推送（到期时间仍按周期计算，自选配置已为您保留）。" if paused else "已恢复正常推送。"
            return 200, {"message": msg, "subscriber": _serialize_subscriber(self.store, updated)}

        if path == "/api/test-push":
            self._require_rate(client_ip, "push", limit=6)
            user = self._require_user(payload.get("sub_code"))
            if not user.is_active():
                if user.status == "paused":
                    raise PortalError(403, "当前订阅处于暂停状态，请先恢复接收后再测试推送")
                raise PortalError(403, "当前订阅已到期，请先使用卡密续期后再测试推送")

            ctype = str(payload.get("channel_type") or "").strip()
            ctarget = str(payload.get("channel_target") or "").strip()
            if ctarget:
                try:
                    target = _build_target(ctype or user.channel_type, ctarget)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                unsaved_hint = "\n> ℹ️ 本次使用的是输入框临时凭证，若测试成功请记得点击「保存通道」。"
            else:
                if not user.channel_type or not user.channel_target:
                    raise PortalError(400, "尚未绑定接收通道，请先填写 Webhook / Key / Token")
                target = _build_target(user.channel_type, user.channel_target)
                unsaved_hint = ""

            limits = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["basic_9_9"])
            urgent_n = sum(int(w.get("urgent") or 0) for w in user.watchlists)
            title = "✅ AutoPush 订阅通道测试推送"
            body = "\n".join(
                [
                    f"- **订阅码**：`{user.sub_code}`",
                    f"- **当前套餐**：{limits['label']}（剩余 **{user.days_remaining()}** 天）",
                    f"- **接收通道**：`{target.channel}`",
                    f"- **自选配置**：收藏 {len(user.watchlists)} 只 / 盘中实时预警 {urgent_n} 只",
                    "",
                    DISCLAIMER_LINE + unsaved_hint,
                ]
            )
            receipt = self.sender_fn(target, title, body, "saas-test")
            ok = receipt.status == "accepted"
            status_text = {
                "accepted": "测试推送成功，通道接口已受理！请查看手机/群消息。",
                "retry": f"通道暂时限流（状态码: {receipt.code}），请稍后重试。",
                "unknown": f"推送响应超时或格式未识别（{receipt.code}），请核实是否收到消息。",
                "failed": f"通道拒绝或地址无效（状态码: {receipt.code}），请核对凭证是否正确。",
            }.get(receipt.status, f"推送返回状态 {receipt.status}")
            return (200 if ok else 502), {
                "ok": ok,
                "status": receipt.status,
                "code": receipt.code,
                "message": status_text,
            }

        # Admin endpoints (strict Bearer admin_token required)
        if path.startswith("/api/admin/"):
            self._require_rate(client_ip, "admin", limit=80)
            self._require_admin(auth_header)

            if path == "/api/admin/overview":
                return 200, self.store.admin_overview(limit_codes=80, limit_users=120)

            if path == "/api/admin/gen-codes":
                plan = str(payload.get("plan") or "").strip()
                note = str(payload.get("note") or "").strip()
                try:
                    days = int(payload.get("days") or 30)
                    count = int(payload.get("count") or 1)
                except (TypeError, ValueError) as exc:
                    raise PortalError(400, "days 和 count 必须是整数") from exc
                if count > 200 or days > 3650:
                    raise PortalError(400, "单次最多生成 200 张卡密，有效天数不超过 3650 天")
                try:
                    codes = self.store.generate_codes(plan=plan, days=days, count=count, note=note)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {"codes": codes, "note": note, "message": f"成功生成 {len(codes)} 张卡密"}

            if path == "/api/admin/code-note":
                code = str(payload.get("code") or "").strip()
                note = str(payload.get("note") or "").strip()
                try:
                    res = self.store.update_code_note(code, note)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {"message": "卡密备注已保存", **res}

            if path == "/api/admin/user-note":
                user = self._require_user(payload.get("sub_code"))
                note = str(payload.get("note") or "").strip()
                try:
                    updated = self.store.update_user_note(user.sub_code, note)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": "客户备注已保存",
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/activate-code":
                code = str(payload.get("code") or "").strip()
                sub_code = str(payload.get("sub_code") or "").strip() or None
                note = str(payload.get("note") or "").strip() or None
                try:
                    updated = self.store.redeem_code(code, sub_code=sub_code, note=note)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": f"已替客户激活订阅码：{updated.sub_code}",
                    "subscriber": _serialize_subscriber(self.store, updated),
                }

            if path == "/api/admin/user-status":
                user = self._require_user(payload.get("sub_code"))
                status = str(payload.get("status") or "").strip().lower()
                try:
                    updated = self.store.set_user_status(user.sub_code, status)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": f"已将 {updated.sub_code} 状态更新为 {'生效中' if updated.status == 'active' else '已暂停'}",
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/user-channel":
                user = self._require_user(payload.get("sub_code"))
                was_unbound = not bool(user.channel_target)
                ctype = str(payload.get("channel_type") or "").strip()
                ctarget = str(payload.get("channel_target") or "").strip()
                try:
                    updated = self.store.bind_channel(user.sub_code, ctype, ctarget)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                welcome_info: dict[str, Any] = {"attempted": False, "ok": False, "sent_markets": [], "message": ""}
                if (was_unbound or bool(payload.get("send_welcome"))) and updated.is_active():
                    welcome_info = self._send_welcome_digest(updated)
                msg = "通道已加密保存。" + (" " + welcome_info["message"] if welcome_info["attempted"] else "")
                return 200, {
                    "message": msg,
                    "welcome_push": welcome_info,
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/user-watchlist":
                user = self._require_user(payload.get("sub_code"))
                items = payload.get("items")
                if not isinstance(items, list):
                    raise PortalError(400, "items 必须是数组")
                try:
                    updated = self.store.set_watchlist(user.sub_code, items)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": "自选股配置已保存",
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/user-entitlements":
                user = self._require_user(payload.get("sub_code"))
                updated = user
                msgs: list[str] = []
                try:
                    if "us_dca_enabled" in payload:
                        updated = self.store.set_us_dca_enabled(updated.sub_code, bool(payload.get("us_dca_enabled")))
                        msgs.append("已开启美股指数回撤提醒" if updated.us_dca_enabled else "已关闭美股指数回撤提醒")
                    if "vol_monitor_enabled" in payload:
                        updated = self.store.set_vol_monitor_enabled(updated.sub_code, bool(payload.get("vol_monitor_enabled")))
                        msgs.append("已开启 VIX & VXN 波动率监测" if updated.vol_monitor_enabled else "已关闭 VIX & VXN 波动率监测")
                    if "policy_alert_enabled" in payload:
                        updated = self.store.set_policy_alert_enabled(updated.sub_code, bool(payload.get("policy_alert_enabled")))
                        msgs.append("已开启政策速报与资金确认" if updated.policy_alert_enabled else "已关闭政策速报与资金确认")
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": "；".join(msgs) or "权益已更新",
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/user-test-push":
                user = self._require_user(payload.get("sub_code"))
                mode = str(payload.get("mode") or "ping").strip().lower()
                if not user.channel_type or not user.channel_target:
                    raise PortalError(400, "该客户尚未绑定推送通道")
                target = _build_target(user.channel_type, user.channel_target)
                if mode == "intraday":
                    from dataclasses import replace
                    from src.analyzer import SmartSignal
                    mkt = str(payload.get("market") or "us").strip().lower()
                    if mkt not in {"us", "cn"}:
                        mkt = "us"
                    ticker = str(payload.get("ticker") or "").strip().upper()
                    if not ticker:
                        urgent_syms = [str(w["symbol"]) for w in user.watchlists if w.get("market") == mkt]
                        ticker = urgent_syms[0] if urgent_syms else ("NVDA" if mkt == "us" else "600519")
                    chg = float(payload.get("change_pct") or 5.6)
                    ccy = "$" if mkt == "us" else "¥"
                    ref_p = 142.50 if mkt == "us" else 1520.00
                    prev_p = round(ref_p / (1.0 + chg / 100.0), 2)
                    sig = SmartSignal(
                        signal_type="OPPORTUNITY" if chg >= 0 else "RISK",
                        source="PRICE_ANOMALY" if mkt == "us" else "CN_PRICE_ANOMALY",
                        ticker=ticker,
                        company=f"{ticker}（模拟测试）",
                        actor="盘中行情雷达（模拟测试）",
                        actor_tier="price_anomaly",
                        summary=f"[模拟测试] 最新价 **{ccy}{ref_p:.2f}**（模拟昨收 {ccy}{prev_p:.2f}，涨跌幅 **`{chg:+.2f}%`**）",
                        event_date="模拟测试",
                        filing_date="模拟测试",
                        action_label=f"[模拟]{'盘中急涨' if chg >= 0 else '盘中急跌'} {chg:+.2f}%",
                        source_label="盘中价格异动",
                        delta_pct=chg,
                        is_watchlist=True,
                        sec_url=f"https://finance.yahoo.com/quote/{ticker}" if mkt == "us" else f"https://quote.eastmoney.com/sh{ticker}.html",
                        source_id=f"sim:{mkt}:{ticker}",
                        score=90,
                    )
                    sim_wl = list(user.watchlists) + [{"market": mkt, "symbol": ticker, "urgent": 1}]
                    sim_user = replace(user, plan="pro_19_9", watchlists=sim_wl)
                    built = build_user_message(sim_user, mkt, "intraday", f"⚡ [模拟] {ticker}", [sig], "")
                    assert built is not None
                    title, body = "[模拟测试] " + built[0], built[1]
                else:
                    limits = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["basic_9_9"])
                    title = "✅ AutoPush 通道连通性测试"
                    body = "\n".join([
                        f"- **客户备注**：{user.note or '未备注'}",
                        f"- **订阅码**：`{user.sub_code}`",
                        f"- **当前套餐**：{limits['label']}（剩余 **{user.days_remaining()}** 天）",
                        f"- **接收通道**：`{target.channel}`",
                        "",
                        DISCLAIMER_LINE,
                    ])
                receipt = self.sender_fn(target, title, body, f"saas-admin-{mode}")
                ok = receipt.status == "accepted"
                return (200 if ok else 502), {
                    "ok": ok,
                    "status": receipt.status,
                    "code": receipt.code,
                    "message": "测试消息已发出，请查收！" if ok else f"发送失败（状态码：{receipt.code}）",
                }

            if path == "/api/admin/user-inspect":
                user = self._require_user(payload.get("sub_code"))
                return 200, {"subscriber": _serialize_subscriber(self.store, user)}

        raise PortalError(404, "未知接口")


def make_handler(app: PortalApp, allowed_hosts: set[str] | None = None):
    backend_name = "supabase" if isinstance(app.store, SupabaseSaasStore) else "sqlite"

    class PortalHandler(BaseHTTPRequestHandler):
        def _client_ip(self) -> str:
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if forwarded and self.client_address[0] in {"127.0.0.1", "::1"}:
                return forwarded
            return str(self.client_address[0])

        def _reply(self, code: int, payload: Any, content: str = "application/json") -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", f"{content}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip()
            if allowed_hosts and host not in allowed_hosts:
                self._reply(403, {"error": "未授权的访问域名"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._check_host():
                return
            route = urlsplit(self.path).path
            if route == "/healthz":
                return self._reply(200, {"ok": True, "backend": backend_name})
            if route not in STATIC_FILES:
                return self._reply(404, {"error": "页面不存在"})
            filename, content_type = STATIC_FILES[route]
            asset_path = ASSETS_DIR / filename
            if not asset_path.exists():
                return self._reply(404, {"error": "前端资源缺失"})
            self._reply(200, asset_path.read_bytes(), content_type)

        def do_POST(self) -> None:
            if not self._check_host():
                return
            host = (self.headers.get("Host") or "").strip()
            origin = (self.headers.get("Origin") or "").strip()
            if origin and host and urlsplit(origin).netloc != host:
                return self._reply(403, {"error": "禁止跨站请求"})
            if self.headers.get_content_type() != "application/json":
                return self._reply(415, {"error": "仅支持 application/json 请求"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._reply(400, {"error": "无效的 Content-Length"})
            if not 0 < length <= MAX_BODY_BYTES:
                return self._reply(413, {"error": "请求体为空或超过限制"})

            try:
                req = json.loads(self.rfile.read(length))
            except ValueError:
                return self._reply(400, {"error": "JSON 解析失败"})

            route = urlsplit(self.path).path
            auth = self.headers.get("Authorization", "")
            try:
                code, data = app.handle_post(route, req, client_ip=self._client_ip(), auth_header=auth)
                self._reply(code, data)
            except PortalError as exc:
                self._reply(exc.status, {"error": exc.message})
            except Exception as exc:  # noqa: BLE001
                print(f"[SaaS-Portal] Internal error on {route}: {exc}", file=sys.stderr)
                self._reply(500, {"error": "服务器处理请求失败，请检查日志或数据库连接"})

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return PortalHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    db_path: str | None = None,
    admin_token: str | None = None,
    allowed_hosts: set[str] | None = None,
) -> tuple[ThreadingHTTPServer, PortalApp]:
    store = open_saas_store(db_path=db_path)
    app = PortalApp(store=store, admin_token=admin_token)
    handler = make_handler(app, allowed_hosts=allowed_hosts)
    server = ThreadingHTTPServer((host, port), handler)
    return server, app


def main(argv: list[str] | None = None) -> int:
    load_local_env(ROOT_DIR)
    parser = argparse.ArgumentParser(description="AutoPush SaaS 用户自助控制台与站长发卡后台")
    parser.add_argument("--host", default=os.getenv("SAAS_PORTAL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8787")))
    parser.add_argument("--db", default=None, help="本地 SQLite 数据库路径（未配置 Supabase 时生效）")
    parser.add_argument("--admin-token", default=None, help="站长管理口令（默认读取 SAAS_ADMIN_TOKEN 或随机生成）")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args(argv)

    if not os.getenv("SAAS_SECRET_KEY", "").strip():
        print("错误：请先设置至少 8 位的 SAAS_SECRET_KEY 环境变量（用于字段级加密用户推送凭证）。", file=sys.stderr)
        return 1

    raw_hosts = os.getenv("SAAS_PORTAL_HOSTS", "").strip()
    allowed = {h.strip() for h in raw_hosts.split(",") if h.strip()} or None

    server, app = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        admin_token=args.admin_token,
        allowed_hosts=allowed,
    )
    bound_host, bound_port = server.server_address[:2]
    display_host = "127.0.0.1" if bound_host in {"0.0.0.0", "::"} else bound_host
    buyer_url = f"http://{display_host}:{bound_port}/"
    admin_url = f"http://{display_host}:{bound_port}/#admin={app.admin_token}"
    backend = "Supabase 云端数据库" if isinstance(app.store, SupabaseSaasStore) else f"本地 SQLite ({app.store.db_path})"

    print("AutoPush SaaS 自助控制台已启动", flush=True)
    print(f"存储后端：{backend}", flush=True)
    print(f"买家入口：{buyer_url}", flush=True)
    print(f"站长后台：{admin_url}", flush=True)

    if not args.no_browser and bound_host in {"127.0.0.1", "localhost"}:
        webbrowser.open(admin_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
