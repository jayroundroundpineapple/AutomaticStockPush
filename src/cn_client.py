"""Pure-stdlib China A-share public smart-money data client (zero API key, config-driven endpoints)."""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from src.http_utils import get_ssl_context


DEFAULT_USER_AGENT = "AutomaticStockPush/2.0"


CST = timezone(timedelta(hours=8))


def _number(val: Any) -> float | None:
    try:
        number = float(val)
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _day(value: Any) -> str:
    try:
        return datetime.fromisoformat(str(value)[:10]).date().isoformat()
    except ValueError:
        return ""


def _public_time(value: Any) -> str:
    # Eastmoney display_time sometimes has a fourth colon before milliseconds.
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2} [0-2]\d:[0-5]\d:[0-5]\d)(?::\d{3})?", str(value or ""))
    if not match:
        return ""
    try:
        dt = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    return "" if dt.time() == datetime.min.time() else match[1] + " 北京时间"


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
        self.coverage: dict[str, str] = {}
        self.notice_watermark = ""
        self.notice_state: dict[str, Any] = {}
        self.next_notice_state: dict[str, Any] = {}
        self.source_dates: dict[str, str] = {}
        self.completed_dates: dict[str, str] = {}
        self._notice_text_cache: dict[str, str] = {}

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_ts
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_ts = time.monotonic()

    def get_json(self, url: str, retries: int = 2) -> Any:
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            self._throttle()
            headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json,*/*"}
            if "/api/qt/" in url:
                headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec, context=get_ssl_context()) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
            except (urllib.error.URLError, urllib.error.HTTPError, ConnectionError, TimeoutError, json.JSONDecodeError) as exc:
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
            self.coverage[report_name] = "未配置数据源"
            return []
        day_field = sort_cols.split(",")[0]
        today = datetime.now(CST).date()
        rolling_start = today - timedelta(days=4)
        last_date = self.source_dates.get(report_name, "")
        start = min(rolling_start, date.fromisoformat(last_date)) if _day(last_date) else rolling_start
        end = min(start + timedelta(days=4), today)
        upper = end + timedelta(days=1) if day_field == "NOTICE_DATE" else end
        filters = f"({day_field}>='{start}')({day_field}<='{upper}')"
        if report_name == "RPT_DATA_BLOCKTRADE":
            filters += '(SECURITY_TYPE="EQA")'
        out: list[dict[str, Any]] = []
        for page in range(1, 41):
            params = urllib.parse.urlencode({
                "sortColumns": sort_cols, "sortTypes": sort_types,
                "pageSize": page_size, "pageNumber": page, "reportName": report_name,
                "columns": columns, "source": "WEB", "client": "WEB", "filter": filters,
            })
            try:
                payload = self.get_json(f"{base}?{params}")
                result = payload.get("result")
                if result is None and (str(payload.get("code")) == "9201" or payload.get("message") == "暂无数据"):
                    result = {"data": [], "pages": 0}
                if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                    raise ValueError("返回数据缺少有效明细")
                rows = result["data"]
                out.extend(rows)
                self.coverage[report_name] = f"{start} 至 {upper}，{page} 页，{len(out)} 条"
                if page >= int(result.get("pages", page + 1)) or len(rows) < page_size:
                    self.completed_dates[report_name] = end.isoformat()
                    if end < today:
                        self.coverage[report_name] += "，正在补采历史窗口"
                    break
            except Exception as exc:
                self.coverage[report_name] = f"第 {page} 页读取失败，仅取得 {len(out)} 条"
                print(f"[CN] {report_name} page {page}: {exc}", file=sys.stderr)
                break
        else:
            self.coverage[report_name] += "，达到页数上限，覆盖不完整"
        return out

    def fetch_holder_changes(self, page_size: int = 60) -> list[dict[str, Any]]:
        rows = self._datacenter_get(
            "RPT_SHARE_HOLDER_INCREASE",
            "SECURITY_CODE,SECURITY_NAME_ABBR,HOLDER_NAME,DIRECTION,CHANGE_NUM,AFTER_CHANGE_RATE,HOLD_RATIO,TRADE_AVERAGE_PRICE,START_DATE,END_DATE,NOTICE_DATE,EITIME,MARKET",
            "NOTICE_DATE,SECURITY_CODE,HOLDER_NAME",
            "-1,1,1",
            page_size,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            shares_wan = _number(r.get("CHANGE_NUM"))
            if shares_wan is None:
                continue
            shares = abs(shares_wan) * 10000
            price = _number(r.get("TRADE_AVERAGE_PRICE"))
            out.append(
                {
                    "code": code,
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "holder": str(r.get("HOLDER_NAME") or "").strip(),
                    "direction": str(r.get("DIRECTION") or "").strip(),
                    "shares": shares,
                    "change_ratio_pct": _number(r.get("AFTER_CHANGE_RATE")),
                    "after_ratio_pct": _number(r.get("HOLD_RATIO")),
                    "avg_price": price,
                    "est_value_cny": shares * price if price is not None and price > 0 else None,
                    "start_date": _day(r.get("START_DATE")),
                    "market": str(r.get("MARKET") or ""),
                    "event_date": str(r.get("END_DATE") or "")[:10],
                    "notice_date": str(r.get("NOTICE_DATE") or "")[:10],
                    "published_at": _public_time(r.get("EITIME")),
                    "url": self._detail_url(f"/gdggcg/gddetail/{code}.html"),
                }
            )
        return out

    def fetch_executive_changes(self, page_size: int = 80) -> list[dict[str, Any]]:
        """Fetch A-share executive/director/supervisor (董监高) share change details."""
        rows = self._datacenter_get(
            "RPT_EXECUTIVE_HOLD_DETAILS",
            "SECURITY_CODE,SECURITY_NAME,CHANGE_DATE,PERSON_NAME,DSE_PERSON_NAME,POSITION_NAME,PERSON_DSE_RELATION,CHANGE_SHARES,AVERAGE_PRICE,CHANGE_AMOUNT,CHANGE_RATIO,BEGIN_HOLD_NUM,END_HOLD_NUM,CHANGE_AFTER_HOLDNUM,CHANGE_REASON",
            "CHANGE_DATE,SECURITY_CODE,DSE_PERSON_NAME",
            "-1,1,1",
            page_size,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "").strip()
            raw_shares = _number(r.get("CHANGE_SHARES"))
            if not code or raw_shares is None or raw_shares == 0:
                continue
            shares = abs(raw_shares)
            price = _number(r.get("AVERAGE_PRICE"))
            raw_amt = _number(r.get("CHANGE_AMOUNT"))
            est_val = abs(raw_amt) if raw_amt is not None and abs(raw_amt) > 0 else (
                shares * price if price is not None and price > 0 else None
            )
            after_shares = _number(r.get("END_HOLD_NUM"))
            if after_shares is None:
                after_shares = _number(r.get("CHANGE_AFTER_HOLDNUM"))
            actor = str(r.get("DSE_PERSON_NAME") or r.get("PERSON_NAME") or "").strip()
            out.append(
                {
                    "code": code,
                    "name": str(r.get("SECURITY_NAME") or "").strip(),
                    "actor": actor,
                    "position": str(r.get("POSITION_NAME") or "").strip(),
                    "relation": str(r.get("PERSON_DSE_RELATION") or "").strip(),
                    "direction": "增持" if raw_shares > 0 else "减持",
                    "shares": shares,
                    "avg_price": price,
                    "est_value_cny": est_val,
                    "change_ratio_pct": _number(r.get("CHANGE_RATIO")),
                    "after_shares": after_shares,
                    "change_reason": str(r.get("CHANGE_REASON") or "").strip(),
                    "change_date": _day(r.get("CHANGE_DATE")),
                    "url": self._detail_url(f"/gdggcg/gddetail/{code}.html"),
                }
            )
        return out

    def fetch_lhb_institution_stats(self, page_size: int = 80) -> list[dict[str, Any]]:
        rows = self._datacenter_get(
            "RPT_ORGANIZATION_TRADE_DETAILS",
            "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,CLOSE_PRICE,CHANGE_RATE,BUY_TIMES,SELL_TIMES,BUY_AMT,SELL_AMT,NET_BUY_AMT,EXPLANATION",
            "TRADE_DATE,SECURITY_CODE,EXPLANATION",
            "-1,1,1",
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
                    "close_price": _number(r.get("CLOSE_PRICE")),
                    "change_pct": _number(r.get("CHANGE_RATE")),
                    "buy_seats": _number(r.get("BUY_TIMES")),
                    "sell_seats": _number(r.get("SELL_TIMES")),
                    "buy_amt_cny": _number(r.get("BUY_AMT")),
                    "sell_amt_cny": _number(r.get("SELL_AMT")),
                    "net_buy_cny": _number(r.get("NET_BUY_AMT")),
                    "reason": str(r.get("EXPLANATION") or "").strip(),
                    "url": self._detail_url(f"/stock/lhb,{trade_dt},{code}.html"),
                }
            )
        return out

    def fetch_lhb_seat_details(self, page_size: int = 200) -> dict[tuple[str, str, str], dict[str, Any]]:
        """Fetch top-5 LHB buy/sell seat details across all brokerages, Stock Connect, and institutions."""
        buy_rows = self._datacenter_get(
            "RPT_BILLBOARD_DAILYDETAILSBUY",
            "SECURITY_CODE,TRADE_DATE,OPERATEDEPT_NAME,BUY,SELL,NET,EXPLANATION,CHANGE_RATE,CLOSE_PRICE,TRADE_ID",
            "TRADE_DATE,SECURITY_CODE,BUY",
            "-1,1,-1",
            page_size,
        )
        sell_rows = self._datacenter_get(
            "RPT_BILLBOARD_DAILYDETAILSSELL",
            "SECURITY_CODE,TRADE_DATE,OPERATEDEPT_NAME,BUY,SELL,NET,EXPLANATION,CHANGE_RATE,CLOSE_PRICE,TRADE_ID",
            "TRADE_DATE,SECURITY_CODE,SELL",
            "-1,1,-1",
            page_size,
        )
        name_rows = self._datacenter_get(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE",
            "TRADE_DATE,SECURITY_CODE",
            "-1,1",
            page_size,
        )
        names: dict[str, str] = {}
        for nr in name_rows:
            c = str(nr.get("SECURITY_CODE") or "").strip()
            nm = str(nr.get("SECURITY_NAME_ABBR") or "").strip()
            if c and nm:
                names[c] = nm

        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}

        def _seat_kind(seat_name: str) -> str:
            if "机构专用" in seat_name:
                return "inst"
            if any(k in seat_name for k in ("沪股通专用", "深股通专用", "港股通")):
                return "northbound"
            if "拉萨" in seat_name and "东方财富" in seat_name:
                return "lhasa"
            return "broker"

        def _absorb(rows: list[dict[str, Any]], side: str) -> None:
            for r in rows:
                code = str(r.get("SECURITY_CODE") or "").strip()
                trade_dt = _day(r.get("TRADE_DATE"))
                reason = str(r.get("EXPLANATION") or "").strip()
                seat_name = str(r.get("OPERATEDEPT_NAME") or "").strip()
                if not code or not trade_dt or not seat_name:
                    continue
                buy_v = float(_number(r.get("BUY")) or 0.0)
                sell_v = float(_number(r.get("SELL")) or 0.0)
                net_v = _number(r.get("NET"))
                if net_v is None:
                    net_v = buy_v - sell_v
                slot = grouped.setdefault(
                    (code, trade_dt, reason),
                    {
                        "code": code,
                        "name": names.get(code, ""),
                        "trade_date": trade_dt,
                        "reason": reason,
                        "change_pct": _number(r.get("CHANGE_RATE")),
                        "close_price": _number(r.get("CLOSE_PRICE")),
                        "buy_raw": {},
                        "sell_raw": {},
                        "url": self._detail_url(f"/stock/lhb,{trade_dt},{code}.html"),
                    },
                )
                if not slot["name"] and names.get(code):
                    slot["name"] = names[code]
                entry = {
                    "seat": seat_name,
                    "kind": _seat_kind(seat_name),
                    "buy_cny": buy_v,
                    "sell_cny": sell_v,
                    "net_cny": float(net_v),
                }
                bucket = slot["buy_raw"] if side == "buy" else slot["sell_raw"]
                dedup_k = (seat_name, round(buy_v, 2), round(sell_v, 2))
                bucket[dedup_k] = entry

        _absorb(buy_rows, "buy")
        _absorb(sell_rows, "sell")

        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        for key, slot in grouped.items():
            buy_top5 = sorted(slot["buy_raw"].values(), key=lambda x: x["buy_cny"], reverse=True)[:5]
            sell_top5 = sorted(slot["sell_raw"].values(), key=lambda x: x["sell_cny"], reverse=True)[:5]
            all_unique = list({(e["seat"], round(e["buy_cny"], 2), round(e["sell_cny"], 2)): e for e in buy_top5 + sell_top5}.values())
            nb_net = sum(e["net_cny"] for e in all_unique if e["kind"] == "northbound")
            nb_buy = sum(e["buy_cny"] for e in buy_top5 if e["kind"] == "northbound")
            inst_net = sum(e["net_cny"] for e in all_unique if e["kind"] == "inst")
            lhasa_buy = sum(e["buy_cny"] for e in buy_top5 if e["kind"] == "lhasa")
            lhasa_sell = sum(e["sell_cny"] for e in sell_top5 if e["kind"] == "lhasa")
            out[key] = {
                "code": slot["code"],
                "name": slot["name"],
                "trade_date": slot["trade_date"],
                "reason": slot["reason"],
                "change_pct": slot["change_pct"],
                "close_price": slot["close_price"],
                "buy_top5": buy_top5,
                "sell_top5": sell_top5,
                "northbound_buy_cny": nb_buy,
                "northbound_net_cny": nb_net,
                "inst_net_cny": inst_net,
                "lhasa_buy_cny": lhasa_buy,
                "lhasa_sell_cny": lhasa_sell,
                "url": slot["url"],
            }
        return out

    def fetch_block_trades(self, page_size: int = 80) -> list[dict[str, Any]]:
        rows = self._datacenter_get(
            "RPT_DATA_BLOCKTRADE",
            "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,DEAL_PRICE,CLOSE_PRICE,PREMIUM_RATIO,DEAL_AMT,DEAL_VOLUME,BUYER_NAME,SELLER_NAME,DAILY_RANK",
            "TRADE_DATE,SECURITY_CODE,DAILY_RANK",
            "-1,1,1",
            page_size,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            amount = _number(r.get("DEAL_AMT"))  # raw yuan, not the website's displayed 万元
            volume = _number(r.get("DEAL_VOLUME"))  # shares
            price = _number(r.get("DEAL_PRICE"))
            close = _number(r.get("CLOSE_PRICE"))
            ratio = _number(r.get("PREMIUM_RATIO"))  # raw fraction: -0.005 means -0.5%
            premium = ratio * 100 if ratio is not None else None
            if not (amount and volume and price and close and min(amount, volume, price, close) > 0):
                amount = None
            elif not math.isclose(amount, volume * price, rel_tol=0.001, abs_tol=100):
                amount = None
            if premium is None or not price or not close or abs(premium - (price / close - 1) * 100) > 0.1:
                premium = None
            out.append(
                {
                    "code": code,
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "trade_date": str(r.get("TRADE_DATE") or "")[:10],
                    "deal_price": _number(r.get("DEAL_PRICE")),
                    "close_price": _number(r.get("CLOSE_PRICE")),
                    "premium_pct": premium,
                    "amount_cny": amount,
                    "raw_amount": r.get("DEAL_AMT"),
                    "daily_rank": r.get("DAILY_RANK"),
                    "buyer": str(r.get("BUYER_NAME") or "").strip(),
                    "seller": str(r.get("SELLER_NAME") or "").strip(),
                    "url": self._detail_url(f"/dzjy/detail/{code}.html"),
                }
            )
        return out

    def _notice_page(self, base: str, page: int, size: int, start: str, end: str):
        params = urllib.parse.urlencode({"sr": "-1", "page_size": size, "page_index": page,
            "ann_type": "A", "f_node": "0", "s_node": "0", "begin_time": start, "end_time": end})
        data = self.get_json(f"{base}?{params}").get("data") or {}
        rows = data.get("list")
        if not isinstance(rows, list):
            raise ValueError("公告返回缺少明细")
        out = []
        for row in rows:
            title = str(row.get("title") or "").strip()
            art = str(row.get("art_code") or "").strip()
            for stock in row.get("codes") or []:
                code = str(stock.get("stock_code") or "").strip()
                if not code or not title:
                    continue
                day = _day(row.get("notice_date"))
                path = f"/notices/detail/{code}/{art}.html" if art else f"/notices/stock/{code}.html"
                out.append(dict(id=art or f"{code}:{day}:{title}", code=code, name=stock.get("short_name") or code,
                                title=title, notice_date=day, published_at=_public_time(row.get("display_time")),
                                url=self._detail_url(path)))
        total = data.get("total_hits")
        done = len(rows) < size or (total is not None and page * size >= int(total))
        return out, done

    def fetch_major_notices(self, page_size: int = 60, pages: int = 1) -> list[dict[str, Any]]:
        base = self.endpoints.get("notice_api", "").strip()
        if not base:
            self.coverage["公告"] = "未配置数据源"
            return []
        today = datetime.now(CST).date()
        fallback = (today - timedelta(days=4)).isoformat()
        # Tomorrow-dated company notices are commonly already visible in today's evening feed.
        end = (today + timedelta(days=1)).isoformat()
        start = min(self.notice_state.get("head_day", fallback), fallback)
        anchor = self.notice_state.get("head", self.notice_watermark)
        pending = dict(self.notice_state.get("backlog", {}))
        result: dict[tuple[str, str], dict[str, Any]] = {}
        head_day = self.notice_state.get("head_day", fallback)
        head = anchor
        count = 0
        try:
            for page in range(1, max(1, pages) + 1):
                rows, done = self._notice_page(base, page, page_size, start, end)
                count += 1
                result.update(((row["id"], row.get("code", "")), row) for row in rows)
                if done or (anchor and any(r["id"] == anchor for r in rows)):
                    break
            else:
                # Freeze the unvisited date range as independent one-day queries.
                # Keeping a separate page cursor per day lets the next run process a
                # fresh head while resuming a large evening backlog after a restart.
                last = date.fromisoformat(end)
                day = date.fromisoformat(start)
                while day <= last:
                    pending.setdefault(day.isoformat(), {"page": 1, "tail": ""})
                    day += timedelta(days=1)
            if result:
                first = next(iter(result.values()))
                head, head_day = first["id"], first["notice_date"] or fallback
            for _ in range(min(max(1, pages), 10)):
                if not pending:
                    break
                day = min(pending)
                cursor = pending[day]
                page = cursor["page"]
                if page > 1 and cursor.get("tail"):
                    previous, _ = self._notice_page(base, page - 1, page_size, day, day)
                    count += 1
                    if not previous or previous[-1]["id"] != cursor["tail"]:
                        # An insertion, deletion or reordering shifted the boundary.
                        page = 1
                rows, done = self._notice_page(base, page, page_size, day, day)
                count += 1
                result.update(((r["id"], r.get("code", "")), r) for r in rows)
                # Persist the last processed boundary only after a successful response.
                if done:
                    del pending[day]
                else:
                    pending[day] = {"page": page + 1, "tail": rows[-1]["id"] if rows else ""}
            status = "已扫描"
        except Exception as exc:
            status = "部分读取失败，下轮接续"
            print(f"[CN] announcement page failed: {type(exc).__name__}", file=sys.stderr)
        self.next_notice_state = dict(head=head, head_day=head_day, backlog=pending)
        status += f" {count} 页，取得 {len(result)} 条"
        if pending:
            status += f"，尚有 {len(pending)} 个日期待补采，最早 {min(pending)}"
        self.coverage["公告"] = status
        return list(result.values())

    def fetch_notice_text(self, art_code: str, max_pages: int = 2) -> str:
        """Fetch notice body text. The upstream API returns ~5000 chars per page as plain text.

        Bodies are already text-extracted upstream, so no PDF library is required. Page 1
        carries 信息披露义务人 / 变动性质 / 变动前后持股表, which is all the stake parser
        needs; page 2 is fetched only as headroom for longer 详式 reports.
        """
        art = str(art_code or "").strip()
        if not art:
            return ""
        if art in self._notice_text_cache:
            return self._notice_text_cache[art]
        template = self.endpoints.get("notice_content_api", "").strip()
        if not template:
            return ""
        chunks: list[str] = []
        total = 1
        for page in range(1, max(1, max_pages) + 1):
            url = template.format(art_code=urllib.parse.quote(art), page=page)
            try:
                payload = self.get_json(url)
            except Exception as exc:  # noqa: BLE001
                print(f"[CN] notice text {art} page {page}: {type(exc).__name__}", file=sys.stderr)
                break
            data = payload.get("data") or {}
            chunks.append(str(data.get("notice_content") or ""))
            try:
                total = max(1, int(data.get("page_size") or 1))
            except (TypeError, ValueError):
                total = 1
            if page >= total:
                break
        text = "".join(chunks)
        self._notice_text_cache[art] = text
        return text

    def _tencent_etfs(self, configs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        base = self.endpoints.get("etf_tencent_quote_api")
        if not base:
            return {}
        funds = {str(f["code"]): f for f in configs}
        symbols = ",".join(("sh" if _em_secid(code).startswith("1.") else "sz") + code for code in funds)
        try:
            self._throttle()
            req = urllib.request.Request(base + "?q=" + symbols, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=self.timeout_sec, context=get_ssl_context()) as resp:
                lines = resp.read().decode("gbk").splitlines()
        except (OSError, UnicodeError) as exc:
            print(f"[CN] Tencent ETF quote unavailable: {type(exc).__name__}", file=sys.stderr)
            return {}
        snapshots = {}
        for line in lines:
            parts = line.split('"')
            cells = parts[1].split("~") if len(parts) >= 3 else []
            if len(cells) <= 73 or cells[2] not in funds or cells[61] != "ETF":
                continue
            code = cells[2]
            try:
                quoted = datetime.strptime(cells[30], "%Y%m%d%H%M%S")
            except ValueError:
                continue
            price, shares, capital = (_number(cells[i]) for i in (3, 73, 45))
            # Protect against shifted columns or changed units using total market cap (亿元).
            if not price or not shares or not capital or not math.isclose(price * shares, capital * 1e8, rel_tol=.001, abs_tol=550000):
                shares = None
            fields = cells[35].split("/")
            snapshots[code] = dict(code=code, name=funds[code].get("name", cells[1]), role=funds[code].get("role", ""),
                quote_date=quoted.date().isoformat(), quote_at=quoted.strftime("%Y-%m-%d %H:%M:%S 北京时间"),
                provider="腾讯", shares=shares, price=price, change_pct=_number(cells[32]),
                turnover_cny=_number(fields[2]) if len(fields) == 3 else None)
        return snapshots

    def fetch_etf_snapshots(self, etf_cfgs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        base = self.endpoints.get("etf_quote_api", "").strip()
        if not etf_cfgs or not base:
            self.coverage["ETF 行情"] = "未配置"
            return {}
        secids = ",".join(_em_secid(e["code"]) for e in etf_cfgs)
        params = urllib.parse.urlencode({"fltt": "2", "invt": "2", "fields": "f12,f14,f2,f3,f5,f6,f38,f124", "secids": secids}, safe=",")
        hosts = [base, self.endpoints.get("etf_quote_backup_api")]
        for host in dict.fromkeys(h for h in hosts if h):
            try:
                payload = self.get_json(f"{host}?{params}", retries=0)
                rows = (payload.get("data") or {}).get("diff")
                if not isinstance(rows, list) or not rows:
                    raise ValueError("行情列表为空")
                break
            except Exception as exc:
                print(f"[CN] ETF quote unavailable: {type(exc).__name__}", file=sys.stderr)
        else:
            snapshots = self._tencent_etfs(etf_cfgs)
            self.coverage["ETF 行情"] = f"东方财富读取失败，腾讯取得 {len(snapshots)}/{len(etf_cfgs)} 只"
            return snapshots
        meta_map = {str(e["code"]): e for e in etf_cfgs}
        snap: dict[str, dict[str, Any]] = {}
        for r in rows:
            code = str(r.get("f12") or "").strip()
            if not code:
                continue
            meta = meta_map.get(code, {})
            ts = _number(r.get("f124"))
            quote_date = datetime.fromtimestamp(ts, CST).date().isoformat() if ts and 0 < ts < 5e9 else ""
            snap[code] = {
                "quote_date": quote_date,
                "quote_at": datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S 北京时间") if quote_date else "",
                "provider": "东方财富",
                "observed_on": datetime.now(CST).date().isoformat(),
                "code": code,
                "name": str(meta.get("name") or r.get("f14") or code),
                "role": str(meta.get("role") or ""),
                "price": _number(r.get("f2")),
                "change_pct": _number(r.get("f3")),
                "turnover_cny": _number(r.get("f6")),
                "shares": _number(r.get("f38")),
            }
        incomplete = [e for e in etf_cfgs if not snap.get(e["code"], {}).get("shares")
                      or not snap.get(e["code"], {}).get("quote_date")]
        if incomplete:
            backups = self._tencent_etfs(incomplete)
            snap.update((code, row) for code, row in backups.items() if row.get("quote_date") and row.get("shares"))
        self.coverage["ETF 行情"] = f"取得 {len(snap)}/{len(etf_cfgs)} 只"
        return snap
