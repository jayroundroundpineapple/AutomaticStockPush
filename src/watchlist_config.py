"""Watchlist metadata shared by the scanner and the local editor."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

MARKETS = {"cn": "cn_watchlist.json", "us": "watchlist.json"}


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as out:
        name = out.name
        try:
            json.dump(payload, out, indent=2, ensure_ascii=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            os.unlink(name)
            raise
    os.replace(name, path)


def digest(obj):
    body = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def config_version(cfg):
    return digest(cfg["watchlist"])


def normalize(symbol):
    return str(symbol).strip().upper().replace(".", "-")


def fast_alert_enabled(cfg, ticker):
    """Unmanaged market alerts and historical core holdings keep their previous routing."""
    watch = cfg.get("watchlist", {})
    entries = watch.get("admin_entries", [])
    symbol = normalize(ticker)
    # Threshold radar symbols (NVDA / tech / QQQ / VOO / SMH) and ANT always route to fast alerts.
    radar = cfg.get("market_radar") or {}
    if radar.get("enabled", True):
        universe = {normalize(k) for k in (radar.get("universe") or {})}
        ant = radar.get("ant") or {}
        if symbol in universe or (ant.get("enabled", True) and symbol == normalize(ant.get("ticker") or "ANT")):
            return True
    for row in entries:
        if normalize(row["symbol"]) == symbol:
            if "core_tickers" in watch:
                enabled = symbol in watch["core_tickers"]
            elif "core_stocks" in watch:
                enabled = any(str(r["code"]) == symbol for r in watch["core_stocks"])
            else:
                enabled = row["enabled"]
            return bool(enabled and row["urgent"])
    return True


def routing_settings(cfg):
    return {**cfg.get("fast_channel", {}), **cfg.get("watchlist", {}).get("alert_preferences", {})}


def record_scan(root, market, cfg, *, mode="", quotes=None, sources=None, notes=None):
    if market not in MARKETS:
        raise ValueError("未知市场")
    path = Path(root) / "state" / f"watchlist-scan-{market}.json"
    marker = {"version": config_version(cfg), "scanned_at": now_utc()}
    if mode:
        marker.update(mode=mode, quotes=quotes or {}, sources=sources or {}, notes=notes or [])
    write_json(path, marker)


def memberships(cfg, market):
    watch = cfg["watchlist"]
    if market == "cn":
        current = {e["code"]: dict(symbol=e["code"], name=e["name"], sector=e.get("sector", ""))
                   for e in watch["core_stocks"]}
    else:
        current = {s: dict(symbol=s) for s in watch["core_tickers"]}
    saved = {e["symbol"]: dict(e) for e in watch.get("admin_entries", [])}
    rows = []
    # Direct edits to the existing production JSON remain authoritative.
    for symbol, detail in current.items():
        row = {"name":symbol, "exchange":"", "urgent":True, **saved.pop(symbol, {}), **detail}
        row.update(enabled=True, spotlight=symbol in watch.get("spotlight_tickers", []))
        rows.append(row)
    rows.extend(e for e in saved.values() if not e["enabled"])
    return rows


def apply_memberships(cfg, market, entries):
    """Overlay managed fields only; keep thresholds, sector groups and independent aliases."""
    watch = dict(cfg["watchlist"])
    if len({(e["exchange"], e["symbol"]) for e in entries}) != len(entries):
        raise ValueError("草稿含重复记录")
    if len({e["symbol"] for e in entries}) != len(entries):
        raise ValueError("当前采集器无法区分同一市场的同代码证券")
    watch["admin_entries"] = sorted(entries, key=lambda e: e["symbol"])
    active = [e for e in watch["admin_entries"] if e["enabled"]]
    if market == "cn":
        watch["core_stocks"] = [
            {"code": e["symbol"], "name": e["name"], "sector": e.get("sector", "")} for e in active
        ]
    else:
        watch["core_tickers"] = [e["symbol"] for e in active]
        watch["spotlight_tickers"] = [e["symbol"] for e in active if e["spotlight"]]
    return {**cfg, "watchlist": watch}
