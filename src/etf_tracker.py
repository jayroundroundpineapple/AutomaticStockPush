"""Active ETF daily holdings & true share-count diff tracker (pure stdlib)."""

from __future__ import annotations

import json
import math
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from src.http_utils import get_ssl_context
from src.event_time import market_day


@dataclass
class EtfHoldingDelta:
    etf: str
    date: str
    ticker: str
    company: str
    action: str  # NEW, EXIT, INCREASE, DECREASE
    shares_prev: float
    shares_curr: float
    delta_shares: float
    share_price: float
    est_flow_usd: float
    weight_curr: float
    previous_date: str = ""


def _http_get_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "AutomaticStockPush/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_ark_holdings_snapshot(funds: list[str]) -> tuple[str, dict[str, dict[str, dict[str, Any]]]]:
    """Fetch current holdings for ARK active ETFs via arkfunds.io v2 API.

    Returns (latest_date, {etf_symbol: {stock_ticker: holding_dict}}).
    """
    snapshot: dict[str, dict[str, dict[str, Any]]] = {}
    for fund in funds:
        url = f"https://arkfunds.io/api/v2/etf/holdings?symbol={fund}"
        try:
            data = _http_get_json(url)
            holdings = _rows(data, "holdings")
            fund_map: dict[str, dict[str, Any]] = {}
            for row in holdings:
                raw_tk = str(row.get("ticker") or "").upper().strip()
                comp = str(row.get("company") or "").strip()
                comp_u = comp.upper()
                cusip = str(row.get("cusip") or "").upper().strip()
                # Skip money-market/treasury/cash sweep lines that carry no equity ticker
                if not raw_tk and (
                    cusip.startswith("X9USD")
                    or any(k in comp_u for k in ("TRSY OBLIG", "TREASURY", "MONEY MARKET", "CASH"))
                ):
                    continue
                if raw_tk:
                    ticker = raw_tk
                elif "ANTHROPIC" in comp_u:
                    ticker = "ANT"
                elif "OPENAI" in comp_u:
                    ticker = "OPENAI"
                elif "SPACEX" in comp_u or "SPACE EXPLORATION" in comp_u:
                    ticker = "SPCX"
                elif "KALSHI" in comp_u:
                    ticker = "KALSHI"
                elif cusip:
                    ticker = cusip
                else:
                    raise ValueError("持仓证券代码缺失")

                shares_v = _number(row["shares"])
                mv_v = _number(row.get("market_value") or 0)
                wt_v = _number(row.get("weight") or 0)
                dt_v = market_day(row.get("date") or data.get("date_to"))
                if ticker in fund_map:
                    prev_row = fund_map[ticker]
                    prev_row["shares"] = float(prev_row["shares"]) + shares_v
                    prev_row["market_value"] = float(prev_row["market_value"]) + mv_v
                    prev_row["weight"] = float(prev_row["weight"]) + wt_v
                    if dt_v and (not prev_row["date"] or dt_v > str(prev_row["date"])):
                        prev_row["date"] = dt_v
                else:
                    fund_map[ticker] = {
                        "ticker": ticker,
                        "company": comp,
                        "shares": shares_v,
                        "share_price": _number(row.get("share_price") or 0),
                        "market_value": mv_v,
                        "weight": wt_v,
                        "date": dt_v,
                    }
            if not _fund_date(fund_map):
                raise ValueError("无有效且一致的持仓日期")
            snapshot[fund] = fund_map
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            print(f"[ETF] Failed to fetch holdings for {fund}: {exc}", file=sys.stderr)
        time.sleep(0.2)
    return max((_fund_date(rows) for rows in snapshot.values()), default=""), snapshot


def _number(raw: Any) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("非有限数值")
    return value


def _rows(data: dict, key: str) -> list[dict]:
    rows = data[key]
    if not isinstance(rows, list):
        raise ValueError("缺少明细")
    if data.get("has_more") or data.get("next") or (data.get("total") is not None and int(data["total"]) > len(rows)):
        raise ValueError("返回结果不完整")
    return rows


