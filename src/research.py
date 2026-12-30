"""Private, local-only portfolio, journal and point-in-time comparisons. Never a sender."""
from __future__ import annotations

from collections import defaultdict
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import Path
import re
from statistics import median

from src.market_sessions import ZONES, calendar_known, latest_close_day, session_intervals
from src.watchlist_config import digest, normalize, now_utc, write_json

CURRENCY = {"cn": "CNY", "us": "USD"}
RATINGS = ("有用", "重复", "错警", "漏警")
HORIZONS = (1, 5, 20)
COLUMNS = {"positions": ("market", "symbol", "quantity", "cost", "currency", "group"),
           "prices": ("market", "symbol", "date", "close", "currency", "basis")}


def security(market, symbol):
    market, symbol = market.strip().lower(), normalize(symbol)
    pattern = {"cn": r"[0-9]{6}", "us": r"[A-Z][A-Z0-9-]{0,14}"}.get(market)
    if not pattern or not re.fullmatch(pattern, symbol):
        raise ValueError("市场用 cn / us，A 股请输入六位代码，美股请输入证券代码")
    return f"{market}:{symbol}"


def amount(value, allow_zero=False):
    try:
        number = Decimal(str(value))
        if number.is_finite() and 0 <= number <= 10**12 and (allow_zero or number) and -8 <= number.as_tuple().exponent <= 12:
            return format(number, "f")
    except (InvalidOperation, OverflowError):
        pass
    raise ValueError("数量和价格须为有效正数，成本可为零，最多 8 位小数")


def parse_csv(text, kind, now):
    if kind not in COLUMNS or not isinstance(text, str):
        raise ValueError("请选择持仓或收盘价 CSV")
    rows = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    expected = COLUMNS[kind]
    if not rows.fieldnames or sorted(rows.fieldnames) != sorted(expected):
        raise ValueError("请使用表头 " + ",".join(expected))
    result = {}
    for line, row in enumerate(rows, 2):
        try:
            if None in row or None in row.values() or line > 20001:
                raise ValueError("列数错误或超过两万行")
            key = security(row["market"], row["symbol"])
            market, symbol = key.split(":")
            currency = row["currency"].strip().upper()
            if currency != CURRENCY[market]:
                raise ValueError("A 股使用 CNY，美股使用 USD；禁止跨币种合计")
            if kind == "positions":
                group = row["group"].strip() or "未分组"
                if len(group) > 40 or group.startswith(("=", "+", "-", "@")) or not group.isprintable():
                    raise ValueError("分组名称无效")
                value = dict(quantity=amount(row["quantity"]), cost=amount(row["cost"], True), group=group)
            else:
                day = date.fromisoformat(row["date"].strip())
                spans = session_intervals(market, day)
                if not spans or spans[-1][1] > now:
                    raise ValueError("未收盘、休市或缺少该年交易日历")
                if row["basis"] not in ("raw", "adjusted"):
                    raise ValueError("价格口径用 raw 或 adjusted")
                key += ":" + day.isoformat()
                value = dict(date=day.isoformat(), close=amount(row["close"]), basis=row["basis"])
            if key in result:
                raise ValueError("文件内有重复记录 " + key)
            result[key] = dict(market=market, symbol=symbol, currency=currency, **value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"第 {line} 行 · {exc}") from exc
    if not result:
        raise ValueError("没有可导入的数据")
    return result


def positions(data, now):
    rows = []
    totals = defaultdict(Decimal)
    for key, row in data["positions"].items():
        day = latest_close_day(row["market"], now)
        # An adjusted historical price is not a local portfolio mark.
        px = data["prices"].get(key + ":" + day, {})
        fresh = px.get("basis") == "raw" and bool(day)
        mark = Decimal(px["close"]) * Decimal(row["quantity"]) if fresh else None
        if fresh:
            totals[row["currency"]] += mark
        rows.append({**row, "key": key, "day": day, "value": f"{mark:.2f}" if fresh else None,
                     "principal": f'{Decimal(row["cost"]) * Decimal(row["quantity"]):.2f}'})
    return {"rows": rows, "totals": {k: f"{v:.2f}" for k, v in totals.items()},
            "excluded": sum(r["value"] is None for r in rows)}


