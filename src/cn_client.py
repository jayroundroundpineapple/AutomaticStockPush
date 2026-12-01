"""Pure-stdlib China A-share public smart-money data client (zero API key, config-driven endpoints)."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from src.http_utils import get_ssl_context


DEFAULT_USER_AGENT = "AutomaticStockPush/2.0"


def _to_float(val: Any) -> float:
    if val is None or val == "" or val == "-":
        return 0.0
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0


def _em_secid(code: str) -> str:
    c = str(code).strip()
    return f"1.{c}" if c.startswith(("5", "6", "9")) else f"0.{c}"


class CnMarketClient:
    """Rate-limited, fault-tolerant HTTP client for China A-share public smart-money feeds."""

    def __init__(
        self,
        endpoints: dict[str, str] | None = None,
        min_interval_sec: float = 0.25,
        timeout_sec: int = 18,
    ) -> None:
        self.endpoints = endpoints or {}
        self.min_interval_sec = min_interval_sec
        self.timeout_sec = timeout_sec
        self._last_ts = 0.0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_ts
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_ts = time.monotonic()

    def get_json(self, url: str, retries: int = 2) -> Any:
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            self._throttle()
            req = urllib.request.Request(
                url,
                headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json,*/*"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec, context=get_ssl_context()) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
                last_err = exc
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 403, 404):
                    break
                time.sleep(0.6 * (attempt + 1))
        raise RuntimeError(f"CN request failed: {last_err}")

    def _detail_url(self, path: str) -> str:
        base = self.endpoints.get("detail_base", "").rstrip("/")
        return f"{base}{path}" if base else ""

    def _datacenter_get(self, report_name: str, columns: str, sort_cols: str, sort_types: str, page_size: int) -> list[dict[str, Any]]:
        base = self.endpoints.get("datacenter_api", "").strip()
        if not base:
            return []
        params = urllib.parse.urlencode(
            {
                "sortColumns": sort_cols,
                "sortTypes": sort_types,
                "pageSize": str(page_size),
                "pageNumber": "1",
                "reportName": report_name,
                "columns": columns,
                "source": "WEB",
                "client": "WEB",
            }
        )
        try:
            payload = self.get_json(f"{base}?{params}")
            return (payload.get("result") or {}).get("data") or []
        except Exception as exc:  # noqa: BLE001
            print(f"[CN] {report_name} failed: {exc}", file=sys.stderr)
            return []

    def fetch_holder_changes(self, page_size: int = 60) -> list[dict[str, Any]]:
        rows = self._datacenter_get(
            "RPT_SHARE_HOLDER_INCREASE",
            "SECURITY_CODE,SECURITY_NAME_ABBR,HOLDER_NAME,DIRECTION,CHANGE_NUM,CHANGE_RATIO,AFTER_CHANGE_RATIO,AVG_PRICE,END_DATE,NOTICE_DATE",
            "END_DATE,SECURITY_CODE",
            "-1,-1",
            page_size,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            shares = _to_float(r.get("CHANGE_NUM"))
            price = _to_float(r.get("AVG_PRICE"))
            out.append(
                {
                    "code": code,
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "holder": str(r.get("HOLDER_NAME") or "").strip(),
                    "direction": str(r.get("DIRECTION") or "").strip(),
                    "shares": shares,
                    "change_ratio_pct": _to_float(r.get("CHANGE_RATIO")),
                    "after_ratio_pct": _to_float(r.get("AFTER_CHANGE_RATIO")),
                    "avg_price": price,
                    "est_value_cny": abs(shares * price),
                    "event_date": str(r.get("END_DATE") or "")[:10],
                    "notice_date": str(r.get("NOTICE_DATE") or "")[:10],
                    "url": self._detail_url(f"/gdggcg/detail/{code}.html"),
                }
            )
        return out

    def fetch_lhb_institution_stats(self, page_size: int = 80) -> list[dict[str, Any]]:
        rows = self._datacenter_get(
            "RPT_ORGANIZATION_TRADE_DETAILS",
            "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,CLOSE_PRICE,CHANGE_RATE,BUY_TIMES,SELL_TIMES,BUY_AMT,SELL_AMT,NET_BUY_AMT,EXPLANATION",
            "TRADE_DATE,NET_BUY_AMT",
            "-1,-1",
            page_size,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            trade_dt = str(r.get("TRADE_DATE") or "")[:10]
            out.append(
                {
                    "code": code,
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "trade_date": trade_dt,
                    "close_price": _to_float(r.get("CLOSE_PRICE")),
                    "change_pct": _to_float(r.get("CHANGE_RATE")),
                    "buy_seats": int(_to_float(r.get("BUY_TIMES"))),
                    "sell_seats": int(_to_float(r.get("SELL_TIMES"))),
                    "buy_amt_cny": _to_float(r.get("BUY_AMT")),
                    "sell_amt_cny": _to_float(r.get("SELL_AMT")),
                    "net_buy_cny": _to_float(r.get("NET_BUY_AMT")),
                    "reason": str(r.get("EXPLANATION") or "").strip(),
                    "url": self._detail_url(f"/stock/lhb,{trade_dt},{code}.html"),
                }
            )
        return out

    def fetch_block_trades(self, page_size: int = 80) -> list[dict[str, Any]]:
        rows = self._datacenter_get(
            "RPT_DATA_BLOCKTRADE",
            "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,DEAL_PRICE,CLOSE_PRICE,PREMIUM_RATIO,DEAL_AMT,DEAL_VOLUME,BUYER_NAME,SELLER_NAME",
            "TRADE_DATE,DEAL_AMT",
            "-1,-1",
            page_size,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            raw_amt = _to_float(r.get("DEAL_AMT"))
            amt_cny = raw_amt * 10000.0 if 0 < raw_amt < 1_000_000 else raw_amt
            prem_ratio = _to_float(r.get("PREMIUM_RATIO"))
            prem_pct = prem_ratio * 100.0 if abs(prem_ratio) <= 1.0 else prem_ratio
            out.append(
                {
                    "code": code,
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "trade_date": str(r.get("TRADE_DATE") or "")[:10],
                    "deal_price": _to_float(r.get("DEAL_PRICE")),
                    "close_price": _to_float(r.get("CLOSE_PRICE")),
                    "premium_pct": round(prem_pct, 2),
                    "amount_cny": amt_cny,
                    "buyer": str(r.get("BUYER_NAME") or "").strip(),
                    "seller": str(r.get("SELLER_NAME") or "").strip(),
                    "url": self._detail_url(f"/dzjy/detail/{code}.html"),
                }
            )
        return out

    def fetch_major_notices(self, page_size: int = 60, pages: int = 1) -> list[dict[str, Any]]:
        base = self.endpoints.get("notice_api", "").strip()
        if not base:
            return []
        out: list[dict[str, Any]] = []
        for page in range(1, max(1, pages) + 1):
            params = urllib.parse.urlencode(
                {"sr": "-1", "page_size": str(page_size), "page_index": str(page), "ann_type": "A", "f_node": "0", "s_node": "0"}
            )
            try:
                payload = self.get_json(f"{base}?{params}")
                rows = (payload.get("data") or {}).get("list") or []
            except Exception as exc:  # noqa: BLE001
                print(f"[CN] fetch_major_notices page {page} failed: {exc}", file=sys.stderr)
                break
            for r in rows:
                codes = r.get("codes") or []
                code = str(codes[0].get("stock_code") or "").strip() if codes else ""
                name = str(codes[0].get("short_name") or "").strip() if codes else ""
                art_code = str(r.get("art_code") or "").strip()
                title = str(r.get("title") or "").strip()
                if not code or not title:
                    continue
                path = f"/notices/detail/{code}/{art_code}.html" if art_code else f"/notices/stock/{code}.html"
                out.append(
                    {
                        "id": art_code or f"{code}:{title[:24]}",
                        "code": code,
                        "name": name,
                        "title": title,
                        "notice_date": str(r.get("notice_date") or "")[:10],
                        "url": self._detail_url(path),
                    }
                )
        return out

    def fetch_etf_snapshots(self, etf_cfgs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        base = self.endpoints.get("etf_quote_api", "").strip()
        if not etf_cfgs or not base:
            return {}
        secids = ",".join(_em_secid(e["code"]) for e in etf_cfgs)
        params = urllib.parse.urlencode({"fltt": "2", "invt": "2", "fields": "f12,f14,f2,f3,f5,f6,f38", "secids": secids})
        try:
            payload = self.get_json(f"{base}?{params}")
            rows = (payload.get("data") or {}).get("diff") or []
        except Exception as exc:  # noqa: BLE001
            print(f"[CN] fetch_etf_snapshots failed: {exc}", file=sys.stderr)
            return {}
        meta_map = {str(e["code"]): e for e in etf_cfgs}
        snap: dict[str, dict[str, Any]] = {}
        for r in rows:
            code = str(r.get("f12") or "").strip()
            if not code:
                continue
            meta = meta_map.get(code, {})
            snap[code] = {
                "code": code,
                "name": str(meta.get("name") or r.get("f14") or code),
                "role": str(meta.get("role") or ""),
                "price": _to_float(r.get("f2")),
                "change_pct": _to_float(r.get("f3")),
                "turnover_cny": _to_float(r.get("f6")),
                "shares": _to_float(r.get("f38")),
            }
        return snap
