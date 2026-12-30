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

from src.admin_directory import directory, find
from src.watchlist_config import normalize
from src.saas.cli import sample_intraday_signal
from src.notifier import PUSHPLUS_ENDPOINT, Target, fragments, send_fragment  # noqa: E402
from src.saas.crypto import mask_secret  # noqa: E402
from src.saas.dispatcher import DISCLAIMER_LINE, build_user_message  # noqa: E402
from src.saas.store import (  # noqa: E402
    DCA_INDEX_CATALOG,
    PLAN_LIMITS,
    OperatorSchemaMissing,
    SqliteSaasStore,
    Subscriber,
    SupabaseSaasStore,
    _utc_now,
    _validate_channel,
    _validate_watchlist_quota,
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
        "ai_analysis_enabled": bool(user.ai_analysis_enabled),
        "dca_targets": user.dca_targets,
        "dca_selected": user.dca_selected(),
        "dca_catalog": [
            {**item, "allowed": item["scope"] == "all" or user.plan == "pro_19_9"}
            for item in DCA_INDEX_CATALOG
        ],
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
        market_radar_path: Path | None = None,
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
        self.market_radar_path = Path(market_radar_path) if market_radar_path else (ROOT_DIR / "state" / "market_radar.json")
        self.limiter = SlidingRateLimiter()
        self._dir_lock = threading.Lock()
        self._dir_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _directory(self, market: str) -> dict:
        if market not in {"us", "cn"}:
            raise PortalError(400, "仅支持美股和 A 股")
        with self._dir_lock:
            cached = self._dir_cache.get(market)
            if cached and time.monotonic() - cached[0] < 60:
                return cached[1]
            try:
                data = directory(self.cache_dir, market, self.sec_user_agent)
            except (ValueError, OSError) as exc:
                raise PortalError(503, "证券目录暂时不可用，稍后重试") from exc
            self._dir_cache[market] = (time.monotonic(), data)
            return data

    def _verify_watchlist(self, user: Subscriber, items: list) -> list:
        if not all(isinstance(item, dict) for item in items):
            raise ValueError("每项自选必须包含市场和证券代码")
        clean = _validate_watchlist_quota(user.plan, items)
        previous = {(w["market"], w["symbol"]): w for w in user.watchlists}
        for item in clean:
            key = item["market"], item["symbol"]
            prev = previous.get(key)
            try:
                data = self._directory(key[0])
            except PortalError:
                if prev is None:
                    raise
                item.update(name=prev["name"], verified=prev.get("verified", 0))
                continue
            exact = [r for r in find(data["rows"], key[1]) if normalize(r["symbol"]) == normalize(key[1])]
            if len(exact) != 1:
                if prev is None:
                    raise ValueError("证券目录无法唯一匹配，请按名称或代码搜索后选择")
                item.update(name=prev["name"], verified=0)
            else:
                item.update(name=exact[0]["name"], verified=1)
        return clean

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

    def _market_radar_payload(self) -> dict[str, Any]:
        """Read the latest market-radar snapshot committed by the US scanner."""
        data: dict[str, Any] = {}
        try:
            loaded = json.loads(Path(self.market_radar_path).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
        return {
            "available": bool(data),
            "message": "" if data else "暂无市场监控快照：等待下一轮美股盘中/早报扫描写入 state/market_radar.json",
            "snapshot": data,
        }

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
            else [("cn", "cn_latest.md", "📊 欢迎订阅 · 最新一期A股聪明钱晚报")]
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
            title = base_title
            body = "本期为公共归档。个人自选覆盖与命中情况待当期扫描核实。\n\n" + raw_md
            if DISCLAIMER_LINE not in body:
                body += "\n\n" + DISCLAIMER_LINE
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
                    f"- **当前套餐**：{limits['label']}（剩余 **{user.days_remaining()}** 天）",
                    "暂无可供补发的公共归档。后续将按已开通的市场和权益推送。",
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

        # Admin endpoints (strict Bearer admin_token required)
        if path.startswith("/api/admin/"):
            self._require_rate(client_ip, "admin", limit=80)
            self._require_admin(auth_header)

            if path == "/api/admin/overview":
                return 200, self.store.admin_overview(limit_codes=50, limit_users=50)

            if path == "/api/admin/list":
                kind = str(payload.get("kind", ""))
                state = str(payload.get("state", "all"))
                if kind not in {"codes", "users"} or state not in {"all", "used", "unused"}:
                    raise PortalError(400, "无效列表或状态")
                try:
                    page, size = int(payload.get("page", 1)), int(payload.get("page_size", 50))
                except (ValueError, TypeError) as exc:
                    raise PortalError(400, "页码和每页数量必须为整数") from exc
                if not 1 <= size <= 100 or not 1 <= page <= 21474836:
                    raise PortalError(400, "无效分页参数")
                return 200, self.store.admin_page(kind, str(payload.get("search") or "").strip()[:200], state, page, size)

            if path == "/api/admin/directory":
                market, term = str(payload.get("market") or ""), str(payload.get("query") or "").strip()
                if not term:
                    return 200, {"rows": []}
                data = self._directory(market)
                return 200, {"rows": find(data["rows"], term), "updated": data.get("updated"),
                             "warning": data.get("warning", "")}

            if path == "/api/admin/market-radar":
                return 200, self._market_radar_payload()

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
                if payload.get("operation") == "renew" and not sub_code:
                    raise PortalError(400, "续期需要原订阅码")
                if payload.get("operation") == "new" and sub_code:
                    raise PortalError(400, "新开户不能指定原订阅码")
                try:
                    updated, previous_expiry = self.store.redeem_details(code, sub_code=sub_code, note=note)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": "已为原账户续期" if sub_code else "新订阅已开通",
                    "previous_expires_at": previous_expiry,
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

            if path == "/api/admin/user-delete":
                user = self._require_user(payload.get("sub_code"))
                try:
                    res = self.store.delete_user(user.sub_code)
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": f"已彻底删除用户 {user.sub_code} 及其全部数据",
                    **res,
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
                    updated = self.store.set_watchlist(user.sub_code, self._verify_watchlist(user, items))
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": "自选股配置已保存",
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/user-entitlements":
                user = self._require_user(payload.get("sub_code"))
                msgs = []
                try:
                    updated = self.store.set_entitlements(user.sub_code, payload)
                    if "dca_targets" in payload:
                        count = len(updated.dca_selected())
                        msgs.append(f"指数回撤提醒已选 {count} 项" if count else "已关闭全部指数回撤提醒")
                    for flag, label in (("us_dca_enabled", "美股指数回撤提醒"), ("vol_monitor_enabled", "VIX & VXN 波动率监测"),
                                        ("policy_alert_enabled", "政策速报与资金确认"), ("ai_analysis_enabled", "AI 深度解读")):
                        if flag in payload:
                            msgs.append(("已开启" if getattr(updated, flag) else "已关闭") + label)
                    if getattr(self.store, "_note_schema_ready", None) is False:
                        msgs.append("云端缺列，本次先存本机兜底，请核对数据库版本")
                except ValueError as exc:
                    raise PortalError(400, str(exc)) from exc
                return 200, {
                    "message": "；".join(msgs) or "权益已更新",
                    "subscriber": _serialize_subscriber(self.store, updated, include_deliveries=False),
                }

            if path == "/api/admin/user-route-preview":
                user = self._require_user(payload.get("sub_code"))
                market = str(payload.get("market") or "").strip().lower()
                ticker = normalize(str(payload.get("ticker") or ""))
                if market not in {"us", "cn"} or not ticker:
                    raise PortalError(400, "请选择市场并输入证券代码")
                reasons = []
                if not user.is_active():
                    reasons.append("订阅已暂停或到期")
                if not user.channel_type or not user.channel_target:
                    reasons.append("未绑定接收通道")
                if user.plan != "pro_19_9":
                    reasons.append("当前套餐未包含盘中预警")
                watch = next((w for w in user.watchlists if w["market"] == market
                              and normalize(w["symbol"]) == ticker), None)
                if not watch:
                    reasons.append("该市场的自选名单没有此代码")
                elif not watch.get("urgent"):
                    reasons.append("未开启该证券的盘中预警")
                sig = sample_intraday_signal(market, ticker)
                built = build_user_message(user, market, "intraday", "路由预览", [sig], "")
                if not built and not reasons:
                    reasons.append("该样例未通过实际投递筛选")
                return 200, {"eligible": bool(built and not reasons), "reasons": reasons,
                             "verification": "待核验" if watch and not watch.get("verified") else "",
                             "channel": user.channel_type}

            if path == "/api/admin/user-test-push":
                user = self._require_user(payload.get("sub_code"))
                mode = str(payload.get("mode") or "ping").strip().lower()
                if not user.channel_type or not user.channel_target:
                    raise PortalError(400, "该客户尚未绑定推送通道")
                target = _build_target(user.channel_type, user.channel_target)
                if mode == "intraday":
                    from dataclasses import replace
                    mkt = str(payload.get("market") or "us").strip().lower()
                    if mkt not in {"us", "cn"}:
                        mkt = "us"
                    ticker = str(payload.get("ticker") or "").strip().upper()
                    if not ticker:
                        urgent_syms = [str(w["symbol"]) for w in user.watchlists if w.get("market") == mkt]
                        ticker = urgent_syms[0] if urgent_syms else ("NVDA" if mkt == "us" else "600519")
                    try:
                        sig = sample_intraday_signal(mkt, ticker, float(payload.get("change_pct", 5.6)))
                    except (TypeError, ValueError) as exc:
                        raise PortalError(400, "模拟涨跌幅参数无效") from exc
                    sim_wl = list(user.watchlists) + [{"market": mkt, "symbol": ticker, "urgent": 1}]
                    sim_user = replace(user, plan="pro_19_9", watchlists=sim_wl)
                    built = build_user_message(sim_user, mkt, "intraday", f"⚡ [模拟] {ticker}", [sig], "")
                    assert built is not None
                    title, body = "[模拟测试] " + built[0], built[1]
                else:
                    limits = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["basic_9_9"])
                    title = "✅ AutoPush 通道连通性测试"
                    body = "\n".join([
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
            except OperatorSchemaMissing as exc:
                self._reply(503, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                print(f"[SaaS-Portal] Internal error ({type(exc).__name__})", file=sys.stderr)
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
    parser = argparse.ArgumentParser(description="AutoPush 站长管理后台（发卡、订阅管理、通道与自选配置、测试推送）")
    parser.add_argument("--host", default=os.getenv("SAAS_PORTAL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8787")))
    parser.add_argument("--db", default=None, help="显式指定本地 SQLite 数据库路径")
    parser.add_argument("--admin-token", default=None, help="站长管理口令（默认读取 SAAS_ADMIN_TOKEN 或随机生成）")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args(argv)

    if not os.getenv("SAAS_SECRET_KEY", "").strip():
        print("错误：请先设置至少 8 位的 SAAS_SECRET_KEY 环境变量（用于字段级加密用户推送凭证）。", file=sys.stderr)
        return 1

    from src.saas.release import run_cloud, use_pinned_cloud
    if use_pinned_cloud(args, argv):
        return run_cloud("web_portal", args)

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
    admin_url = f"http://{display_host}:{bound_port}/#admin={app.admin_token}"
    backend = "Supabase 云端数据库" if isinstance(app.store, SupabaseSaasStore) else f"本地 SQLite ({app.store.db_path})"

    print("AutoPush 站长管理后台已启动（仅站长使用，无用户自助入口）", flush=True)
    print(f"存储后端：{backend}", flush=True)
    print(f"后台地址：{admin_url}", flush=True)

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