def compare(events, prices, benchmark, now):
    """First completed close strictly after information was observable. No gap filling."""
    market, _ = benchmark.split(":")
    samples = {n: [] for n in HORIZONS}
    dates = {}
    total = 0
    for event in events:
        if event["market"] != market or event["key"] == benchmark:
            continue
        total += 1
        seen = datetime.fromisoformat(event["known"])
        day = seen.astimezone(ZONES[market.upper()]).date()
        cache_key = (day, seen.time())
        if cache_key not in dates:
            days = []
            for _ in range(55):
                if not calendar_known(market, day):
                    break
                spans = session_intervals(market, day)
                if spans and seen < spans[-1][1] <= now:
                    days.append(day.isoformat())
                if len(days) > max(HORIZONS) or day > now.date() + timedelta(days=1):
                    break
                day += timedelta(days=1)
            dates[cache_key] = days
        days = dates[cache_key]
        for horizon in HORIZONS:
            if len(days) <= horizon:
                continue
            rows = [prices.get(key + ":" + days[i]) for key in (event["key"], benchmark)
                    for i in (0, horizon)]
            if not all(rows) or len({(r["basis"], r["currency"]) for r in rows}) != 1:
                continue
            a, b, c, d = (Decimal(r["close"]) for r in rows)
            samples[horizon].append(round(float((b/a - d/c)*100), 3))
    return [{"days": n, "count": len(x), "missing": total-len(x),
             "low": min(x), "median": median(x), "high": max(x)} if x
            else {"days": n, "count": 0, "missing": total} for n, x in samples.items()]


class Journal:
    def __init__(self, directory):
        self.path = Path(directory) / "research.json"

    def read(self):
        if not self.path.exists():
            return {"positions": {}, "prices": {}, "notes": [], "ratings": {}, "read": [], "undo": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(k in data for k in ("positions", "prices", "notes", "ratings", "read", "undo")):
            raise ValueError("研究档案结构不完整，请从备份恢复")
        return data

    def change(self, req, data, now, events, catalog):
        action = req["action"]
        if req.get("version") != digest(data):
            raise ValueError("另一窗口已修改研究记录，请刷新后重试")
        if action == "export":
            return {k: v for k, v in data.items() if k != "undo"}
        if action == "clear":
            if req.get("confirm") != "删除本机记录":
                raise ValueError("未确认清空")
            self.path.unlink(missing_ok=True)
            return {"ok": True}
        if action in ("preview", "import"):
            kind = req["kind"]
            try:
                parsed = parse_csv(req["csv"], kind, now)
            except csv.Error as exc:
                raise ValueError("CSV 引号或分隔符错误") from exc
            unknown = sorted({":".join(k.split(":")[:2]) for k in parsed} - catalog)
            token = digest((parsed, data[kind]))
            if action == "preview":
                return {"count": len(parsed), "replace": len(parsed.keys() & data[kind].keys()),
                        "unknown": unknown, "sample": list(parsed.values())[:8], "token": token}
            if req.get("token") != token or (unknown and req.get("acceptUnknown") is not True):
                raise ValueError("请先核对匹配结果及未收录证券")
            data["undo"] = {"kind": kind, "before": {k: data[kind].get(k) for k in parsed}}
            data[kind].update(parsed)
        elif action == "undo" and data["undo"]:
            undo = data["undo"]
            for k, v in undo["before"].items():
                if v is None:
                    data[undo["kind"]].pop(k, None)
                else:
                    data[undo["kind"]][k] = v
            data["undo"] = {}
        elif action == "reason":
            key = req["key"]
            reason = str(req["text"]).strip()
            if key not in catalog and key not in data["positions"] and key not in data.get("reasons", {}):
                raise ValueError("请先核对证券代码")
            if len(reason) > 500:
                raise ValueError("关注理由最多 500 字")
            reasons = data.setdefault("reasons", {})
            if reason:
                reasons[key] = reason
            else:
                reasons.pop(key, None)
        elif action == "remove":
            del data["positions"][req["key"]]
            data["undo"] = {}
        elif action == "review":
            note = next((n for n in data["notes"] if n["id"] == req["id"]), None)
            if not note:
                raise ValueError("记录已不存在")
            note["reviewed"] = now_utc()
        elif action in ("read", "note", "rate"):
            event = events[req["id"]]
            if action == "read":
                data["read"] = sorted(set(data["read"]) ^ {event["id"]})
            elif action == "rate" and req["rating"] in RATINGS:
                data["ratings"][event["id"]] = {"source": event["source"], "rating": req["rating"]}
            elif action == "note":
                text, counter = str(req["text"]).strip(), str(req.get("counter", "")).strip()
                if not text or max(len(text), len(counter)) > 1500:
                    raise ValueError("请填写观察理由，每栏最多 1,500 字")
                due = date.fromisoformat(req["due"]).isoformat() if req.get("due") else ""
                data["notes"].append({"id": digest((event["id"], len(data["notes"]), now_utc()))[:16],
                                      "event": event["id"], "key": event["key"], "title": event["label"],
                                      "text": text, "counter": counter, "due": due, "created": now_utc()})
            else:
                raise ValueError("反馈类型无效")
        else:
            raise ValueError("操作无效或无可撤销的导入")
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        write_json(self.path, data)
        return {"ok": True}
