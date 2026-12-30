"""Dual-backend SaaS subscription store: local SQLite + cloud Supabase PostgREST (pure stdlib)."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
import secrets
import sqlite3
import ssl
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from src.http_utils import get_ssl_context
from src.saas.dispatch_journal import Journal, SQLITE_DDL
from src.saas.crypto import decrypt_secret, encrypt_secret, resolve_secret_key

SUPPORTED_CHANNELS: frozenset[str] = frozenset({"feishu", "wecom", "bark", "pushplus"})
SUPPORTED_MARKETS: frozenset[str] = frozenset({"us", "cn"})

PLAN_LIMITS: dict[str, dict[str, Any]] = {
    "basic_9_9": {
        "label": "9.9元A股标准版",
        # 9.9 送 3 只 A 股自选（不含美股、不含盘中预警），用于日报/周报个性化
        "max_watchlist": 3,
        "max_urgent": 0,
        "us_full_access": False,
    },
    "pro_19_9": {
        "label": "19.9元A股+美股专业版",
        "max_watchlist": 10,
        "max_urgent": 3,
        "us_full_access": True,
    },
}

# 指数回撤加仓提醒的标的目录：key 必须与 config/dca.json 里的 ticker 完全一致。
# scope=all 表示 9.9/19.9 都可勾选；scope=pro 表示仅 19.9 专业版（美股标的）。
DCA_INDEX_CATALOG: tuple[dict[str, str], ...] = (
    {"key": "QQQ", "label": "QQQ · 纳指100", "market": "US", "scope": "pro"},
    {"key": "VOO", "label": "VOO · 标普500", "market": "US", "scope": "pro"},
    {"key": "sh000510", "label": "中证A500", "market": "CN", "scope": "all"},
    {"key": "sh000300", "label": "沪深300", "market": "CN", "scope": "all"},
    {"key": "sz399006", "label": "创业板指", "market": "CN", "scope": "all"},
    {"key": "sh000688", "label": "科创50", "market": "CN", "scope": "all"},
)
DCA_TARGET_KEYS: dict[str, dict[str, str]] = {c["key"]: c for c in DCA_INDEX_CATALOG}
# 空串 = 老数据，按默认策略解析；"none" = 站长明确全部取消勾选。
DCA_TARGET_NONE = "none"


def allowed_dca_keys(plan: str) -> list[str]:
    """按套餐返回可勾选标的（保持目录顺序）。"""
    return [
        c["key"]
        for c in DCA_INDEX_CATALOG
        if c["scope"] == "all" or plan == "pro_19_9"
    ]


def resolve_dca_targets(raw: str, plan: str = "", us_dca_enabled: bool = False) -> list[str]:
    """把库里存的 dca_targets 解析成实际要推送的标的列表。

    - "none"            → 明确全部不勾选
    - "QQQ,sh000300"    → 只推勾选的这些
    - ""（老数据/未设置）→ 默认：全部 A 股宽基 + （19.9 且老开关为真时的 QQQ/VOO）
    """
    text = str(raw or "").strip().lower()
    if text == DCA_TARGET_NONE:
        return []
    allowed = allowed_dca_keys(plan)
    if text:
        picked = {part.strip() for part in text.split(",")}
        return [k for k in allowed if k.lower() in picked]
    if plan == "pro_19_9" and us_dca_enabled:
        return list(allowed)
    return [k for k in allowed if DCA_TARGET_KEYS[k]["scope"] == "all"]


def serialize_dca_targets(keys: list[str] | tuple[str, ...] | set[str]) -> str:
    """把勾选结果写回库：空列表存 "none"，否则存按目录顺序的逗号串。"""
    picked = {str(k).strip() for k in keys if str(k).strip() in DCA_TARGET_KEYS}
    ordered = [c["key"] for c in DCA_INDEX_CATALOG if c["key"] in picked]
    return DCA_TARGET_NONE if not ordered else ",".join(ordered)


_SQLITE_DDL = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS users (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_code           TEXT UNIQUE NOT NULL,
    plan               TEXT NOT NULL CHECK (plan IN ('basic_9_9', 'pro_19_9')),
    expires_at         TEXT NOT NULL,
    channel_type       TEXT NOT NULL DEFAULT '',
    channel_target_enc TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'expired')),
    note                TEXT NOT NULL DEFAULT '',
    us_dca_enabled      INTEGER NOT NULL DEFAULT 0 CHECK (us_dca_enabled IN (0, 1)),
    vol_monitor_enabled INTEGER NOT NULL DEFAULT 0 CHECK (vol_monitor_enabled IN (0, 1)),
    policy_alert_enabled INTEGER NOT NULL DEFAULT 0 CHECK (policy_alert_enabled IN (0, 1)),
    ai_analysis_enabled  INTEGER NOT NULL DEFAULT 0 CHECK (ai_analysis_enabled IN (0, 1)),
    dca_targets          TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_watchlists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    market     TEXT NOT NULL CHECK (market IN ('us', 'cn')),
    symbol     TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    urgent     INTEGER NOT NULL DEFAULT 0 CHECK (urgent IN (0, 1)),
    spotlight  INTEGER NOT NULL DEFAULT 0 CHECK (spotlight IN (0, 1)),
    verified   INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    created_at TEXT NOT NULL,
    UNIQUE (user_id, market, symbol)
);
CREATE TABLE IF NOT EXISTS redeem_codes (
    code       TEXT PRIMARY KEY,
    plan       TEXT NOT NULL CHECK (plan IN ('basic_9_9', 'pro_19_9')),
    days       INTEGER NOT NULL CHECK (days > 0),
    note       TEXT NOT NULL DEFAULT '',
    used_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    used_at    TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    batch_id   TEXT NOT NULL,
    market     TEXT NOT NULL CHECK (market IN ('us', 'cn', 'dca')),
    part_hash  TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('sending', 'accepted', 'failed', 'retry')),
    code       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, batch_id, market, part_hash)
);
CREATE TABLE IF NOT EXISTS heartbeats (
    runner_role TEXT NOT NULL,
    market      TEXT NOT NULL,
    batch_id    TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'ok',
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (runner_role, market)
);
CREATE INDEX IF NOT EXISTS idx_users_status_expires ON users (status, expires_at);
CREATE INDEX IF NOT EXISTS idx_watchlists_user ON user_watchlists (user_id);
CREATE INDEX IF NOT EXISTS idx_delivery_batch ON delivery_logs (batch_id, market);
"""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso(val: str) -> datetime:
    dt = datetime.fromisoformat(val)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _norm_symbol(market: str, symbol: str) -> str:
    s = str(symbol or "").strip().upper()
    if market == "us":
        return s.replace(".", "-")
    return s


def _make_token(prefix: str, groups: int = 2) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    parts = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(groups)]
    return f"{prefix}-" + "-".join(parts)


