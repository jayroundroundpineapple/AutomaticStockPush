"""Local projections of versioned facts. A historical view never reads later revisions."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from src.dca_monitor import evaluate_etf_dca, verified_price_series
from src.health import timestamp
from src.market_sessions import ZONES, latest_close_day
from src.read_models import document, manifest, receipt, version
from src.report_pipeline import _quiet_hours, is_cn_delisting_notice
from src.research import Journal, compare, positions, security
from src.watchlist_config import MARKETS, config_version, digest, fast_alert_enabled, memberships, normalize, routing_settings

CST = ZONES["CN"]


def safe_url(url):
    try:
        u = urlsplit(url)
        return url if u.scheme in ("http", "https") and u.hostname and not u.username and not u.password else ""
    except (TypeError, ValueError):
        return ""


@lru_cache(maxsize=4)
def ledger(path, signature, market):
    rows = []
    invalid = 0
    for key, history in document(path, {}).items():
        prior = None
        for i, rec in enumerate(history):
            s = rec["signal"]
            stamp = timestamp(rec.get("first_seen"))
            if not stamp:
                invalid += 1
                continue
            disclosed = timestamp(s.get("filing_at"))
            symbol = normalize(s.get("ticker") or "")
            known = max(stamp, disclosed or stamp)
            if prior:
                known = max(known, datetime.fromisoformat(prior["known"]))
            record = dict(id=f'{market}/{key}/{rec["revision"]}/{i}', key=market + ":" + symbol,
                          market=market, symbol=symbol, name=s.get("company") or symbol,
                          label=s.get("action_label") or s.get("source_label") or s["source"],
                          source=s["source"], sourceLabel=s.get("source_label") or s["source"],
                          url=safe_url(s.get("sec_url") or ""), summary=s.get("summary", ""),
                          actor=s.get("actor", ""), event=s.get("event_date"), filed=s.get("filing_at") or s.get("filing_date"),
                          first=stamp.isoformat(), known=known.isoformat(timespec="microseconds"),
                          day=known.astimezone(CST).date().isoformat(), score=int(s.get("score", 0)),
                          kind=s.get("signal_type", ""), risk=s.get("signal_type") == "RISK", revision=i + 1,
                          prior=prior and prior["id"], evidence=s.get("evidence", {}),
                          suppressed=is_cn_delisting_notice(s), threshold=70 if s.get("is_watchlist") else None,
                          fast=rec.get("fast"), daily=rec.get("daily"), group=market + "/" + key)
            rows.append(record)
            prior = record
    return rows, invalid


def delivery_view(state):
    result, errors = {}, []
    for market in ("us", "cn", "dca"):
        path = state / "outbox" / market
        for name, stamp in manifest(path):
            try:
                batch, parts = receipt(path / name, stamp)
                result[batch] = [{"channel": c, "status": s} for c, s in parts]
            except (OSError, ValueError, KeyError, TypeError):
                errors.append(name)
    return result, errors


def explain(item, cfg):
    settings = routing_settings(cfg)
    threshold = item["threshold"] or int(settings.get("min_score", 85))
    rule = f'分数 ≥ {threshold}，须有可核验原文；同组 {settings.get("group_minutes", 15)} 分钟内合并'
    if item["suppressed"]:
        status = "退市类公告按配置留档，不推送"
    elif not fast_alert_enabled(cfg, item["symbol"]):
        status = "该标的未开快讯"
    elif item["score"] < threshold or not item["url"]:
        status = "分数未达标或原文缺失"
    elif _quiet_hours(cfg):
        status = "当前静默，暂缓快讯"
    else:
        status = "满足基础条件，还需核对交易日、分组与历史投递"
    return status + "。" + rule


def dca_rows(root, now):
    config = document(root / "config/dca.json", {})
    prices = document(root / "state/dca_prices.json", {})
    sources = document(root / "state/dca_price_sources.json", {})
    state = document(root / "state/dca_state.json", {})
    for item in config.get("etfs", []):
        key = item["ticker"]
        raw = prices.get(key, [])
        prior = state.get(key, {})
        anchor = str(item.get("trigger_anchor") or "ath").lower()
        required = {"1y": 252, "3m": 63, "6m": 126, "1m": 21}.get(anchor, 2)
        series = verified_price_series(raw, sources.get(key, []))
        if len(series) < required:
            yield {"key": key, "name": item["name"], "valid": False, "anchor": anchor,
                   "day": raw[-1][0] if raw else "", "alerted": prior.get("alerted_level"),
                   "entered": prior.get("level_entered_on"), "sampleCount": len(series),
                   "required": required}
            continue
        m, _ = evaluate_etf_dca(item, series, prior, config["reset_drawdown_pct"])
        next_level = next((l for l in sorted(item["levels"], key=lambda l: l["level"])
                           if l["level"] > max(m.current_level, prior.get("alerted_level", 0))), {})
        yield {"key": key, "name": item["name"], "day": m.latest_date, "level": m.current_level,
               "dd": round(m.windows[m.trigger_anchor].drawdown_pct, 2), "anchor": m.trigger_anchor,
               "entered": prior.get("level_entered_on"), "alerted": prior.get("alerted_level"),
               "trend": m.ma200_cross, "next": next_level.get("drawdown_pct"),
               "reset": config["reset_drawdown_pct"],
               "valid": m.latest_date == latest_close_day(m.market, now)}


class Workbench:
    def __init__(self, root, directory):
        self.root = Path(root)
        self.state = self.root / "state"
        self.journal = Journal(directory)

    def handle(self, req, now=None):
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(CST).date()
        data = self.journal.read()
        action = req.get("action", "feed")
        historical = bool(req.get("asOf")) and action in ("feed", "detail")
        cutoff = min(now, datetime.combine(date.fromisoformat(req["asOf"]), time.max, CST)) if historical else now
        cutoff_string = cutoff.astimezone(timezone.utc).isoformat(timespec="microseconds")
        cfg, watch, scans, index, current, errors = {}, {}, {}, {}, {}, []
        routes = {}
        for market, filename in MARKETS.items():
            config = cfg[market] = dict(document(self.root / "config" / filename, {"watchlist": {"core_stocks": [], "core_tickers": []}}))
            if market == "us":
                config["market_radar"] = document(self.root / "config/market_radar.json", {})
            for row in memberships(config, market):
                if row["enabled"]:
                    watch[market + ":" + normalize(row["symbol"])] = row["name"]
            path = self.state / f"{market}_events.json"
            try:
                rows, invalid = ledger(path, version(path), market)
                if invalid or not path.exists():
                    errors.append(market.upper() + " 缺少账本或发现时间")
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                rows = []
                errors.append(market.upper() + " 账本无法核验")
            for r in rows:
                if r["known"] <= cutoff_string:
                    index[r["id"]] = r
                    current[r["group"]] = r
            if not historical:
                scan = document(self.state / f"watchlist-scan-{market}.json", {})
                matched = scan.get("version") == config_version(config)
                quotes = {normalize(k): v for k, v in scan.get("quotes", {}).items()} if matched else {}
                scanned = timestamp(scan.get("scanned_at"))
                local_day = now.astimezone(ZONES[market.upper()]).date()
                recent = bool(scanned and scanned <= now and scanned.astimezone(ZONES[market.upper()]).date() == local_day)
                symbols = {k.split(":")[1] for k in watch if k.startswith(market + ":")}
                for symbol in sorted(symbols):
                    q = quotes.get(symbol, {})
                    key = market + ":" + symbol
                    routes[key] = {"fast": fast_alert_enabled(config, symbol), "at": q.get("as_of"),
                                   "verified": recent and q.get("status") == "ok"}

                scans[market] = {"at": scan.get("scanned_at"), "matched": matched,
                                 "verified": sum(routes[market + ":" + symbol]["verified"] for symbol in symbols),
                                 "total": len(symbols), "mode": scan.get("mode"),
                                 "sources": scan.get("sources", {}), "notes": scan.get("notes", [])}
        catalog = set(watch) | {r["key"] for r in index.values()}
        if action not in ("feed", "compare", "detail"):
            return self.journal.change(req, data, now, index, catalog)
        if action == "detail":
            item = index[req["id"]]
            previous = index.get(item["prior"])
            fields = ("label", "summary", "event", "filed", "evidence")
            history = sorted((r for r in index.values() if r["key"] == item["key"]),
                             key=lambda r: (str(timestamp(r["filed"]) or r["filed"] or r["known"]), r["known"]), reverse=True)
            if historical:
                item = {**item, "fast": None, "daily": None}
                if previous:
                    previous = {**previous, "fast": None, "daily": None}
                batches = {}
            else:
                batches, _ = delivery_view(self.state)
            return {"item": item, "read": item["id"] in data["read"], "previous": previous, "changed": [k for k in fields if previous and item[k] != previous[k]],
                    "route": "" if historical else explain(item, cfg[item["market"]]),
                    "receipts": {k: batches.get(item[k], []) for k in ("fast", "daily")},
                    "timeline": [{k: r[k] for k in ("id", "filed", "day", "label", "revision")} for r in history]}
        if action == "compare":
            bm = security(req["exchange"], req["benchmark"])
            rows = [r for r in index.values() if r["revision"] == 1
                    and (not req.get("kind") or r["kind"] == req["kind"])
                    and (not req.get("source") or r["source"] == req["source"])
                    and (not req.get("symbol") or r["symbol"] == normalize(req["symbol"]))]
            return compare(rows, data["prices"], bm, now)
        read = set(data["read"])
        def rank(r):
            return (r["key"] in data["positions"], r["key"] in watch, r["risk"], r["score"], r["known"])
        events = sorted(current.values(), key=rank, reverse=True)
        fields = ("id", "key", "market", "symbol", "name", "label", "actor", "source", "sourceLabel", "day",
                  "known", "kind", "event", "score", "risk", "revision", "url")
        items = [{**{k: r[k] for k in fields}, "read": r["id"] in read,
                  "held": r["key"] in data["positions"], "watch": r["key"] in watch,
                  "excerpt": (r.get("summary") or "").replace("**","").replace("`","").strip()[:90]} for r in events]
        if historical:
            return {"items": items, "errors": errors, "asOf": cutoff.isoformat()}
        batches, broken = delivery_view(self.state)
        if broken:
            errors.append(f"{len(broken)} 个投递文件无法核对")
        by_source = defaultdict(Counter)
        for value in data["ratings"].values():
            by_source[value["source"]][value["rating"]] += 1
        return {"items": items, "version": digest(data), "scans": scans, "today": today.isoformat(),
                "errors": errors, "receipts": Counter(p["status"] for parts in batches.values() for p in parts),
                "portfolio": positions(data, now), "undo": bool(data["undo"]), "prices": len(data["prices"]),
                "notes": data["notes"], "feedback": by_source, "ratings": data["ratings"], "watch": watch,
                "routes": routes, "reasons": data.get("reasons", {}),
                "dca": list(dca_rows(self.root, now))}
