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


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def detect_ark_rebalance(
    deltas: list[EtfHoldingDelta] | None,
    *,
    min_positions: int = 5,
    min_share: float = 0.7,
    tolerance: float = 0.2,
) -> dict[str, dict[str, Any]]:
    """Flag fund-level proportional rebalances (e.g. ARKK trimming ~0.47% of almost every holding).

    An ETF is flagged when at least ``min_positions`` and ``min_share`` of its changed positions
    moved in the same direction by nearly the same percentage of prior shares. Such basket-wide
    moves are usually cash-raising / rebalance mechanics rather than a stock-specific view, so
    downstream copy should not read them as targeted bullish/bearish calls.
    """
    by_fund: dict[str, list[EtfHoldingDelta]] = {}
    for d in deltas or []:
        etf = str(getattr(d, "etf", "") or "").strip().upper()
        action = str(getattr(d, "action", "") or "").upper()
        prev = float(getattr(d, "shares_prev", 0.0) or 0.0)
        delta = float(getattr(d, "delta_shares", 0.0) or 0.0)
        if not etf or action not in {"INCREASE", "DECREASE"} or prev <= 0 or abs(delta) < 1.0:
            continue
        by_fund.setdefault(etf, []).append(d)

    result: dict[str, dict[str, Any]] = {}
    for etf, rows in by_fund.items():
        sells = [r for r in rows if r.delta_shares < 0]
        buys = [r for r in rows if r.delta_shares > 0]
        dominant_buy = len(buys) > len(sells)
        dominant = buys if dominant_buy else sells
        if len(dominant) < min_positions or len(dominant) / len(rows) < min_share:
            continue
        ratios = {id(r): r.delta_shares / r.shares_prev * 100.0 for r in dominant}
        median = _median(list(ratios.values()))
        if abs(median) < 0.05:
            continue
        band = max(abs(median) * tolerance, 0.03)
        matched = [r for r in dominant if abs(ratios[id(r)] - median) <= band]
        if len(matched) < min_positions or len(matched) / len(rows) < min_share:
            continue
        matched_ids = {id(r) for r in matched}
        exceptions: list[dict[str, Any]] = []
        for r in rows:
            if id(r) in matched_ids:
                continue
            ratio = r.delta_shares / r.shares_prev * 100.0
            exceptions.append(
                {
                    "ticker": str(r.ticker).upper(),
                    "direction": "BUY" if r.delta_shares > 0 else "SELL",
                    "ratio_pct": round(ratio, 2),
                    "delta_shares": round(r.delta_shares, 2),
                    "multiple": round(abs(ratio / median), 2) if median else None,
                }
            )
        exceptions.sort(key=lambda e: abs(e["ratio_pct"]), reverse=True)
        verb = "加仓" if dominant_buy else "减仓"
        result[etf] = {
            "etf": etf,
            "direction": "BUY" if dominant_buy else "SELL",
            "ratio_pct": round(median, 2),
            "matched": len(matched),
            "changed": len(rows),
            "label": f"{etf} 全组合约 {median:+.2f}% 等比例{verb}（{len(matched)}/{len(rows)} 只变动持仓同幅）",
            "matched_tickers": sorted({str(r.ticker).upper() for r in matched}),
            "exceptions": exceptions,
        }
    return result


def rebalance_role(rebalance: dict[str, dict[str, Any]] | None, etf: str, ticker: str) -> dict[str, Any] | None:
    """Return how (etf, ticker) sits inside a detected rebalance: component or exception."""
    info = (rebalance or {}).get(str(etf or "").strip().upper())
    if not info:
        return None
    tk = str(ticker or "").strip().upper()
    if tk in set(info.get("matched_tickers") or []):
        return {
            "etf": info["etf"],
            "role": "component",
            "ratio_pct": info["ratio_pct"],
            "direction": info["direction"],
            "label": info["label"],
        }
    for ex in info.get("exceptions") or []:
        if str(ex.get("ticker") or "").upper() == tk:
            return {
                "etf": info["etf"],
                "role": "exception",
                "ratio_pct": ex.get("ratio_pct"),
                "direction": ex.get("direction"),
                "multiple": ex.get("multiple"),
                "fund_ratio_pct": info["ratio_pct"],
                "label": info["label"],
            }
    return None


def rebalance_note(role: dict[str, Any] | None) -> str:
    """Human-readable Chinese note for a signal summary / fact pack."""
    if not role:
        return ""
    etf = role.get("etf") or "ARK"
    fund_ratio = role.get("fund_ratio_pct", role.get("ratio_pct"))
    fund_verb = "加仓" if float(fund_ratio or 0) > 0 else "减仓"
    if role.get("role") == "component":
        return f"属 {etf} 全组合约 {float(fund_ratio):+.2f}% 等比例{fund_verb}的一部分，非针对单只标的的定向信号"
    ratio = float(role.get("ratio_pct") or 0.0)
    if role.get("direction") and role.get("direction") != ("BUY" if float(fund_ratio or 0) > 0 else "SELL"):
        return f"方向与 {etf} 全组合约 {float(fund_ratio):+.2f}% 等比例{fund_verb}相反，属例外调整"
    multiple = role.get("multiple")
    mult_txt = f"，约为组合幅度的 {float(multiple):.1f} 倍" if multiple else ""
    return f"幅度 {ratio:+.2f}% 偏离 {etf} 全组合等比例{fund_verb}（{float(fund_ratio):+.2f}%）{mult_txt}，属额外调整"


def rebalance_ticker_summary(rebalance: dict[str, dict[str, Any]] | None, ticker: str) -> str:
    """One-line per-ticker context across all funds that had a proportional rebalance."""
    tk = str(ticker or "").strip().upper()
    parts: list[str] = []
    for info in (rebalance or {}).values():
        role = rebalance_role(rebalance, info.get("etf", ""), tk)
        if not role:
            continue
        if role["role"] == "component":
            parts.append(f"{info['etf']} 等比例{('加仓' if info['direction'] == 'BUY' else '减仓')} {float(info['ratio_pct']):+.2f}% 的一环")
        else:
            parts.append(f"{info['etf']} 例外（{float(role.get('ratio_pct') or 0):+.2f}%，组合 {float(info['ratio_pct']):+.2f}%）")
    return "；".join(parts)