def fetch_ark_recent_trades(funds: list[str], coverage_notes: list[str] | None = None) -> list[dict[str, Any]]:
    """Read disclosed trade records separately from inferred holdings deltas."""
    all_trades = []
    for fund in funds:
        url = f"https://arkfunds.io/api/v2/etf/trades?symbol={fund}"
        try:
            data = _http_get_json(url)
            rows = _rows(data, "trades")
            trades = []
            for row in rows:
                ticker = str(row.get("ticker") or "").upper().strip()
                day = market_day(row.get("date"))
                side = str(row.get("direction") or "").title().strip()
                if not ticker or not day or side not in {"Buy", "Sell"}:
                    raise ValueError("交易明细缺少有效方向、证券或日期")
                trades.append({
                    "etf": fund, "date": day, "ticker": ticker, "company": str(row.get("company") or "").strip(),
                    "direction": side, "shares": _number(row["shares"]), "etf_percent": _number(row.get("etf_percent") or 0),
                })
            if coverage_notes is not None:
                latest = max((t["date"] for t in trades), default="")
                coverage_notes.append(f"{fund} 交易披露最近日期 {latest}" if latest else f"{fund} 本次返回零条交易披露")
            all_trades.extend(trades)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            if coverage_notes is not None:
                coverage_notes.append(f"{fund} 交易明细未完整取到")
            print(f"[ETF] Failed to fetch trades for {fund}: {exc}", file=sys.stderr)
        time.sleep(0.2)
    return all_trades


def _fund_date(rows: dict[str, dict]) -> str:
    dates = {market_day(row.get("date")) for row in rows.values()}
    return dates.pop() if len(dates) == 1 else ""


def reconcile_ark_snapshots(previous_holdings: dict, fetched_holdings: dict, configured_funds: list[str]) -> tuple[dict, list[EtfHoldingDelta], list[str]]:
    """Advance independently dated fund baselines; missing and stale funds retain history."""
    merged = {fund: previous_holdings[fund] for fund in configured_funds if fund in previous_holdings}
    deltas = []
    coverage = []
    newest = max((_fund_date(fetched_holdings.get(f, {})) for f in configured_funds), default="")
    for fund in configured_funds:
        old = previous_holdings.get(fund, {})
        new = fetched_holdings.get(fund, {})
        old_day, new_day = _fund_date(old), _fund_date(new)
        if not new_day or (old_day and new_day < old_day):
            coverage.append(f"{fund} 本次快照缺失、混期或倒退；保留基线 {old_day or '未知'}")
            continue
        if new_day < newest:
            coverage.append(f"{fund} 数据截至 {new_day}，落后于其他基金 {newest}")
        if new_day == old_day:
            continue
        if old_day:
            deltas.extend(diff_etf_snapshots({fund: old}, {fund: new}))
        else:
            coverage.append(f"{fund} 首次建立 {new_day} 基线，本期不计算变化")
        merged[fund] = new
    return merged, sorted(deltas, key=lambda d: abs(d.est_flow_usd), reverse=True), coverage


def diff_etf_snapshots(
    prev_snapshot: dict[str, dict[str, dict[str, Any]]],
    curr_snapshot: dict[str, dict[str, dict[str, Any]]],
    fallback_date: str = "",
) -> list[EtfHoldingDelta]:
    """Compare T vs T-1 holdings by true share count (ΔShares), ignoring price-driven weight drift."""
    deltas: list[EtfHoldingDelta] = []
    if not prev_snapshot:
        return deltas

    for etf, curr_map in curr_snapshot.items():
        prev_map = prev_snapshot.get(etf, {})
        if not prev_map:
            continue

        current_day = _fund_date(curr_map) or fallback_date
        previous_day = _fund_date(prev_map)
        all_tickers = set(prev_map.keys()) | set(curr_map.keys())
        for ticker in all_tickers:
            prev_row = prev_map.get(ticker)
            curr_row = curr_map.get(ticker)
            s_prev = float(prev_row["shares"]) if prev_row else 0.0
            s_curr = float(curr_row["shares"]) if curr_row else 0.0
            delta = s_curr - s_prev

            if abs(delta) < 1.0:
                continue

            if prev_row is None and curr_row is not None:
                action = "NEW"
            elif curr_row is None and prev_row is not None:
                action = "EXIT"
            elif delta > 0:
                action = "INCREASE"
            else:
                action = "DECREASE"

            ref = curr_row or prev_row or {}
            price = float(ref.get("share_price") or 0.0)
            deltas.append(
                EtfHoldingDelta(
                    etf=etf,
                    date=current_day,
                    previous_date=previous_day,
                    ticker=ticker,
                    company=str(ref.get("company") or ""),
                    action=action,
                    shares_prev=s_prev,
                    shares_curr=s_curr,
                    delta_shares=delta,
                    share_price=price,
                    est_flow_usd=delta * price,
                    weight_curr=float(curr_row.get("weight") or 0.0) if curr_row else 0.0,
                )
            )

    deltas.sort(key=lambda d: abs(d.est_flow_usd), reverse=True)
    return deltas