@dataclass
class Subscriber:
    id: int
    sub_code: str
    plan: str
    expires_at: str
    channel_type: str
    channel_target: str
    status: str
    watchlists: list[dict[str, Any]]
    note: str = ""
    us_dca_enabled: bool = False
    vol_monitor_enabled: bool = False
    policy_alert_enabled: bool = False
    ai_analysis_enabled: bool = False
    dca_targets: str = ""

    def is_active(self, now: datetime | None = None) -> bool:
        return self.status == "active" and _parse_iso(self.expires_at) > _utc_now(now)

    def days_remaining(self, now: datetime | None = None) -> int:
        delta = _parse_iso(self.expires_at) - _utc_now(now)
        return max(0, int(delta.total_seconds() // 86400))

    def dca_selected(self) -> list[str]:
        """当前实际会收到的指数回撤标的（已按套餐过滤）。"""
        return resolve_dca_targets(self.dca_targets, self.plan, self.us_dca_enabled)


def _validate_watchlist_quota(plan: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enforce combined US+CN watchlist quota (e.g. pro_19_9: max 10 total, max 3 urgent)."""
    if plan not in PLAN_LIMITS:
        raise ValueError(f"不支持的套餐类型: {plan}")
    limits = PLAN_LIMITS[plan]
    max_total = int(limits["max_watchlist"])
    max_urgent = int(limits["max_urgent"])

    cleaned: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    urgent_count = 0

    for raw in items:
        market = str(raw.get("market") or "").strip().lower()
        if market not in SUPPORTED_MARKETS:
            raise ValueError(f"无效市场类型: {market}（仅支持 us / cn）")
        if market == "us" and not limits.get("us_full_access", False):
            raise ValueError(f"{limits['label']}仅支持 A 股自选，美股自选属于「19.9元A股+美股专业版」权益")
        symbol = _norm_symbol(market, str(raw.get("symbol") or ""))
        if not symbol:
            raise ValueError("股票代码不能为空")
        key = (market, symbol)
        if key in seen:
            continue
        seen.add(key)
        urgent = 1 if raw.get("urgent") else 0
        spotlight = 1 if (market == "us" and raw.get("spotlight")) else 0
        urgent_count += urgent
        cleaned.append(
            {
                "market": market,
                "symbol": symbol,
                "name": str(raw.get("name") or symbol).strip(),
                "urgent": urgent,
                "spotlight": spotlight,
                "verified": int(bool(raw.get("verified"))),
            }
        )

    if len(cleaned) > max_total:
        scope = "美股+A股合计" if limits.get("us_full_access", False) else "A 股"
        raise ValueError(f"{limits['label']}最多收藏 {max_total} 只股票（{scope}），当前提交 {len(cleaned)} 只")
    if urgent_count > max_urgent:
        raise ValueError(f"{limits['label']}最多开启 {max_urgent} 只盘中实时提醒，当前勾选 {urgent_count} 只")
    return cleaned


def _validate_channel(channel_type: str, channel_target: str) -> tuple[str, str]:
    ctype = str(channel_type or "").strip().lower()
    target = str(channel_target or "").strip()
    if ctype not in SUPPORTED_CHANNELS:
        raise ValueError(f"不支持的推送通道: {ctype}（可选: {', '.join(sorted(SUPPORTED_CHANNELS))}）")
    if not target:
        raise ValueError("推送地址或 Token 不能为空")
    if ctype in {"feishu", "wecom", "bark"} and not target.startswith(("https://", "http://")):
        raise ValueError(f"{ctype} 通道需要填写完整的 http(s):// 地址")
    return ctype, target


def _extend_expiry(current_expires: str | None, days: int, now: datetime) -> str:
    base = now
    if current_expires:
        prev = _parse_iso(current_expires)
        if prev > base:
            base = prev
    return _iso(base + timedelta(days=days))


def reuse_sqlite(operation):
    """One connection per worker and delivery. No transaction spans a network call."""
    @wraps(operation)
    def execute(store, *args, **kwargs):
        if not isinstance(store, SqliteSaasStore) or getattr(store._worker, "conn", None):
            return operation(store, *args, **kwargs)
        conn = store._open()
        store._worker.conn = conn
        try:
            return operation(store, *args, **kwargs)
        finally:
            del store._worker.conn
            conn.close()
    return execute


def invalidate_revoked_plans(operation):
    """Inspect open plans before a regrant and after a revocation, including paused accounts."""
    from inspect import signature
    params = signature(operation)

    @wraps(operation)
    def execute(store, *args, **kwargs):
        bound = params.bind(store, *args, **kwargs)
        code = bound.arguments.get("sub_code")
        if not code:
            # A brand-new subscriber has no prior delivery plans.
            return operation(store, *args, **kwargs)
        now = _utc_now(bound.arguments.get("now"))
        before = store.get_user_by_sub_code(code)
        journal = Journal(store)
        if before:
            journal.revoke_invalidated(before, now)
        value = operation(store, *args, **kwargs)
        after = value[0] if isinstance(value, tuple) else value
        if after:
            journal.revoke_invalidated(after, now)
        return value
    return execute


class Entitlements:
    """Both backends use identical rules and apply a form as a single update."""
    FLAGS = ("us_dca_enabled", "vol_monitor_enabled", "policy_alert_enabled", "ai_analysis_enabled")

    @classmethod
    def _validated_settings(cls, plan, changes):
        flags = {}
        for name in cls.FLAGS:
            if name in changes:
                value = changes[name]
                if value not in (0, 1, True, False):
                    raise ValueError("开关必须为布尔值")
                flags[name] = int(value)
        if plan != "pro_19_9":
            if flags.get("us_dca_enabled"):
                raise ValueError("美股指数回撤加仓提醒仅限 19.9 元专业版开启")
            if flags.get("vol_monitor_enabled"):
                raise ValueError("VIX & VXN 波动率监测提醒仅限 19.9 元专业版开启")
        if "dca_targets" in changes:
            if not isinstance(changes["dca_targets"], list):
                raise ValueError("dca_targets 必须是数组")
            targets = [str(k).strip() for k in changes["dca_targets"]]
            if any(k not in DCA_TARGET_KEYS for k in targets):
                raise ValueError("存在未知的指数代码")
            allowed = [k for k in targets if k in allowed_dca_keys(plan)]
            flags["dca_targets"] = serialize_dca_targets(allowed)
            flags["us_dca_enabled"] = int(any(DCA_TARGET_KEYS[k]["market"] == "US" for k in allowed))
        if not flags:
            raise ValueError("未指定有效权益")
        return flags

    def set_us_dca_enabled(self, sub_code, enabled, now=None):
        return self.set_entitlements(sub_code, {"us_dca_enabled": enabled}, now)

    def set_vol_monitor_enabled(self, sub_code, enabled, now=None):
        return self.set_entitlements(sub_code, {"vol_monitor_enabled": enabled}, now)

    def set_policy_alert_enabled(self, sub_code, enabled, now=None):
        return self.set_entitlements(sub_code, {"policy_alert_enabled": enabled}, now)

    def set_ai_analysis_enabled(self, sub_code, enabled, now=None):
        return self.set_entitlements(sub_code, {"ai_analysis_enabled": enabled}, now)

    def set_dca_targets(self, sub_code, targets, now=None):
        return self.set_entitlements(sub_code, {"dca_targets": targets}, now)


class SqliteSaasStore(Entitlements):
    """SQLite-backed SaaS store with WAL mode, strict quotas, encrypted credentials, and atomic delivery locks."""

    def __init__(self, db_path: str | Path, secret_key: str | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.secret_key = resolve_secret_key(secret_key)
        self._worker = threading.local()
        self._init_schema()

    def _open(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def _session(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        owned = getattr(self._worker, "conn", None)
        conn = owned or self._open()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            if owned is None:
                conn.close()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(_SQLITE_DDL)
            conn.executescript(SQLITE_DDL)
            conn.execute("BEGIN IMMEDIATE")
            if "verified" not in {r[1] for r in conn.execute("PRAGMA table_info(user_watchlists)")}:
                conn.execute("ALTER TABLE user_watchlists ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
            for tbl in ("users", "redeem_codes"):
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "note" not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN note TEXT NOT NULL DEFAULT ''")
                if tbl == "users" and "us_dca_enabled" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN us_dca_enabled INTEGER NOT NULL DEFAULT 0")
                if tbl == "users" and "vol_monitor_enabled" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN vol_monitor_enabled INTEGER NOT NULL DEFAULT 0")
                if tbl == "users" and "policy_alert_enabled" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN policy_alert_enabled INTEGER NOT NULL DEFAULT 0")
                if tbl == "users" and "ai_analysis_enabled" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN ai_analysis_enabled INTEGER NOT NULL DEFAULT 0")
                if tbl == "users" and "dca_targets" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN dca_targets TEXT NOT NULL DEFAULT ''")
            conn.commit()
        finally:
            conn.close()

    def _hydrate_user(self, conn: sqlite3.Connection, row: sqlite3.Row, watchlist=None) -> Subscriber:
        wrows = watchlist if watchlist is not None else conn.execute(
            "SELECT market, symbol, name, urgent, spotlight, verified FROM user_watchlists WHERE user_id = ? ORDER BY market, symbol",
            (row["id"],),
        ).fetchall()
        raw_enc = row["channel_target_enc"] or ""
        target = decrypt_secret(raw_enc, self.secret_key) if raw_enc else ""
        keys = set(row.keys())
        return Subscriber(
            id=int(row["id"]),
            sub_code=str(row["sub_code"]),
            plan=str(row["plan"]),
            expires_at=str(row["expires_at"]),
            channel_type=str(row["channel_type"] or ""),
            channel_target=target,
            status=str(row["status"]),
            watchlists=[{**dict(w), "verified": bool(w["verified"])} for w in wrows],
            note=str(row["note"] or "") if "note" in keys else "",
            us_dca_enabled=bool(int(row["us_dca_enabled"] or 0)) if "us_dca_enabled" in keys else False,
            vol_monitor_enabled=bool(int(row["vol_monitor_enabled"] or 0)) if "vol_monitor_enabled" in keys else False,
            policy_alert_enabled=bool(int(row["policy_alert_enabled"] or 0)) if "policy_alert_enabled" in keys else False,
            ai_analysis_enabled=bool(int(row["ai_analysis_enabled"] or 0)) if "ai_analysis_enabled" in keys else False,
            dca_targets=str(row["dca_targets"] or "") if "dca_targets" in keys else "",
        )

    def generate_codes(
        self,
        plan: str,
        days: int,
        count: int = 1,
        note: str = "",
        now: datetime | None = None,
    ) -> list[str]:
        if plan not in PLAN_LIMITS:
            raise ValueError(f"不支持的套餐类型: {plan}")
        if days <= 0 or count <= 0:
            raise ValueError("days 和 count 必须大于 0")
        clean_note = str(note or "").strip()[:80]
        prefix = "PRO" if plan == "pro_19_9" else "STD"
        ts = _iso(_utc_now(now))
        created: list[str] = []
        with self._session(immediate=True) as conn:
            while len(created) < count:
                code = _make_token(f"{prefix}{days}D", groups=2)
                try:
                    conn.execute(
                        "INSERT INTO redeem_codes (code, plan, days, note, created_at) VALUES (?, ?, ?, ?, ?)",
                        (code, plan, days, clean_note, ts),
                    )
                    created.append(code)
                except sqlite3.IntegrityError:
                    continue
        return created

    def update_code_note(self, code: str, note: str) -> dict[str, Any]:
        clean_code = str(code or "").strip().upper()
        clean_note = str(note or "").strip()[:80]
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (clean_code,)).fetchone()
            if not row:
                raise ValueError("卡密不存在")
            conn.execute("UPDATE redeem_codes SET note = ? WHERE code = ?", (clean_note, clean_code))
            return {"code": clean_code, "note": clean_note}

    def update_user_note(self, sub_code: str, note: str, now: datetime | None = None) -> Subscriber:
        clean_note = str(note or "").strip()[:80]
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            conn.execute("UPDATE users SET note = ?, updated_at = ? WHERE id = ?", (clean_note, ts, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    @invalidate_revoked_plans
    def set_entitlements(self, sub_code, changes, now=None):
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            values = self._validated_settings(row["plan"], changes)
            columns = ", ".join(f"{k} = ?" for k in values)
            conn.execute(f"UPDATE users SET {columns}, updated_at = ? WHERE id = ?",
                         (*values.values(), _iso(_utc_now(now)), row["id"]))
            return self._hydrate_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone())

    def redeem_code(
        self,
        code: str,
        sub_code: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> Subscriber:
        return self.redeem_details(code, sub_code, note, now)[0]

    @invalidate_revoked_plans
    def redeem_details(
        self,
        code: str,
        sub_code: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> tuple[Subscriber, str | None]:
        clean_code = str(code or "").strip().upper()
        if not clean_code:
            raise ValueError("卡密不能为空")
        cur_dt = _utc_now(now)
        ts = _iso(cur_dt)

        with self._session(immediate=True) as conn:
            crow = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (clean_code,)).fetchone()
            if not crow:
                raise ValueError("卡密不存在")
            if crow["used_by"] is not None or crow["used_at"] is not None:
                raise ValueError("该卡密已被兑换使用")

            plan = str(crow["plan"])
            days = int(crow["days"])
            code_note = str(crow["note"] or "") if "note" in crow.keys() else ""
            final_note = str(note).strip()[:80] if (note is not None and str(note).strip()) else code_note

            previous_expiry = None
            if sub_code and sub_code.strip():
                urow = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
                if not urow:
                    raise ValueError("指定的订阅码不存在")
                previous_expiry = str(urow["expires_at"])
                new_exp = _extend_expiry(previous_expiry, days, cur_dt)
                final_plan = "pro_19_9" if (plan == "pro_19_9" or urow["plan"] == "pro_19_9") else plan
                existing_note = str(urow["note"] or "") if "note" in urow.keys() else ""
                merged_note = existing_note or final_note
                conn.execute(
                    "UPDATE users SET plan = ?, expires_at = ?, status = 'active', note = ?, updated_at = ? WHERE id = ?",
                    (final_plan, new_exp, merged_note, ts, urow["id"]),
                )
                user_id = int(urow["id"])
            else:
                new_exp = _extend_expiry(None, days, cur_dt)
                while True:
                    new_sub = _make_token("AP", groups=2)
                    try:
                        cur = conn.execute(
                            "INSERT INTO users (sub_code, plan, expires_at, status, note, created_at, updated_at) VALUES (?, ?, ?, 'active', ?, ?, ?)",
                            (new_sub, plan, new_exp, final_note, ts, ts),
                        )
                        user_id = int(cur.lastrowid)
                        break
                    except sqlite3.IntegrityError:
                        continue

            conn.execute(
                "UPDATE redeem_codes SET used_by = ?, used_at = ? WHERE code = ?",
                (user_id, ts, clean_code),
            )
            urow = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._hydrate_user(conn, urow), previous_expiry

    def get_user_by_sub_code(self, sub_code: str) -> Subscriber | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (str(sub_code or "").strip().upper(),)).fetchone()
            return self._hydrate_user(conn, row) if row else None

    @invalidate_revoked_plans
    def bind_channel(self, sub_code: str, channel_type: str, channel_target: str, now: datetime | None = None) -> Subscriber:
        ctype, target = _validate_channel(channel_type, channel_target)
        enc = encrypt_secret(target, self.secret_key)
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            conn.execute(
                "UPDATE users SET channel_type = ?, channel_target_enc = ?, updated_at = ? WHERE id = ?",
                (ctype, enc, ts, row["id"]),
            )
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    @invalidate_revoked_plans
    def set_user_status(self, sub_code: str, status: str, now: datetime | None = None) -> Subscriber:
        clean_status = str(status or "").strip().lower()
        if clean_status not in {"active", "paused"}:
            raise ValueError("状态仅支持 active 或 paused")
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            conn.execute(
                "UPDATE users SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, ts, row["id"]),
            )
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def delete_user(self, sub_code: str) -> dict[str, Any]:
        clean_sub = str(sub_code or "").strip().upper()
        if not clean_sub:
            raise ValueError("订阅码不能为空")
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT id, sub_code FROM users WHERE sub_code = ?", (clean_sub,)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            uid = int(row["id"])
            del_wl = conn.execute("DELETE FROM user_watchlists WHERE user_id = ?", (uid,)).rowcount
            del_logs = conn.execute("DELETE FROM delivery_logs WHERE user_id = ?", (uid,)).rowcount
            del_codes = conn.execute("DELETE FROM redeem_codes WHERE used_by = ?", (uid,)).rowcount
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            return {
                "sub_code": clean_sub,
                "deleted_watchlists": int(del_wl),
                "deleted_deliveries": int(del_logs),
                "deleted_codes": int(del_codes),
            }

    @invalidate_revoked_plans
    def set_watchlist(self, sub_code: str, items: list[dict[str, Any]], now: datetime | None = None) -> Subscriber:
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            cleaned = _validate_watchlist_quota(str(row["plan"]), items)
            conn.execute("DELETE FROM user_watchlists WHERE user_id = ?", (row["id"],))
            for it in cleaned:
                conn.execute(
                    "INSERT INTO user_watchlists (user_id, market, symbol, name, urgent, spotlight, verified, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (row["id"], it["market"], it["symbol"], it["name"], it["urgent"], it["spotlight"], it["verified"], ts),
                )
            conn.execute("UPDATE users SET updated_at = ? WHERE id = ?", (ts, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def list_active_users(self, now: datetime | None = None) -> list[Subscriber]:
        now_iso = _iso(_utc_now(now))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE status = 'active' AND expires_at > ? ORDER BY id",
                (now_iso,),
            ).fetchall()
            grouped = {}
            for item in conn.execute(
                "SELECT w.user_id, w.market, w.symbol, w.name, w.urgent, w.spotlight, w.verified "
                "FROM user_watchlists w JOIN users u ON u.id=w.user_id "
                "WHERE u.status='active' AND u.expires_at > ? ORDER BY w.user_id, w.market, w.symbol",
                (now_iso,),
            ):
                entry = dict(item)
                grouped.setdefault(entry.pop("user_id"), []).append(entry)
            return [self._hydrate_user(conn, r, grouped.get(r["id"], [])) for r in rows]

    def merged_watchlist_symbols(self, market: str, now: datetime | None = None) -> set[str]:
        m = market.strip().lower()
        now_iso = _iso(_utc_now(now))
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT w.symbol
                FROM user_watchlists w
                JOIN users u ON u.id = w.user_id
                WHERE w.market = ? AND u.status = 'active' AND u.expires_at > ?
                """,
                (m, now_iso),
            ).fetchall()
            return {str(r["symbol"]) for r in rows}

    def merged_spotlight_symbols(self, now: datetime | None = None) -> set[str]:
        now_iso = _iso(_utc_now(now))
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT w.symbol
                FROM user_watchlists w
                JOIN users u ON u.id = w.user_id
                WHERE w.market = 'us' AND w.spotlight = 1 AND u.status = 'active' AND u.expires_at > ?
                """,
                (now_iso,),
            ).fetchall()
            return {str(r["symbol"]) for r in rows}

    def claim_delivery_lock(
        self,
        user_id: int,
        batch_id: str,
        market: str,
        part_hash: str,
        stale_minutes: int = 10,
        now: datetime | None = None,
    ) -> bool:
        """Atomically claim send rights via UNIQUE(user_id, batch_id, market, part_hash).

        Reclaims failed/retry or stale sending rows, while never resending accepted deliveries.
        """
        ref_now = _utc_now(now)
        ts = _iso(ref_now)
        stale_cutoff = _iso(ref_now - timedelta(minutes=stale_minutes))
        with self._session(immediate=True) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO delivery_logs (user_id, batch_id, market, part_hash, status, code, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'sending', '', ?, ?)
                """,
                (user_id, batch_id, market, part_hash, ts, ts),
            )
            if cur.rowcount == 1:
                return True
            reclaim = conn.execute(
                """
                UPDATE delivery_logs
                SET status = 'sending', code = '', updated_at = ?
                WHERE user_id = ? AND batch_id = ? AND market = ? AND part_hash = ?
                  AND (status IN ('failed', 'retry') OR (status = 'sending' AND updated_at < ?))
                """,
                (ts, user_id, batch_id, market, part_hash, stale_cutoff),
            )
            return reclaim.rowcount == 1

    def update_delivery_status(
        self,
        user_id: int,
        batch_id: str,
        market: str,
        part_hash: str,
        status: str,
        code: str = "",
        now: datetime | None = None,
    ) -> None:
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            conn.execute(
                """
                UPDATE delivery_logs
                SET status = ?, code = ?, updated_at = ?
                WHERE user_id = ? AND batch_id = ? AND market = ? AND part_hash = ?
                """,
                (status, code, ts, user_id, batch_id, market, part_hash),
            )

    def list_recent_deliveries(self, user_id: int | None = None, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        with self._session() as conn:
            if user_id is not None:
                rows = conn.execute(
                    "SELECT user_id, batch_id, market, part_hash, status, code, updated_at FROM delivery_logs WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (user_id, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT user_id, batch_id, market, part_hash, status, code, updated_at FROM delivery_logs ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            legacy = [dict(r) for r in rows]
        newer = Journal(self).recent(user_id, lim)
        return sorted(legacy + newer, key=lambda row: row["updated_at"], reverse=True)[:lim]

    def has_delivery_since(
        self,
        user_id: int,
        market: str,
        since_iso: str,
        batch_like: str = "",
        batch_not_like: str = "",
    ) -> bool:
        """Whether this user already received (or is sending) anything in this market since `since_iso`.

        Used by quiet receipts to avoid sending "nothing happened" right after a real alert.
        `*` works as the SQL wildcard here so callers can stay backend-agnostic.
        """
        sql = (
            "SELECT 1 FROM delivery_logs WHERE user_id = ? AND market = ? AND created_at >= ?"
            " AND status IN ('accepted', 'sending')"
        )
        params: list[Any] = [user_id, market, since_iso]
        if batch_like:
            sql += " AND batch_id LIKE ?"
            params.append(batch_like.replace("*", "%"))
        if batch_not_like:
            sql += " AND batch_id NOT LIKE ?"
            params.append(batch_not_like.replace("*", "%"))
        sql += " LIMIT 1"
        with self._session() as conn:
            return conn.execute(sql, params).fetchone() is not None

    def record_heartbeat(
        self,
        runner_role: str,
        market: str,
        batch_id: str,
        status: str = "ok",
        now: datetime | None = None,
    ) -> None:
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO heartbeats (runner_role, market, batch_id, status, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(runner_role, market) DO UPDATE SET
                    batch_id = excluded.batch_id,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (runner_role, market, batch_id, status, ts),
            )

    def get_heartbeat(self, runner_role: str, market: str) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM heartbeats WHERE runner_role = ? AND market = ?",
                (runner_role, market),
            ).fetchone()
            return dict(row) if row else None

    def get_all_heartbeats(self) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM heartbeats ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

    def list_redeem_codes(self, limit: int = 50, unused_only: bool = False) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        where = "WHERE rc.used_by IS NULL AND rc.used_at IS NULL" if unused_only else ""
        with self._session() as conn:
            rows = conn.execute(
                f"""
                SELECT rc.code, rc.plan, rc.days, rc.note, rc.used_by, u.sub_code AS used_by_sub_code, rc.used_at, rc.created_at
                FROM redeem_codes rc
                LEFT JOIN users u ON u.id = rc.used_by
                {where}
                ORDER BY rc.created_at DESC, rc.code DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_users(self, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.sub_code, u.plan, u.expires_at, u.channel_type,
                       CASE WHEN u.channel_target_enc != '' THEN 1 ELSE 0 END AS channel_configured,
                       u.status, u.note, u.us_dca_enabled, u.vol_monitor_enabled, u.policy_alert_enabled, u.ai_analysis_enabled, u.dca_targets, u.created_at, u.updated_at,
                       COUNT(w.id) AS watchlist_count,
                       COALESCE(SUM(w.urgent), 0) AS urgent_count
                FROM users u
                LEFT JOIN user_watchlists w ON w.user_id = u.id
                GROUP BY u.id
                ORDER BY u.id DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "sub_code": str(r["sub_code"]),
                    "plan": str(r["plan"]),
                    "expires_at": str(r["expires_at"]),
                    "channel_type": str(r["channel_type"] or ""),
                    "channel_configured": bool(r["channel_configured"]),
                    "status": str(r["status"]),
                    "note": str(r["note"] or ""),
                    "us_dca_enabled": bool(int(r["us_dca_enabled"] or 0)),
                    "vol_monitor_enabled": bool(int(r["vol_monitor_enabled"] or 0)),
                    "policy_alert_enabled": bool(int(r["policy_alert_enabled"] or 0)),
                    "ai_analysis_enabled": bool(r["ai_analysis_enabled"]),
                    "dca_targets": str(r["dca_targets"] or "") if "dca_targets" in set(r.keys()) else "",
                    "dca_selected": resolve_dca_targets(
                        str(r["dca_targets"] or "") if "dca_targets" in set(r.keys()) else "",
                        str(r["plan"]),
                        bool(int(r["us_dca_enabled"] or 0)),
                    ),
                    "watchlist_count": int(r["watchlist_count"]),
                    "urgent_count": int(r["urgent_count"]),
                    "created_at": str(r["created_at"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ]

    def admin_page(self, kind: str, search: str, state: str, page: int, page_size: int) -> dict[str, Any]:
        term = search.casefold()
        if kind == "codes":
            source = "redeem_codes c LEFT JOIN users u ON u.id=c.used_by"
            condition = "(instr(lower(c.code), ?) OR instr(lower(c.note), ?) OR instr(lower(coalesce(u.sub_code,'')), ?))"
            args = [term] * 3
            if state in {"used", "unused"}:
                condition += (" AND (c.used_at IS NOT NULL OR c.used_by IS NOT NULL)" if state == "used"
                              else " AND c.used_at IS NULL AND c.used_by IS NULL")
            fields = "c.*,u.sub_code AS used_by_sub_code"
            order = "c.created_at DESC,c.code DESC"
        else:
            source = "users u"
            condition = "(instr(lower(u.sub_code), ?) OR instr(lower(u.note), ?))"
            args = [term, term]
            fields = """u.id,u.sub_code,u.plan,u.expires_at,u.channel_type,
                        u.channel_target_enc != '' AS channel_configured,u.status,u.note,
                        u.us_dca_enabled,u.vol_monitor_enabled,u.policy_alert_enabled,u.ai_analysis_enabled,u.dca_targets,
                        u.created_at,u.updated_at,(SELECT COUNT(*) FROM user_watchlists w WHERE w.user_id=u.id) AS watchlist_count,
                        (SELECT COUNT(*) FROM user_watchlists w WHERE w.user_id=u.id AND w.urgent=1) AS urgent_count"""
            order = "u.id DESC"
        with self._session() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM {source} WHERE {condition}", args).fetchone()[0]
            page = min(page, max(1, (total + page_size - 1) // page_size))
            rows = [dict(r) for r in conn.execute(
                f"SELECT {fields} FROM {source} WHERE {condition} ORDER BY {order} LIMIT ? OFFSET ?",
                [*args, page_size, (page - 1) * page_size],
            )]
        if kind == "users":
            for row in rows:
                row["dca_selected"] = resolve_dca_targets(row["dca_targets"], row["plan"], bool(row["us_dca_enabled"]))
        return {"rows": rows, "total": total, "page": page, "page_size": page_size}

    def admin_overview(self, limit_codes: int = 80, limit_users: int = 120, now: datetime | None = None) -> dict[str, Any]:
        return {
            "stats": self.stats_summary(now=now),
            "codes": self.list_redeem_codes(limit=limit_codes),
            "users": self.list_users(limit=limit_users),
            "note_schema_ready": True,
        }

    def stats_summary(self, now: datetime | None = None) -> dict[str, Any]:
        now_iso = _iso(_utc_now(now))
        with self._session() as conn:
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            active_basic = conn.execute(
                "SELECT COUNT(*) FROM users WHERE status='active' AND plan='basic_9_9' AND expires_at > ?",
                (now_iso,),
            ).fetchone()[0]
            active_pro = conn.execute(
                "SELECT COUNT(*) FROM users WHERE status='active' AND plan='pro_19_9' AND expires_at > ?",
                (now_iso,),
            ).fetchone()[0]
            unused_codes = conn.execute("SELECT COUNT(*) FROM redeem_codes WHERE used_by IS NULL AND used_at IS NULL").fetchone()[0]
            top_syms = conn.execute(
                """
                SELECT w.market, w.symbol, COUNT(*) AS cnt
                FROM user_watchlists w
                JOIN users u ON u.id = w.user_id
                WHERE u.status='active' AND u.expires_at > ?
                GROUP BY w.market, w.symbol
                ORDER BY cnt DESC, w.symbol ASC
                LIMIT 10
                """,
                (now_iso,),
            ).fetchall()
            hbs = conn.execute("SELECT * FROM heartbeats ORDER BY updated_at DESC").fetchall()
            return {
                "total_users": int(total_users),
                "total_codes": conn.execute("SELECT COUNT(*) FROM redeem_codes").fetchone()[0],
                "active_basic_9_9": int(active_basic),
                "active_pro_19_9": int(active_pro),
                "est_mrr_cny": round(int(active_basic) * 9.9 + int(active_pro) * 19.9, 2),
                "unused_redeem_codes": int(unused_codes),
                "top_watched": [dict(r) for r in top_syms],
                "heartbeats": [dict(r) for r in hbs],
            }


class OperatorSchemaMissing(RuntimeError):
    """An atomic operator RPC has not been installed on this database."""


class SupabaseSaasStore(Entitlements):
    """Zero-dependency Supabase PostgREST client implementing the exact same SaaS store interface."""

    def __init__(
        self,
        supabase_url: str,
        service_key: str,
        secret_key: str | None = None,
        timeout: int = 15,
        notes_fallback_path: str | Path | None = None,
    ) -> None:
        self.base_url = supabase_url.rstrip("/") + "/rest/v1"
        self.service_key = service_key.strip()
        if not self.base_url.startswith("https://") or not self.service_key:
            raise ValueError("需要有效的 SUPABASE_URL 和 SUPABASE_SERVICE_KEY")
        self.secret_key = resolve_secret_key(secret_key)
        self.timeout = timeout
        self._note_lock = threading.Lock()
        self._note_schema_ready: bool | None = None
        self._notes_fallback_path = Path(notes_fallback_path) if notes_fallback_path else (
            Path(__file__).resolve().parents[2] / "state" / "saas_notes_fallback.json"
        )

    @staticmethod
    def _is_missing_note_col(exc: Exception) -> bool:
        msg = str(exc).lower()
        return (
            "note" in msg
            or "us_dca_enabled" in msg
            or "vol_monitor_enabled" in msg
            or "policy_alert_enabled" in msg
            or "ai_analysis_enabled" in msg
            or "dca_targets" in msg
        ) and (
            "pgrst204" in msg or "42703" in msg or "does not exist" in msg or "could not find" in msg
        )

    def _load_fallback_notes(self) -> dict[str, dict[str, Any]]:
        with self._note_lock:
            try:
                data = json.loads(self._notes_fallback_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {
                        "codes": dict(data.get("codes") or {}),
                        "users": dict(data.get("users") or {}),
                        "us_dca": dict(data.get("us_dca") or {}),
                        "vol_monitor": dict(data.get("vol_monitor") or {}),
                        "policy_alert": dict(data.get("policy_alert") or {}),
                        "dca_targets": dict(data.get("dca_targets") or {}),
                        "ai_analysis": dict(data.get("ai_analysis") or {}),
                    }
            except (OSError, ValueError):
                pass
            return {"codes": {}, "users": {}, "us_dca": {}, "vol_monitor": {}, "policy_alert": {}, "dca_targets": {}, "ai_analysis": {}}

    def _save_fallback_note(self, kind: str, key: str, note: str) -> None:
        self._save_fallback_values(key, {kind: note})

    def _save_fallback_values(self, key, values):
        from src.watchlist_config import write_json
        with self._note_lock:
            path = self._notes_fallback_path
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(data, dict):
                raise ValueError("旧版兜底文件损坏，已停止写入")
            for kind, note in values.items():
                bucket = data.setdefault(kind, {})
                if note:
                    bucket[key] = note
                else:
                    bucket.pop(key, None)
            write_json(path, data)

    def _read_response(self, request, retry_read: bool) -> bytes:
        # Only a read may be replayed if the connection drops after the request.
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=get_ssl_context()) as response:
                return response.read()
        except urllib.error.HTTPError:
            raise
        except OSError as exc:
            if not retry_read or isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError):
                raise
        time.sleep(0.25)
        with urllib.request.urlopen(request, timeout=self.timeout, context=get_ssl_context()) as response:
            return response.read()

    def _request(
        self,
        method: str,
        table: str,
        query: dict[str, str] | None = None,
        payload: Any = None,
        prefer: str = "return=representation",
    ) -> Any:
        url = f"{self.base_url}/{table}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "apikey": self.service_key,
            "Accept": "application/json",
            "Prefer": prefer,
            "User-Agent": "AutomaticStockPush/3.1",
        }
        # New Supabase opaque keys (sb_secret_...) are not JWTs; sending them in Authorization triggers 401.
        if not self.service_key.startswith("sb_"):
            headers["Authorization"] = f"Bearer {self.service_key}"
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        retry_read = method == "GET" or (method == "POST" and table in {"rpc/autopush_page", "rpc/autopush_stats"})
        try:
            raw = self._read_response(req, retry_read).decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else []
        except urllib.error.HTTPError as exc:
            try:
                error = json.loads(exc.read(8192))
            except (ValueError, UnicodeError):
                error = {}
            error = error if isinstance(error, dict) else {}
            code = str(error.get("code") or "")
            code = code if re.fullmatch(r"(?:PGRST[0-9]{3}|[0-9A-Z]{5})", code) else "request_failed"
            # Database details may echo the entire input row. Keep only known schema identifiers.
            missing = [field for field in ("note", "dca_targets", "us_dca_enabled", "vol_monitor_enabled",
                       "policy_alert_enabled", "ai_analysis_enabled") if field in str(error.get("message", ""))]
            detail = " ".join([code, *missing])
            raise RuntimeError(f"Supabase {method} {table} failed ({exc.code}): {detail}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"Supabase {method} {table} unavailable ({type(exc).__name__})") from None

    def _build_subscriber(self, row: dict[str, Any], watchlists: list[dict[str, Any]]) -> Subscriber:
        raw_enc = row.get("channel_target_enc") or ""
        target = decrypt_secret(raw_enc, self.secret_key) if raw_enc else ""
        sub_code = str(row["sub_code"])
        fb = self._load_fallback_notes() if (
            "note" not in row
            or "us_dca_enabled" not in row
            or "vol_monitor_enabled" not in row
            or "policy_alert_enabled" not in row
            or "ai_analysis_enabled" not in row
            or "dca_targets" not in row
        ) else None
        note = str(row.get("note") or "") if "note" in row else str((fb or {}).get("users", {}).get(sub_code, ""))
        us_dca = (
            bool(int(row.get("us_dca_enabled") or 0))
            if "us_dca_enabled" in row
            else bool((fb or {}).get("us_dca", {}).get(sub_code, False))
        )
        vol_mon = (
            bool(int(row.get("vol_monitor_enabled") or 0))
            if "vol_monitor_enabled" in row
            else bool((fb or {}).get("vol_monitor", {}).get(sub_code, False))
        )
        pol_alert = (
            bool(int(row.get("policy_alert_enabled") or 0))
            if "policy_alert_enabled" in row
            else bool((fb or {}).get("policy_alert", {}).get(sub_code, False))
        )
        ai_analysis = (
            bool(int(row.get("ai_analysis_enabled") or 0))
            if "ai_analysis_enabled" in row
            else bool((fb or {}).get("ai_analysis", {}).get(sub_code, False))
        )
        dca_targets = (
            str(row.get("dca_targets") or "")
            if "dca_targets" in row
            else str((fb or {}).get("dca_targets", {}).get(sub_code, ""))
        )
        return Subscriber(
            id=int(row["id"]),
            sub_code=sub_code,
            plan=str(row["plan"]),
            expires_at=str(row["expires_at"]),
            channel_type=str(row.get("channel_type") or ""),
            channel_target=target,
            status=str(row["status"]),
            watchlists=[{**w, "verified": bool(w.get("verified"))} for w in watchlists],
            note=note,
            us_dca_enabled=us_dca,
            vol_monitor_enabled=vol_mon,
            policy_alert_enabled=pol_alert,
            ai_analysis_enabled=ai_analysis,
            dca_targets=dca_targets,
        )

    def _hydrate(self, row: dict[str, Any]) -> Subscriber:
        return self._hydrate_many([row])[0]

    def _id_pages(self, table: str, filters: dict[str, str]):
        """Bound the scan at its initial high-water ID. Providers may cap even a short page."""
        last = self._request("GET", table, query={**filters, "select": "id", "order": "id.desc", "limit": "1"})
        if not last:
            return
        ceiling = int(last[0]["id"])
        cursor = 0
        while cursor < ceiling:
            rows = self._request("GET", table, query={
                **filters, "and": f"(id.gt.{cursor},id.lte.{ceiling})", "order": "id.asc", "limit": "50",
            })
            if not rows:
                break
            ids = [int(row["id"]) for row in rows]
            if ids != sorted(set(ids)) or ids[0] <= cursor or ids[-1] > ceiling:
                raise RuntimeError("云端分页顺序异常，本轮扫描中止")
            yield rows
            cursor = ids[-1]

    def _hydrate_many(self, rows: list[dict[str, Any]]) -> list[Subscriber]:
        if not rows:
            return []
        ids = ",".join(str(int(r["id"])) for r in rows)
        by_uid: dict[int, list[dict[str, Any]]] = {}
        for page in self._id_pages("user_watchlists", {"user_id": f"in.({ids})"}):
            for row in page:
                by_uid.setdefault(int(row["user_id"]), []).append({
                    key: row.get(key) for key in ("market", "symbol", "name", "urgent", "spotlight", "verified")
                })
        return [self._build_subscriber(r, sorted(by_uid.get(int(r["id"]), []),
                    key=lambda w: (w["market"], w["symbol"]))) for r in rows]

    def generate_codes(
        self,
        plan: str,
        days: int,
        count: int = 1,
        note: str = "",
        now: datetime | None = None,
    ) -> list[str]:
        if plan not in PLAN_LIMITS:
            raise ValueError(f"不支持的套餐类型: {plan}")
        if days <= 0 or count <= 0:
            raise ValueError("days 和 count 必须大于 0")
        clean_note = str(note or "").strip()[:80]
        prefix = "PRO" if plan == "pro_19_9" else "STD"
        ts = _iso(_utc_now(now))
        rows = [
            {"code": _make_token(f"{prefix}{days}D", 2), "plan": plan, "days": days, "note": clean_note, "created_at": ts}
            for _ in range(count)
        ]
        try:
            inserted = self._request("POST", "redeem_codes", payload=rows)
            self._note_schema_ready = True
            return [str(r["code"]) for r in inserted]
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            stripped = [{k: v for k, v in r.items() if k != "note"} for r in rows]
            inserted = self._request("POST", "redeem_codes", payload=stripped)
            codes = [str(r["code"]) for r in inserted]
            if clean_note:
                for c in codes:
                    self._save_fallback_note("codes", c, clean_note)
            return codes

    def update_code_note(self, code: str, note: str) -> dict[str, Any]:
        clean_code = str(code or "").strip().upper()
        clean_note = str(note or "").strip()[:80]
        try:
            rows = self._request("PATCH", "redeem_codes", query={"code": f"eq.{clean_code}"}, payload={"note": clean_note})
            self._note_schema_ready = True
            if not rows:
                raise ValueError("卡密不存在")
            return {"code": clean_code, "note": clean_note}
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            crows = self._request("GET", "redeem_codes", query={"code": f"eq.{clean_code}", "select": "code", "limit": "1"})
            if not crows:
                raise ValueError("卡密不存在") from exc
            self._save_fallback_note("codes", clean_code, clean_note)
            return {"code": clean_code, "note": clean_note}

    def update_user_note(self, sub_code: str, note: str, now: datetime | None = None) -> Subscriber:
        clean_sub = str(sub_code or "").strip().upper()
        clean_note = str(note or "").strip()[:80]
        ts = _iso(_utc_now(now))
        try:
            rows = self._request(
                "PATCH",
                "users",
                query={"sub_code": f"eq.{clean_sub}"},
                payload={"note": clean_note, "updated_at": ts},
            )
            self._note_schema_ready = True
            if not rows:
                raise ValueError("订阅码不存在")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            user = self.get_user_by_sub_code(clean_sub)
            if not user:
                raise ValueError("订阅码不存在") from exc
            self._save_fallback_note("users", clean_sub, clean_note)
            user.note = clean_note
            return user

    @invalidate_revoked_plans
    def set_entitlements(self, sub_code, changes, now=None):
        code = str(sub_code or "").strip().upper()
        user = self.get_user_by_sub_code(code)
        if not user:
            raise ValueError("订阅码不存在")
        values = self._validated_settings(user.plan, changes)
        try:
            rows = self._request("PATCH", "users", query={"sub_code": f"eq.{code}", "plan": f"eq.{user.plan}"},
                                 payload={**values, "updated_at": _iso(_utc_now(now))})
            if not rows:
                raise ValueError("订阅状态已变化，请刷新后重试")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            self._save_fallback_values(code, {k.removesuffix("_enabled"): str(v or "") for k,v in values.items()})
            for k,v in values.items():
                setattr(user, k, v if k == "dca_targets" else bool(v))
            return user

    def get_user_by_sub_code(self, sub_code: str) -> Subscriber | None:
        clean = str(sub_code or "").strip().upper()
        if not clean:
            return None
        rows = self._request("GET", "users", query={"sub_code": f"eq.{clean}", "limit": "1"})
        return self._hydrate(rows[0]) if rows else None

    def redeem_code(
        self,
        code: str,
        sub_code: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> Subscriber:
        return self.redeem_details(code, sub_code, note, now)[0]

    @invalidate_revoked_plans
    def redeem_details(
        self,
        code: str,
        sub_code: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> tuple[Subscriber, str | None]:
        clean_code = str(code or "").strip().upper()
        if not clean_code:
            raise ValueError("卡密不能为空")
        result = self._operator_rpc("autopush_redeem", {
            "p_code": clean_code, "p_sub": str(sub_code or "").strip().upper(),
            "p_new_sub": _make_token("AP", 2), "p_note": str(note or "").strip()[:80],
            "p_now": _iso(_utc_now(now)),
        })
        if result.get("error"):
            raise ValueError(result["error"])
        return self._hydrate(result["subscriber"]), result.get("previous_expires_at")

    def import_fallback(self, entries: list[dict]) -> dict:
        return self._operator_rpc("autopush_import_fallback", {"p_entries": entries})

    def _operator_rpc(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            result = self._request("POST", "rpc/" + name, payload=payload)
        except RuntimeError as exc:
            if "PGRST202" in str(exc) or "(404)" in str(exc):
                raise OperatorSchemaMissing("云端数据库尚未安装运营迁移，请先执行 src/saas/schema.sql") from None
            raise
        if not isinstance(result, dict):
            raise RuntimeError("云端运营接口响应异常")
        return result

    @invalidate_revoked_plans
    def bind_channel(self, sub_code: str, channel_type: str, channel_target: str, now: datetime | None = None) -> Subscriber:
        ctype, target = _validate_channel(channel_type, channel_target)
        enc = encrypt_secret(target, self.secret_key)
        ts = _iso(_utc_now(now))
        rows = self._request(
            "PATCH",
            "users",
            query={"sub_code": f"eq.{sub_code.strip().upper()}"},
            payload={"channel_type": ctype, "channel_target_enc": enc, "updated_at": ts},
        )
        if not rows:
            raise ValueError("订阅码不存在")
        return self._hydrate(rows[0])

    @invalidate_revoked_plans
    def set_user_status(self, sub_code: str, status: str, now: datetime | None = None) -> Subscriber:
        clean_status = str(status or "").strip().lower()
        if clean_status not in {"active", "paused"}:
            raise ValueError("状态仅支持 active 或 paused")
        ts = _iso(_utc_now(now))
        rows = self._request(
            "PATCH",
            "users",
            query={"sub_code": f"eq.{sub_code.strip().upper()}"},
            payload={"status": clean_status, "updated_at": ts},
        )
        if not rows:
            raise ValueError("订阅码不存在")
        return self._hydrate(rows[0])

    def delete_user(self, sub_code: str) -> dict[str, Any]:
        clean_sub = str(sub_code or "").strip().upper()
        if not clean_sub:
            raise ValueError("订阅码不能为空")
        user = self.get_user_by_sub_code(clean_sub)
        if not user:
            raise ValueError("订阅码不存在")
        uid = user.id
        used_codes = self._request("GET", "redeem_codes", query={"used_by": f"eq.{uid}", "select": "code"})
        self._request("DELETE", "user_watchlists", query={"user_id": f"eq.{uid}"}, prefer="return=minimal")
        self._request("DELETE", "delivery_logs", query={"user_id": f"eq.{uid}"}, prefer="return=minimal")
        self._request("DELETE", "redeem_codes", query={"used_by": f"eq.{uid}"}, prefer="return=minimal")
        self._request("DELETE", "users", query={"id": f"eq.{uid}"}, prefer="return=minimal")
        for kind in ("users", "us_dca", "vol_monitor", "policy_alert", "ai_analysis"):
            self._save_fallback_note(kind, clean_sub, "")
        for c in used_codes:
            self._save_fallback_note("codes", str(c.get("code") or ""), "")
        return {
            "sub_code": clean_sub,
            "deleted_watchlists": len(user.watchlists),
            "deleted_codes": len(used_codes),
        }

    @invalidate_revoked_plans
    def set_watchlist(self, sub_code: str, items: list[dict[str, Any]], now: datetime | None = None) -> Subscriber:
        user = self.get_user_by_sub_code(sub_code)
        if not user:
            raise ValueError("订阅码不存在")
        cleaned = _validate_watchlist_quota(user.plan, items)
        ts = _iso(_utc_now(now))
        result = self._operator_rpc("autopush_watchlist", {"p_id":user.id, "p_plan":user.plan,
                                    "p_items":cleaned, "p_now":ts})
        if result.get("error"):
            raise ValueError(result["error"])
        return self._hydrate(result["subscriber"])

    def list_active_users(self, now: datetime | None = None) -> list[Subscriber]:
        now_iso = _iso(_utc_now(now))
        filters = {"status": "eq.active", "expires_at": f"gt.{now_iso}"}
        return [user for page in self._id_pages("users", filters) for user in self._hydrate_many(page)]

    def merged_watchlist_symbols(self, market: str, now: datetime | None = None) -> set[str]:
        m = market.strip().lower()
        return {w["symbol"] for u in self.list_active_users(now) for w in u.watchlists if w["market"] == m}

    def merged_spotlight_symbols(self, now: datetime | None = None) -> set[str]:
        return {
            w["symbol"]
            for u in self.list_active_users(now)
            for w in u.watchlists
            if w["market"] == "us" and int(w.get("spotlight") or 0) == 1
        }

    def claim_delivery_lock(
        self,
        user_id: int,
        batch_id: str,
        market: str,
        part_hash: str,
        stale_minutes: int = 10,
        now: datetime | None = None,
    ) -> bool:
        """Atomically claim send rights via PostgREST insert-ignore or conditional reclaim for failed/retry/stale."""
        ref_now = _utc_now(now)
        ts = _iso(ref_now)
        rows = self._request(
            "POST",
            "delivery_logs",
            query={"on_conflict": "user_id,batch_id,market,part_hash"},
            payload={
                "user_id": user_id,
                "batch_id": batch_id,
                "market": market,
                "part_hash": part_hash,
                "status": "sending",
                "code": "",
                "created_at": ts,
                "updated_at": ts,
            },
            prefer="resolution=ignore-duplicates,return=representation",
        )
        if len(rows) == 1:
            return True

        reclaim = self._request(
            "PATCH",
            "delivery_logs",
            query={
                "user_id": f"eq.{user_id}",
                "batch_id": f"eq.{batch_id}",
                "market": f"eq.{market}",
                "part_hash": f"eq.{part_hash}",
                "status": "in.(failed,retry)",
            },
            payload={"status": "sending", "code": "", "updated_at": ts},
            prefer="return=representation",
        )
        if len(reclaim) == 1:
            return True

        stale_cutoff = _iso(ref_now - timedelta(minutes=stale_minutes))
        stale_reclaim = self._request(
            "PATCH",
            "delivery_logs",
            query={
                "user_id": f"eq.{user_id}",
                "batch_id": f"eq.{batch_id}",
                "market": f"eq.{market}",
                "part_hash": f"eq.{part_hash}",
                "status": "eq.sending",
                "updated_at": f"lt.{stale_cutoff}",
            },
            payload={"status": "sending", "code": "", "updated_at": ts},
            prefer="return=representation",
        )
        return len(stale_reclaim) == 1

    def update_delivery_status(
        self,
        user_id: int,
        batch_id: str,
        market: str,
        part_hash: str,
        status: str,
        code: str = "",
        now: datetime | None = None,
    ) -> None:
        ts = _iso(_utc_now(now))
        self._request(
            "PATCH",
            "delivery_logs",
            query={
                "user_id": f"eq.{user_id}",
                "batch_id": f"eq.{batch_id}",
                "market": f"eq.{market}",
                "part_hash": f"eq.{part_hash}",
            },
            payload={"status": status, "code": code, "updated_at": ts},
            prefer="return=minimal",
        )

    def list_recent_deliveries(self, user_id: int | None = None, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        query: dict[str, str] = {
            "select": "user_id,batch_id,market,part_hash,status,code,updated_at",
            "order": "updated_at.desc,id.desc",
            "limit": str(lim),
        }
        if user_id is not None:
            query["user_id"] = f"eq.{user_id}"
        legacy = list(self._request("GET", "delivery_logs", query=query))
        newer = Journal(self).recent(user_id, lim)
        return sorted(legacy + newer, key=lambda row: row["updated_at"], reverse=True)[:lim]

    def has_delivery_since(
        self,
        user_id: int,
        market: str,
        since_iso: str,
        batch_like: str = "",
        batch_not_like: str = "",
    ) -> bool:
        """PostgREST counterpart of the SQLite helper (see above for semantics)."""
        query: dict[str, str] = {
            "select": "id",
            "user_id": f"eq.{user_id}",
            "market": f"eq.{market}",
            "created_at": f"gte.{since_iso}",
            "status": "in.(accepted,sending)",
            "limit": "1",
        }
        if batch_like:
            query["batch_id"] = f"like.{batch_like}"
        if batch_not_like:
            query["batch_id"] = f"not.like.{batch_not_like}"
        return bool(list(self._request("GET", "delivery_logs", query=query)))

    def record_heartbeat(
        self,
        runner_role: str,
        market: str,
        batch_id: str,
        status: str = "ok",
        now: datetime | None = None,
    ) -> None:
        ts = _iso(_utc_now(now))
        self._request(
            "POST",
            "heartbeats",
            query={"on_conflict": "runner_role,market"},
            payload={"runner_role": runner_role, "market": market, "batch_id": batch_id, "status": status, "updated_at": ts},
            prefer="resolution=merge-duplicates,return=minimal",
        )

    def get_heartbeat(self, runner_role: str, market: str) -> dict[str, Any] | None:
        rows = self._request(
            "GET",
            "heartbeats",
            query={"runner_role": f"eq.{runner_role}", "market": f"eq.{market}", "limit": "1"},
        )
        return rows[0] if rows else None

    def get_all_heartbeats(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "heartbeats", query={"order": "updated_at.desc"}))

    def list_redeem_codes(self, limit: int = 50, unused_only: bool = False) -> list[dict[str, Any]]:
        size = max(1, min(int(limit), 500))
        return self.admin_page("codes", "", "unused" if unused_only else "all", 1, size)["rows"]

    def list_users(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.admin_page("users", "", "all", 1, max(1, min(int(limit), 500)))["rows"]

    def admin_page(self, kind: str, search: str, state: str, page: int, page_size: int) -> dict[str, Any]:
        result = self._operator_rpc("autopush_page", {"p_kind": kind, "p_search": search, "p_state": state,
                                                     "p_page": page, "p_size": page_size})
        for row in result["rows"]:
            if kind == "users":
                row["dca_selected"] = resolve_dca_targets(row["dca_targets"], row["plan"], bool(row["us_dca_enabled"]))
        return result

    def admin_overview(self, limit_codes: int = 80, limit_users: int = 120, now: datetime | None = None) -> dict[str, Any]:
        with ThreadPoolExecutor(max_workers=3) as pool:
            stats = pool.submit(self.stats_summary, now)
            codes = pool.submit(self.admin_page, "codes", "", "all", 1, limit_codes)
            users = pool.submit(self.admin_page, "users", "", "all", 1, limit_users)
            return {"stats": stats.result(), "codes": codes.result()["rows"], "users": users.result()["rows"],
                    "note_schema_ready": True}

    def stats_summary(self, now: datetime | None = None) -> dict[str, Any]:
        return self._operator_rpc("autopush_stats", {"p_now": _iso(_utc_now(now))})


def load_local_env(root_dir: Path | None = None) -> None:
    """Populate missing os.environ entries from gitignored .env for local CLI/portal launches."""
    env_path = (root_dir or Path(__file__).resolve().parents[2]) / ".env"
    if not env_path.exists():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            k = key.strip()
            v = val.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except OSError:
        pass


def open_saas_store(
    db_path: str | Path | None = None,
    secret_key: str | None = None,
) -> SqliteSaasStore | SupabaseSaasStore:
    """An explicit local path takes precedence over cloud environment configuration."""
    if db_path is not None:
        return SqliteSaasStore(db_path, secret_key=secret_key)
    supa_url = os.getenv("SUPABASE_URL", "").strip()
    supa_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if supa_url and supa_key:
        return SupabaseSaasStore(supa_url, supa_key, secret_key=secret_key)
    default_path = Path(__file__).resolve().parents[2] / "state" / "saas_local.db"
    return SqliteSaasStore(default_path, secret_key=secret_key)
