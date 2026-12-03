"""Dual-backend SaaS subscription store: local SQLite + cloud Supabase PostgREST (pure stdlib)."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from src.http_utils import get_ssl_context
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


class SqliteSaasStore:
    """SQLite-backed SaaS store with WAL mode, strict quotas, encrypted credentials, and atomic delivery locks."""

    def __init__(self, db_path: str | Path, secret_key: str | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.secret_key = resolve_secret_key(secret_key)
        self._init_schema()

    @contextmanager
    def _session(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 15000;")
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
            conn.close()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(_SQLITE_DDL)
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

    def _hydrate_user(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Subscriber:
        wrows = conn.execute(
            "SELECT market, symbol, name, urgent, spotlight FROM user_watchlists WHERE user_id = ? ORDER BY market, symbol",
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
            watchlists=[dict(w) for w in wrows],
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

    def set_us_dca_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        ts = _iso(_utc_now(now))
        flag = 1 if enabled else 0
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            if flag and str(row["plan"]) != "pro_19_9":
                raise ValueError("美股指数回撤加仓提醒仅限 19.9 元专业版开启")
            conn.execute("UPDATE users SET us_dca_enabled = ?, updated_at = ? WHERE id = ?", (flag, ts, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def set_dca_targets(self, sub_code: str, targets: list[str], now: datetime | None = None) -> Subscriber:
        """按指数勾选「回撤加仓提醒」；US 标的仅 19.9 可选，同时同步老的 us_dca_enabled 开关。"""
        raw = serialize_dca_targets(targets)
        ts = _iso(_utc_now(now))
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            plan = str(row["plan"])
            chosen = resolve_dca_targets(raw, plan, bool(int(row["us_dca_enabled"] or 0)))
            if plan != "pro_19_9" and any(DCA_TARGET_KEYS[k]["market"] == "US" for k in chosen):
                raise ValueError("QQQ / VOO 指数回撤提醒仅限 19.9 元专业版勾选")
            has_us = any(DCA_TARGET_KEYS[k]["market"] == "US" for k in chosen)
            conn.execute(
                "UPDATE users SET dca_targets = ?, us_dca_enabled = ?, updated_at = ? WHERE id = ?",
                (raw, 1 if has_us else 0, ts, row["id"]),
            )
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def set_vol_monitor_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        ts = _iso(_utc_now(now))
        flag = 1 if enabled else 0
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            if flag and str(row["plan"]) != "pro_19_9":
                raise ValueError("VIX & VXN 波动率监测提醒仅限 19.9 元专业版开启")
            conn.execute("UPDATE users SET vol_monitor_enabled = ?, updated_at = ? WHERE id = ?", (flag, ts, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def set_policy_alert_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        ts = _iso(_utc_now(now))
        flag = 1 if enabled else 0
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            conn.execute("UPDATE users SET policy_alert_enabled = ?, updated_at = ? WHERE id = ?", (flag, ts, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def set_ai_analysis_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        """AI 深度解读是付费加购项，与档位解耦：9.9 也可单独开通。"""
        ts = _iso(_utc_now(now))
        flag = 1 if enabled else 0
        with self._session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
            if not row:
                raise ValueError("订阅码不存在")
            conn.execute("UPDATE users SET ai_analysis_enabled = ?, updated_at = ? WHERE id = ?", (flag, ts, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._hydrate_user(conn, updated)

    def redeem_code(
        self,
        code: str,
        sub_code: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> Subscriber:
        clean_code = str(code or "").strip().upper()
        if not clean_code:
            raise ValueError("卡密不能为空")
        cur_dt = _utc_now(now)
        ts = _iso(cur_dt)

        with self._session(immediate=True) as conn:
            crow = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (clean_code,)).fetchone()
            if not crow:
                raise ValueError("卡密不存在")
            if crow["used_by"] is not None:
                raise ValueError("该卡密已被兑换使用")

            plan = str(crow["plan"])
            days = int(crow["days"])
            code_note = str(crow["note"] or "") if "note" in crow.keys() else ""
            final_note = str(note).strip()[:80] if (note is not None and str(note).strip()) else code_note

            if sub_code and sub_code.strip():
                urow = conn.execute("SELECT * FROM users WHERE sub_code = ?", (sub_code.strip().upper(),)).fetchone()
                if not urow:
                    raise ValueError("指定的订阅码不存在")
                new_exp = _extend_expiry(str(urow["expires_at"]), days, cur_dt)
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
            return self._hydrate_user(conn, urow)

    def get_user_by_sub_code(self, sub_code: str) -> Subscriber | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM users WHERE sub_code = ?", (str(sub_code or "").strip().upper(),)).fetchone()
            return self._hydrate_user(conn, row) if row else None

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
                    "INSERT INTO user_watchlists (user_id, market, symbol, name, urgent, spotlight, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (row["id"], it["market"], it["symbol"], it["name"], it["urgent"], it["spotlight"], ts),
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
            return [self._hydrate_user(conn, r) for r in rows]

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
            return [dict(r) for r in rows]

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
        where = "WHERE rc.used_by IS NULL" if unused_only else ""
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
                       u.status, u.note, u.us_dca_enabled, u.vol_monitor_enabled, u.policy_alert_enabled, u.dca_targets, u.created_at, u.updated_at,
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
            unused_codes = conn.execute("SELECT COUNT(*) FROM redeem_codes WHERE used_by IS NULL").fetchone()[0]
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
                "active_basic_9_9": int(active_basic),
                "active_pro_19_9": int(active_pro),
                "est_mrr_cny": round(int(active_basic) * 9.9 + int(active_pro) * 19.9, 2),
                "unused_redeem_codes": int(unused_codes),
                "top_watched": [dict(r) for r in top_syms],
                "heartbeats": [dict(r) for r in hbs],
            }


class SupabaseSaasStore:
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
                    }
            except (OSError, ValueError):
                pass
            return {"codes": {}, "users": {}, "us_dca": {}, "vol_monitor": {}, "policy_alert": {}, "dca_targets": {}}

    def _save_fallback_note(self, kind: str, key: str, note: str) -> None:
        with self._note_lock:
            try:
                data = json.loads(self._notes_fallback_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                data = {}
            bucket = dict(data.get(kind) or {})
            if note:
                bucket[key] = note
            else:
                bucket.pop(key, None)
            data[kind] = bucket
            self._notes_fallback_path.parent.mkdir(parents=True, exist_ok=True)
            self._notes_fallback_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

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
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=get_ssl_context()) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else []
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Supabase {method} {table} failed ({exc.code}): {detail}") from exc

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
            watchlists=watchlists,
            note=note,
            us_dca_enabled=us_dca,
            vol_monitor_enabled=vol_mon,
            policy_alert_enabled=pol_alert,
            ai_analysis_enabled=ai_analysis,
            dca_targets=dca_targets,
        )

    def _hydrate(self, row: dict[str, Any]) -> Subscriber:
        wrows = self._request(
            "GET",
            "user_watchlists",
            query={"user_id": f"eq.{row['id']}", "select": "market,symbol,name,urgent,spotlight", "order": "market.asc,symbol.asc"},
        )
        return self._build_subscriber(row, list(wrows))

    def _hydrate_many(self, rows: list[dict[str, Any]]) -> list[Subscriber]:
        if not rows:
            return []
        ids = ",".join(str(int(r["id"])) for r in rows)
        wrows = self._request(
            "GET",
            "user_watchlists",
            query={"user_id": f"in.({ids})", "select": "user_id,market,symbol,name,urgent,spotlight", "order": "market.asc,symbol.asc"},
        )
        by_uid: dict[int, list[dict[str, Any]]] = {}
        for w in wrows:
            uid = int(w["user_id"])
            by_uid.setdefault(uid, []).append(
                {
                    "market": w["market"],
                    "symbol": w["symbol"],
                    "name": w.get("name", ""),
                    "urgent": int(w.get("urgent") or 0),
                    "spotlight": int(w.get("spotlight") or 0),
                }
            )
        return [self._build_subscriber(r, by_uid.get(int(r["id"]), [])) for r in rows]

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

    def set_us_dca_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        clean_sub = str(sub_code or "").strip().upper()
        flag = 1 if enabled else 0
        user = self.get_user_by_sub_code(clean_sub)
        if not user:
            raise ValueError("订阅码不存在")
        if flag and user.plan != "pro_19_9":
            raise ValueError("美股指数回撤加仓提醒仅限 19.9 元专业版开启")
        ts = _iso(_utc_now(now))
        try:
            rows = self._request(
                "PATCH",
                "users",
                query={"sub_code": f"eq.{clean_sub}"},
                payload={"us_dca_enabled": flag, "updated_at": ts},
            )
            if not rows:
                raise ValueError("订阅码不存在")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            self._save_fallback_note("us_dca", clean_sub, "1" if flag else "")
            user.us_dca_enabled = bool(flag)
            return user

    def set_vol_monitor_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        clean_sub = str(sub_code or "").strip().upper()
        flag = 1 if enabled else 0
        user = self.get_user_by_sub_code(clean_sub)
        if not user:
            raise ValueError("订阅码不存在")
        if flag and user.plan != "pro_19_9":
            raise ValueError("VIX & VXN 波动率监测提醒仅限 19.9 元专业版开启")
        ts = _iso(_utc_now(now))
        try:
            rows = self._request(
                "PATCH",
                "users",
                query={"sub_code": f"eq.{clean_sub}"},
                payload={"vol_monitor_enabled": flag, "updated_at": ts},
            )
            if not rows:
                raise ValueError("订阅码不存在")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            self._save_fallback_note("vol_monitor", clean_sub, "1" if flag else "")
            user.vol_monitor_enabled = bool(flag)
            return user

    def set_dca_targets(self, sub_code: str, targets: list[str], now: datetime | None = None) -> Subscriber:
        """按指数勾选「回撤加仓提醒」；US 标的仅 19.9 可选，同时同步老的 us_dca_enabled 开关。"""
        clean_sub = str(sub_code or "").strip().upper()
        raw = serialize_dca_targets(targets)
        user = self.get_user_by_sub_code(clean_sub)
        if not user:
            raise ValueError("订阅码不存在")
        chosen = resolve_dca_targets(raw, user.plan, user.us_dca_enabled)
        if user.plan != "pro_19_9" and any(DCA_TARGET_KEYS[k]["market"] == "US" for k in chosen):
            raise ValueError("QQQ / VOO 指数回撤提醒仅限 19.9 元专业版勾选")
        has_us = any(DCA_TARGET_KEYS[k]["market"] == "US" for k in chosen)
        ts = _iso(_utc_now(now))
        try:
            rows = self._request(
                "PATCH",
                "users",
                query={"sub_code": f"eq.{clean_sub}"},
                payload={"dca_targets": raw, "us_dca_enabled": 1 if has_us else 0, "updated_at": ts},
            )
            if not rows:
                raise ValueError("订阅码不存在")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            self._save_fallback_note("dca_targets", clean_sub, "" if raw == "" else raw)
            user.dca_targets = raw
            user.us_dca_enabled = has_us
            return user

    def set_ai_analysis_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        """AI 深度解读是付费加购项，与档位解耦：9.9 也可单独开通。"""
        clean_sub = str(sub_code or "").strip().upper()
        flag = 1 if enabled else 0
        user = self.get_user_by_sub_code(clean_sub)
        if not user:
            raise ValueError("订阅码不存在")
        ts = _iso(_utc_now(now))
        try:
            rows = self._request(
                "PATCH",
                "users",
                query={"sub_code": f"eq.{clean_sub}"},
                payload={"ai_analysis_enabled": flag, "updated_at": ts},
            )
            if not rows:
                raise ValueError("订阅码不存在")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            self._save_fallback_note("ai_analysis", clean_sub, "1" if flag else "")
            user.ai_analysis_enabled = bool(flag)
            return user

    def set_policy_alert_enabled(self, sub_code: str, enabled: bool, now: datetime | None = None) -> Subscriber:
        clean_sub = str(sub_code or "").strip().upper()
        flag = 1 if enabled else 0
        user = self.get_user_by_sub_code(clean_sub)
        if not user:
            raise ValueError("订阅码不存在")
        ts = _iso(_utc_now(now))
        try:
            rows = self._request(
                "PATCH",
                "users",
                query={"sub_code": f"eq.{clean_sub}"},
                payload={"policy_alert_enabled": flag, "updated_at": ts},
            )
            if not rows:
                raise ValueError("订阅码不存在")
            return self._hydrate(rows[0])
        except RuntimeError as exc:
            if not self._is_missing_note_col(exc):
                raise
            self._note_schema_ready = False
            self._save_fallback_note("policy_alert", clean_sub, "1" if flag else "")
            user.policy_alert_enabled = bool(flag)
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
        clean_code = str(code or "").strip().upper()
        if not clean_code:
            raise ValueError("卡密不能为空")
        cur_dt = _utc_now(now)
        ts = _iso(cur_dt)
        crows = self._request("GET", "redeem_codes", query={"code": f"eq.{clean_code}", "limit": "1"})
        if not crows:
            raise ValueError("卡密不存在")
        crow = crows[0]
        if crow.get("used_by") is not None or str(crow.get("used_at") or "").startswith("CLAIM:"):
            raise ValueError("该卡密已被兑换使用")

        plan, days = str(crow["plan"]), int(crow["days"])
        code_note = str(crow.get("note") or "")
        if not code_note and "note" not in crow:
            code_note = self._load_fallback_notes()["codes"].get(clean_code, "")
        final_note = str(note).strip()[:80] if (note is not None and str(note).strip()) else code_note

        existing: Subscriber | None = None
        if sub_code and sub_code.strip():
            existing = self.get_user_by_sub_code(sub_code)
            if not existing:
                raise ValueError("指定的订阅码不存在")

        claim_tok = f"CLAIM:{secrets.token_hex(8)}"
        claimed = self._request(
            "PATCH",
            "redeem_codes",
            query={"code": f"eq.{clean_code}", "used_by": "is.null", "used_at": "is.null"},
            payload={"used_at": claim_tok},
        )
        if not claimed:
            raise ValueError("该卡密已被兑换使用")

        try:
            if existing is not None:
                new_exp = _extend_expiry(existing.expires_at, days, cur_dt)
                final_plan = "pro_19_9" if (plan == "pro_19_9" or existing.plan == "pro_19_9") else plan
                merged_note = existing.note or final_note
                patch_payload: dict[str, Any] = {"plan": final_plan, "expires_at": new_exp, "status": "active", "updated_at": ts}
                if merged_note:
                    patch_payload["note"] = merged_note
                try:
                    updated = self._request("PATCH", "users", query={"id": f"eq.{existing.id}"}, payload=patch_payload)
                except RuntimeError as exc:
                    if not self._is_missing_note_col(exc):
                        raise
                    self._note_schema_ready = False
                    patch_payload.pop("note", None)
                    updated = self._request("PATCH", "users", query={"id": f"eq.{existing.id}"}, payload=patch_payload)
                    if merged_note:
                        self._save_fallback_note("users", existing.sub_code, merged_note)
                user_row = updated[0]
            else:
                new_exp = _extend_expiry(None, days, cur_dt)
                new_sub = _make_token("AP", 2)
                create_payload: dict[str, Any] = {
                    "sub_code": new_sub,
                    "plan": plan,
                    "expires_at": new_exp,
                    "status": "active",
                    "note": final_note,
                    "created_at": ts,
                    "updated_at": ts,
                }
                try:
                    created = self._request("POST", "users", payload=create_payload)
                except RuntimeError as exc:
                    if not self._is_missing_note_col(exc):
                        raise
                    self._note_schema_ready = False
                    create_payload.pop("note", None)
                    created = self._request("POST", "users", payload=create_payload)
                    if final_note:
                        self._save_fallback_note("users", new_sub, final_note)
                user_row = created[0]

            self._request(
                "PATCH",
                "redeem_codes",
                query={"code": f"eq.{clean_code}", "used_at": f"eq.{claim_tok}"},
                payload={"used_by": user_row["id"], "used_at": ts},
                prefer="return=minimal",
            )
            return self._hydrate(user_row)
        except Exception:
            try:
                self._request(
                    "PATCH",
                    "redeem_codes",
                    query={"code": f"eq.{clean_code}", "used_at": f"eq.{claim_tok}"},
                    payload={"used_at": None},
                    prefer="return=minimal",
                )
            except Exception:  # noqa: BLE001
                pass
            raise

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

    def set_watchlist(self, sub_code: str, items: list[dict[str, Any]], now: datetime | None = None) -> Subscriber:
        user = self.get_user_by_sub_code(sub_code)
        if not user:
            raise ValueError("订阅码不存在")
        cleaned = _validate_watchlist_quota(user.plan, items)
        ts = _iso(_utc_now(now))
        prev_payload = [
            {
                "user_id": user.id,
                "market": str(w["market"]),
                "symbol": str(w["symbol"]),
                "name": str(w.get("name") or w["symbol"]),
                "urgent": int(w.get("urgent") or 0),
                "spotlight": int(w.get("spotlight") or 0),
                "created_at": ts,
            }
            for w in user.watchlists
        ]
        self._request("DELETE", "user_watchlists", query={"user_id": f"eq.{user.id}"}, prefer="return=minimal")
        try:
            if cleaned:
                payload = [{"user_id": user.id, **it, "created_at": ts} for it in cleaned]
                self._request("POST", "user_watchlists", payload=payload, prefer="return=minimal")
        except Exception:
            if prev_payload:
                try:
                    self._request("POST", "user_watchlists", payload=prev_payload, prefer="return=minimal")
                except Exception:  # noqa: BLE001
                    pass
            raise
        rows = self._request("PATCH", "users", query={"id": f"eq.{user.id}"}, payload={"updated_at": ts})
        return self._hydrate(rows[0])

    def list_active_users(self, now: datetime | None = None) -> list[Subscriber]:
        now_iso = _iso(_utc_now(now))
        rows = self._request("GET", "users", query={"status": "eq.active", "expires_at": f"gt.{now_iso}", "order": "id.asc"})
        return self._hydrate_many(rows)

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
        return list(self._request("GET", "delivery_logs", query=query))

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
        lim = max(1, min(int(limit), 500))
        query: dict[str, str] = {
            "select": "*",
            "order": "created_at.desc,code.desc",
            "limit": str(lim),
        }
        if unused_only:
            query["used_by"] = "is.null"
        rows = list(self._request("GET", "redeem_codes", query=query))
        used_ids = sorted({int(r["used_by"]) for r in rows if r.get("used_by") is not None})
        sub_map: dict[int, str] = {}
        if used_ids:
            urows = self._request(
                "GET",
                "users",
                query={"id": f"in.({','.join(str(i) for i in used_ids)})", "select": "id,sub_code"},
            )
            sub_map = {int(u["id"]): str(u["sub_code"]) for u in urows}
        fb_codes = self._load_fallback_notes()["codes"]
        for r in rows:
            uid = r.get("used_by")
            r["used_by_sub_code"] = sub_map.get(int(uid)) if uid is not None else None
            if "note" in r:
                r["note"] = str(r.get("note") or "")
            else:
                r["note"] = fb_codes.get(str(r["code"]), "")
        return rows

    def list_users(self, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        urows = list(
            self._request(
                "GET",
                "users",
                query={"select": "*", "order": "id.desc", "limit": str(lim)},
            )
        )
        counts: dict[int, tuple[int, int]] = {}
        if urows:
            ids = ",".join(str(int(u["id"])) for u in urows)
            wrows = self._request(
                "GET",
                "user_watchlists",
                query={"user_id": f"in.({ids})", "select": "user_id,urgent"},
            )
            for w in wrows:
                uid = int(w["user_id"])
                total, urg = counts.get(uid, (0, 0))
                counts[uid] = (total + 1, urg + (1 if int(w.get("urgent") or 0) == 1 else 0))
        fb_users = self._load_fallback_notes()["users"]
        return [
            {
                "id": int(u["id"]),
                "sub_code": str(u["sub_code"]),
                "plan": str(u["plan"]),
                "expires_at": str(u["expires_at"]),
                "channel_type": str(u.get("channel_type") or ""),
                "channel_configured": bool(u.get("channel_target_enc")),
                "status": str(u["status"]),
                "note": str(u.get("note") or "") if "note" in u else fb_users.get(str(u["sub_code"]), ""),
                "watchlist_count": counts.get(int(u["id"]), (0, 0))[0],
                "urgent_count": counts.get(int(u["id"]), (0, 0))[1],
                "created_at": str(u["created_at"]),
                "updated_at": str(u["updated_at"]),
            }
            for u in urows
        ]

    def admin_overview(self, limit_codes: int = 80, limit_users: int = 120, now: datetime | None = None) -> dict[str, Any]:
        """Fetch users, codes, watchlists, and heartbeats in 1 parallel round-trip instead of 8 serial calls."""
        ref_now = _utc_now(now)
        with ThreadPoolExecutor(max_workers=4) as pool:
            fut_users = pool.submit(
                self._request,
                "GET",
                "users",
                {"select": "*", "order": "id.desc", "limit": str(max(limit_users, 200))},
            )
            fut_codes = pool.submit(
                self._request,
                "GET",
                "redeem_codes",
                {"select": "*", "order": "created_at.desc,code.desc", "limit": str(max(limit_codes, 200))},
            )
            fut_watch = pool.submit(
                self._request,
                "GET",
                "user_watchlists",
                {"select": "user_id,market,symbol,urgent"},
            )
            fut_hbs = pool.submit(self.get_all_heartbeats)
            urows = list(fut_users.result())
            crows = list(fut_codes.result())
            wrows = list(fut_watch.result())
            hbs = list(fut_hbs.result())

        fb = self._load_fallback_notes()
        schema_ready = True
        if (urows and ("note" not in urows[0] or "us_dca_enabled" not in urows[0] or "vol_monitor_enabled" not in urows[0] or "policy_alert_enabled" not in urows[0] or "dca_targets" not in urows[0])) or (crows and "note" not in crows[0]):
            schema_ready = False
        elif self._note_schema_ready is False:
            schema_ready = False

        sub_by_id = {int(u["id"]): str(u.get("sub_code") or "") for u in urows}
        active_ids: set[int] = set()
        active_basic = 0
        active_pro = 0
        for u in urows:
            if u.get("status") == "active" and _parse_iso(str(u["expires_at"])) > ref_now:
                active_ids.add(int(u["id"]))
                if u.get("plan") == "basic_9_9":
                    active_basic += 1
                elif u.get("plan") == "pro_19_9":
                    active_pro += 1

        counts: dict[int, tuple[int, int]] = {}
        freq: dict[tuple[str, str], int] = {}
        for w in wrows:
            uid = int(w.get("user_id") or 0)
            total, urg = counts.get(uid, (0, 0))
            counts[uid] = (total + 1, urg + (1 if int(w.get("urgent") or 0) == 1 else 0))
            if uid in active_ids or (uid == 0 and active_ids):
                key = (str(w["market"]), str(w["symbol"]))
                freq[key] = freq.get(key, 0) + 1

        top_watched = [
            {"market": m, "symbol": sym, "cnt": cnt}
            for (m, sym), cnt in sorted(freq.items(), key=lambda kv: (-kv[1], kv[0][1]))[:10]
        ]
        unused_codes = sum(1 for r in crows if r.get("used_by") is None)
        codes_out = []
        for r in crows[:limit_codes]:
            uid = r.get("used_by")
            item = dict(r)
            item["used_by_sub_code"] = sub_by_id.get(int(uid)) if uid is not None else None
            item["note"] = str(r.get("note") or "") if "note" in r else fb["codes"].get(str(r.get("code") or ""), "")
            codes_out.append(item)

        users_out = [
            {
                "id": int(u["id"]),
                "sub_code": str(u.get("sub_code") or ""),
                "plan": str(u.get("plan") or ""),
                "expires_at": str(u.get("expires_at") or ""),
                "channel_type": str(u.get("channel_type") or ""),
                "channel_configured": bool(u.get("channel_target_enc")),
                "status": str(u.get("status") or ""),
                "note": str(u.get("note") or "") if "note" in u else fb["users"].get(str(u.get("sub_code") or ""), ""),
                "us_dca_enabled": (
                    bool(int(u.get("us_dca_enabled") or 0))
                    if "us_dca_enabled" in u
                    else bool(fb["us_dca"].get(str(u.get("sub_code") or ""), False))
                ),
                "vol_monitor_enabled": (
                    bool(int(u.get("vol_monitor_enabled") or 0))
                    if "vol_monitor_enabled" in u
                    else bool(fb["vol_monitor"].get(str(u.get("sub_code") or ""), False))
                ),
                "policy_alert_enabled": (
                    bool(int(u.get("policy_alert_enabled") or 0))
                    if "policy_alert_enabled" in u
                    else bool(fb["policy_alert"].get(str(u.get("sub_code") or ""), False))
                ),
                "dca_targets": (
                    str(u.get("dca_targets") or "")
                    if "dca_targets" in u
                    else str(fb["dca_targets"].get(str(u.get("sub_code") or ""), ""))
                ),
                "dca_selected": resolve_dca_targets(
                    str(u.get("dca_targets") or "")
                    if "dca_targets" in u
                    else str(fb["dca_targets"].get(str(u.get("sub_code") or ""), "")),
                    str(u.get("plan") or ""),
                    bool(int(u.get("us_dca_enabled") or 0)) if "us_dca_enabled" in u else False,
                ),
                "watchlist_count": counts.get(int(u["id"]), (0, 0))[0],
                "urgent_count": counts.get(int(u["id"]), (0, 0))[1],
                "created_at": str(u.get("created_at") or ""),
                "updated_at": str(u.get("updated_at") or ""),
            }
            for u in urows[:limit_users]
        ]
        return {
            "stats": {
                "total_users": len(urows),
                "active_basic_9_9": active_basic,
                "active_pro_19_9": active_pro,
                "est_mrr_cny": round(active_basic * 9.9 + active_pro * 19.9, 2),
                "unused_redeem_codes": unused_codes,
                "top_watched": top_watched,
                "heartbeats": hbs,
            },
            "codes": codes_out,
            "users": users_out,
            "note_schema_ready": schema_ready,
        }

    def stats_summary(self, now: datetime | None = None) -> dict[str, Any]:
        return self.admin_overview(limit_codes=1, limit_users=1, now=now)["stats"]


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
    """Auto-select Supabase when SUPABASE_URL + SUPABASE_SERVICE_KEY are set; otherwise local SQLite."""
    supa_url = os.getenv("SUPABASE_URL", "").strip()
    supa_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if supa_url and supa_key:
        return SupabaseSaasStore(supa_url, supa_key, secret_key=secret_key)
    default_path = Path(__file__).resolve().parents[2] / "state" / "saas_local.db"
    return SqliteSaasStore(db_path or default_path, secret_key=secret_key)
