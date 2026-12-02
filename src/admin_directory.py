"""Cached, source-verified candidates for the watchlist editor."""
from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone

from src.http_utils import get_ssl_context
from src.watchlist_config import normalize, now_utc, write_json

SOURCES = {
    "cn": "https://www.cninfo.com.cn/new/data/szse_stock.json",
    "us": "https://www.sec.gov/files/company_tickers_exchange.json",
}


def parse_directory(market, payload):
    out = []
    if market == "cn":
        for r in payload["stockList"]:
            code, name = r["code"], r["zwjc"]
            if r.get("category") != "A股" or not re.fullmatch(r"\d{6}", code) or not name:
                continue
            # The CNINFO list also contains former listings and other security types.
            if "退" in name:
                continue
            if code.startswith(("00", "30")):
                exchange = "SZSE"
            elif code.startswith(("60", "68")):
                exchange = "SSE"
            elif code.startswith(("92", "43", "83", "87", "88")):
                exchange = "BSE"
            else:
                continue
            out.append(dict(symbol=code, name=name, exchange=exchange, kind="A股"))
    else:
        for values in payload["data"]:
            r = dict(zip(payload["fields"], values))
            symbol, exchange = normalize(r["ticker"]), r.get("exchange")
            if not r.get("cik") or not symbol or not exchange:
                continue
            out.append(dict(symbol=symbol, name=r["name"], exchange=exchange,
                            kind="SEC 上市证券", cik=str(int(r["cik"])).zfill(10)))
        by_issuer = {}
        for row in out:
            by_issuer.setdefault(row["cik"], set()).add(row["symbol"])
        for row in out:
            siblings = sorted(by_issuer[row["cik"]] - {row["symbol"]})
            if siblings:
                row["issuer_symbols"] = siblings
    if not out:
        raise ValueError("证券目录为空，无法核验代码")
    return out


def directory(cache_dir, market, agent, force=False):
    path = cache_dir / f"directory-{market}.json"
    cached = json.loads(path.read_text()) if path.exists() else {}
    if cached and not force:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(cached["updated"])
        if age < timedelta(days=1):
            return cached
    try:
        req = urllib.request.Request(SOURCES[market], headers={"User-Agent": agent})
        with urllib.request.urlopen(req, context=get_ssl_context(), timeout=12) as resp:
            rows = parse_directory(market, json.load(resp))
        current = {"updated": now_utc(), "rows": rows, "source": SOURCES[market]}
        write_json(path, current)
        return current
    except (OSError, ValueError, KeyError) as exc:
        if cached:
            return {**cached, "warning": "目录刷新失败，当前使用上次缓存。"}
        raise ValueError("证券目录暂时不可用，请稍后刷新。") from exc


def find(rows, term):
    q = normalize(term)
    if not q:
        return []
    exact = [r for r in rows if normalize(r["symbol"]) == q or r["name"].upper() == q]
    return exact or [r for r in rows if q in normalize(r["symbol"]) or q in r["name"].upper()][:20]
