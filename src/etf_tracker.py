"""Active ETF daily holdings & true share-count diff tracker (pure stdlib)."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from src.http_utils import get_ssl_context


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
    latest_date = ""

    for fund in funds:
        url = f"https://arkfunds.io/api/v2/etf/holdings?symbol={fund}"
        try:
            data = _http_get_json(url)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"[ETF] Failed to fetch {fund}: {exc}", file=sys.stderr)
            continue

        date_to = str(data.get("date_to") or "")
        if date_to > latest_date:
            latest_date = date_to

        fund_map: dict[str, dict[str, Any]] = {}
        for row in data.get("holdings", []):
            ticker = str(row.get("ticker") or "").upper().strip()
            if not ticker:
                continue
            fund_map[ticker] = {
                "ticker": ticker,
                "company": str(row.get("company") or "").strip(),
                "shares": float(row.get("shares") or 0.0),
                "share_price": float(row.get("share_price") or 0.0),
                "market_value": float(row.get("market_value") or 0.0),
                "weight": float(row.get("weight") or 0.0),
                "date": str(row.get("date") or date_to),
            }
        if fund_map:
            snapshot[fund] = fund_map
        time.sleep(0.2)

    return latest_date, snapshot


def fetch_ark_recent_trades(funds: list[str]) -> list[dict[str, Any]]:
    """Fetch official daily trade logs (Buy/Sell) reported by ARK funds."""
    all_trades: list[dict[str, Any]] = []
    for fund in funds:
        url = f"https://arkfunds.io/api/v2/etf/trades?symbol={fund}"
        try:
            data = _http_get_json(url)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"[ETF] Failed to fetch trades for {fund}: {exc}", file=sys.stderr)
            continue
        for t in data.get("trades", []):
            ticker = str(t.get("ticker") or "").upper().strip()
            if not ticker:
                continue
            all_trades.append(
                {
                    "etf": fund,
                    "date": str(t.get("date") or ""),
                    "ticker": ticker,
                    "company": str(t.get("company") or "").strip(),
                    "direction": str(t.get("direction") or "").strip(),
                    "shares": float(t.get("shares") or 0.0),
                    "etf_percent": float(t.get("etf_percent") or 0.0),
                }
            )
        time.sleep(0.2)
    return all_trades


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
                    date=str(ref.get("date") or fallback_date),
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
