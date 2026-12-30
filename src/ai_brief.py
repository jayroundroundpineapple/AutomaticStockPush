"""Structured AI brief v2: fact-pack aggregation, per-section validation, and deterministic fallback."""

from __future__ import annotations

from collections import defaultdict
import json
import os
import re
from typing import Any

from src.analyzer import AnalysisBundle, SmartSignal
from src.cn_analyzer import CnAnalysisBundle
from src.etf_tracker import rebalance_ticker_summary
from src.event_time import describe_time
from src.ai_evidence import grounded, call_with_public_facts, public_text, safe_prose, scoped_claim, ticker_facts


_QUANTITY_KEY_HINTS = (
    "value",
    "usd",
    "cny",
    "flow",
    "turnover",
    "shares",
    "amount",
    "net",
    "buy",
    "sell",
)

COMPLIANCE_BANNED_RE = re.compile(
    r"(?:建议|推荐|应当|可以|适合)\s*(?:买入|加仓|建仓|抄底|重仓|满仓|卖出|清仓|止损|减仓|做空)"
    r"|目标价|止损价|止盈价|稳赚|必涨|保证收益|承诺收益|预期收益|翻倍行情|稳妥盈利"
)

_NUM_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def configured_gemini_models() -> list[str]:
    """Resolve configured Gemini model chain without wasting calls on retired aliases."""
    multi = os.getenv("GEMINI_MODELS", "").strip()
    if multi:
        parsed = [m.strip() for m in multi.split(",") if m.strip()]
        if parsed:
            return parsed
    single = os.getenv("GEMINI_MODEL", "").strip()
    if single:
        return [single, "gemini-2.5-flash"] if single != "gemini-2.5-flash" else [single]
    return ["gemini-2.5-flash", "gemini-2.5-flash-lite"]


def format_usd(val: float | None) -> str:
    """Render USD amount into concise Chinese financial units."""
    if val is None or val == 0:
        return "$0"
    av = abs(float(val))
    sign = "-" if val < 0 else ""
    if av >= 1e8:
        return f"{sign}${av / 1e8:.2f}亿"
    if av >= 1e6:
        return f"{sign}${av / 1e4:.0f}万"
    if av >= 1e4:
        return f"{sign}${av / 1e4:.1f}万"
    return f"{sign}${av:,.0f}"


def format_cny(val: float | None) -> str:
    """Render CNY amount into concise Chinese financial units."""
    if val is None or val == 0:
        return "0元"
    av = abs(float(val))
    sign = "-" if val < 0 else ""
    if av >= 1e8:
        return f"{sign}{av / 1e8:.2f}亿元"
    if av >= 1e6:
        return f"{sign}{av / 1e4:.0f}万元"
    if av >= 1e4:
        return f"{sign}{av / 1e4:.1f}万元"
    return f"{sign}{av:,.0f}元"


def _signal_time_fields(sig: SmartSignal, *, is_cn: bool) -> dict[str, str]:
    """Return honest day/range and optional hour-level disclosure timestamps."""
    day = sig.event_date or sig.filing_date or "未披露"
    if sig.period_start and sig.event_date and sig.period_start != sig.event_date:
        trade_period = f"{sig.period_start} 至 {sig.event_date}"
    else:
        trade_period = day
    disclosure = sig.filing_at or sig.filing_date or ""
    if is_cn:
        if sig.source in {"CN_NOTICE", "CN_STAKE"}:
            t_txt = f"公告日 {sig.filing_date or day}" + (f"（披露 {sig.filing_at}）" if sig.filing_at else "")
        elif sig.source == "CN_HOLDER" and sig.filing_at:
            t_txt = f"交易 {trade_period}（具体成交时刻未披露；数据披露 {sig.filing_at}）"
        else:
            t_txt = f"交易 {trade_period}（具体时刻未披露）"
    else:
        t_txt = describe_time(sig)
    return {
        "date": day,
        "trade_period": trade_period,
        "disclosure_time": disclosure,
        "time_text": t_txt,
    }


def _strip_md(text: str) -> str:
    cleaned = _MD_LINK_RE.sub(r"\1", str(text or ""))
    return re.sub(r"[`*]+", "", cleaned).strip()


def _norm_num_variants(raw: str) -> set[str]:
    plain = raw.replace(",", "").strip()
    if not plain:
        return set()
    out = {plain}
    if "." in plain:
        stripped = plain.rstrip("0").rstrip(".")
        if stripped:
            out.add(stripped)
        # Include 0-padded leading form equivalence via canonical numeric string
        try:
            out.add(f"{float(plain):g}")
        except ValueError:
            pass
    else:
        stripped = plain.lstrip("0") or "0"
        out.add(stripped)
    return out


def extract_numbers(text: str) -> list[str]:
    """Return all numeric substrings in text (preserving commas/decimals)."""
    return _NUM_RE.findall(str(text or ""))


def _expand_scaled_number(val: float) -> set[str]:
    out: set[str] = set()
    av = abs(float(val))
    if av == 0:
        return {"0"}
    out.update(_norm_num_variants(f"{av:g}"))
    if float(av).is_integer():
        out.add(str(int(round(av))))
    for scale in (1e4, 1e6, 1e8):
        scaled = av / scale
        if scaled < 0.01:
            continue
        for fmt in (f"{scaled:.2f}", f"{scaled:.1f}"):
            out.update(_norm_num_variants(fmt))
        if scaled >= 1:
            out.add(str(int(round(scaled))))
    return out


def json_allowed_numbers(payload: Any, _parent_key: str = "") -> set[str]:
    """Collect allowed numeric tokens from a JSON structure including 万/百万/亿 unit conversions."""
    allowed: set[str] = set()
    if isinstance(payload, dict):
        for k, v in payload.items():
            allowed.update(json_allowed_numbers(v, str(k).lower()))
        return allowed
    if isinstance(payload, (list, tuple)):
        for item in payload:
            allowed.update(json_allowed_numbers(item, _parent_key))
        return allowed
    if isinstance(payload, bool):
        return allowed
    if isinstance(payload, (int, float)):
        allowed.update(_norm_num_variants(str(payload)))
        is_qty = any(hint in _parent_key for hint in _QUANTITY_KEY_HINTS)
        if is_qty:
            allowed.update(_expand_scaled_number(float(payload)))
        return allowed
    for token in extract_numbers(str(payload or "")):
        allowed.update(_norm_num_variants(token))
    return allowed


def json_allowed_times(payload: Any) -> set[str]:
    """Collect explicit HH:MM[:SS] timestamps (and HH:MM prefixes) present in payload text."""
    out: set[str] = set()
    for token in _TIME_RE.findall(json.dumps(payload, ensure_ascii=False)):
        out.add(token)
        parts = token.split(":")
        if len(parts) == 3:
            out.add(f"{parts[0]}:{parts[1]}")
    return out


def has_compliance_violation(text: str) -> bool:
    """Return True if text contains banned buy/sell imperatives or return guarantees."""
    return bool(COMPLIANCE_BANNED_RE.search(str(text or "")))


def validate_ai_text(
    text: str,
    allowed_numbers: set[str],
    allowed_times: set[str] | None = None,
    *,
    max_len: int = 240,
) -> bool:
    """Validate single AI prose/bullet string against compliance rules, times, and numeric whitelist."""
    clean = str(text or "").strip()
    if not clean or len(clean) > max_len:
        return False
    if not safe_prose(clean) or has_compliance_violation(clean):
        return False
    for tm in _TIME_RE.findall(clean):
        if not allowed_times or tm not in allowed_times:
            return False
    for tok in extract_numbers(clean):
        variants = _norm_num_variants(tok)
        if not (variants & allowed_numbers):
            return False
    return True


def validate_ai_bullets(
    bullets: list[str],
    allowed_numbers: set[str],
    allowed_times: set[str] | None = None,
    *,
    max_len: int = 160,
) -> list[str]:
    """Filter a list of AI bullets, keeping only those passing compliance & numeric checks."""
    valid: list[str] = []
    for item in bullets:
        line = str(item or "").strip()
        if line and validate_ai_text(line, allowed_numbers, allowed_times, max_len=max_len):
            valid.append(line)
    return valid


def _dedup_us_signals(bundle: AnalysisBundle) -> list[SmartSignal]:
    seen: dict[tuple[Any, ...], SmartSignal] = {}
    for sig in (
        bundle.watchlist_signals
        + bundle.non_watchlist_consensus
        + bundle.risk_signals
        + bundle.opportunity_signals
        + bundle.elite_13f_alerts
    ):
        key = (
            sig.source_id
            or (sig.source, sig.ticker, sig.event_date, sig.filing_date, sig.actor, sig.action_label)
        )
        seen.setdefault(key, sig)
    return list(seen.values())


def _dedup_cn_signals(bundle: CnAnalysisBundle) -> list[SmartSignal]:
    seen: dict[Any, SmartSignal] = {}
    for sig in (
        bundle.watchlist_signals
        + bundle.non_watchlist_consensus
        + bundle.risk_signals
        + bundle.opportunity_signals
        + bundle.market_news
    ):
        key = sig.source_id or (sig.source, sig.ticker, sig.event_date, sig.filing_date, sig.actor, sig.summary)
        seen.setdefault(key, sig)
    return list(seen.values())


def build_us_fact_pack(bundle: AnalysisBundle, *, max_tickers: int = 15) -> dict[str, Any]:
    """Aggregate US SmartSignals, ARK trades, 13F spotlights, and macro snapshots into structured JSON."""
    signals = _dedup_us_signals(bundle)
    by_ticker: dict[str, list[SmartSignal]] = defaultdict(list)
    for sig in signals:
        tk = (sig.ticker or "").strip().upper()
        if tk and tk not in {"VIX", "PCR", "MACRO"}:
            by_ticker[tk].append(sig)

    rebalance = getattr(bundle, "etf_rebalance", {}) or {}
    ticker_packs: list[dict[str, Any]] = []
    for tk, rows in by_ticker.items():
        rows.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
        is_watch = any(s.is_watchlist for s in rows)
        max_score = max(s.score for s in rows)
        total_val = sum(max(0.0, float(s.value_usd or 0.0)) for s in rows)
        buy_n = sum(1 for s in rows if s.signal_type in {"OPPORTUNITY", "CONSENSUS"})
        sell_n = sum(1 for s in rows if s.signal_type == "RISK")
        event_n = len(rows) - buy_n - sell_n
        sources = sorted({s.source for s in rows if s.source})
        events = [
            {
                "source": s.source,
                "action": s.action_label or s.signal_type,
                "actor": s.actor[:50],
                **_signal_time_fields(s, is_cn=False),
                "value_usd": round(float(s.value_usd or 0.0)),
                "value_text": format_usd(s.value_usd) if s.value_usd else "",
                "summary": _strip_md(s.summary)[:140],
            }
            for s in rows[:5]
        ]
        ticker_packs.append(
            {
                "ticker": tk,
                "company": rows[0].company[:40],
                "is_watchlist": is_watch,
                "max_score": max_score,
                "event_count": len(rows),
                "buy_count": buy_n,
                "sell_count": sell_n,
                "other_count": event_n,
                "sources": sources,
                "total_value_usd": round(total_val),
                "total_value_text": format_usd(total_val) if total_val else "",
                "ark_rebalance": rebalance_ticker_summary(rebalance, tk),
                "events": events,
            }
        )

    ticker_packs.sort(
        key=lambda item: (item["is_watchlist"], item["max_score"], item["total_value_usd"]),
        reverse=True,
    )
    ticker_packs = ticker_packs[:max_tickers]

    ark_grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for tr in bundle.ark_trades or []:
        tk = str(tr.get("ticker") or "").strip().upper()
        direction = {"buy": "买入", "sell": "卖出"}.get(str(tr.get("direction") or "").lower(), str(tr.get("direction") or ""))
        dt = str(tr.get("date") or "未披露")
        if not tk or not direction:
            continue
        key = (tk, direction, dt)
        slot = ark_grouped.setdefault(
            key,
            {"ticker": tk, "direction": direction, "date": dt, "etfs": [], "shares": 0.0},
        )
        etf = str(tr.get("etf") or "").strip().upper()
        if etf and etf not in slot["etfs"]:
            slot["etfs"].append(etf)
        slot["shares"] += float(tr.get("shares") or 0.0)
    ark_summary = [
        {
            "ticker": v["ticker"],
            "direction": v["direction"],
            "date": v["date"],
            "etf_count": len(v["etfs"]),
            "etfs": v["etfs"],
            "shares": round(v["shares"]),
            "rebalance": rebalance_ticker_summary(rebalance, v["ticker"]),
        }
        for v in sorted(ark_grouped.values(), key=lambda x: (x["date"], len(x["etfs"]), x["shares"]), reverse=True)[:10]
    ]

    macro_events = [
        {"title": str(ev.get("title") or ev.get("name") or "")[:60], "date": str(ev.get("date") or "")}
        for ev in (bundle.upcoming_events or [])[:5]
        if ev.get("title") or ev.get("name")
    ]
    spotlights = [
        {
            "ticker": str(sp.get("ticker") or ""),
            "buyers": sp.get("buyers", 0),
            "sellers": sp.get("sellers", 0),
            "summary": str(sp.get("summary") or "")[:120],
        }
        for sp in (bundle.spotlight_profiles or [])[:6]
        if sp.get("ticker")
    ]

    vix = {
        k: bundle.vix_snapshot.get(k)
        for k in ("close", "day_change_pct", "regime", "date")
        if bundle.vix_snapshot.get(k) is not None
    }
    pcr = {
        k: bundle.options_sentiment.get(k)
        for k in ("pcr", "regime", "date")
        if bundle.options_sentiment.get(k) is not None
    }

    return {
        "market": "US",
        "window": bundle.lookback_window or bundle.generated_at[:10],
        "counts": {
            "total_signals": len(signals),
            "watchlist_tickers": sum(1 for t in ticker_packs if t["is_watchlist"]),
            "risk_signals": len(bundle.risk_signals),
            "consensus_signals": len(bundle.non_watchlist_consensus),
            "ark_trade_groups": len(ark_summary),
        },
        "macro": {"vix": vix, "pcr": pcr, "upcoming": macro_events},
        "tickers": ticker_packs,
        "ark_summary": ark_summary,
        "rebalance_notes": _rebalance_notes(rebalance),
        "spotlight_13f": spotlights,
    }


def _rebalance_notes(rebalance: dict[str, Any]) -> list[str]:
    """Summarize proportional-rebalance detections so the AI brief does not misread them as stock calls."""
    notes: list[str] = []
    for info in (rebalance or {}).values():
        label = str(info.get("label") or "").strip()
        if not label:
            continue
        exceptions = []
        for ex in (info.get("exceptions") or [])[:4]:
            ratio = float(ex.get("ratio_pct") or 0.0)
            if ex.get("direction") and ex.get("direction") != info.get("direction"):
                suffix = "反向"
            elif ex.get("multiple"):
                suffix = f"约 {float(ex['multiple']):.1f} 倍"
            else:
                suffix = ""
            exceptions.append(f"{ex.get('ticker')} {ratio:+.2f}%" + (f"（{suffix}）" if suffix else ""))
        if exceptions:
            label += "；例外：" + "、".join(exceptions)
        notes.append(label)
    return notes


def build_cn_fact_pack(bundle: CnAnalysisBundle, *, max_tickers: int = 15) -> dict[str, Any]:
    """Aggregate CN notices, LHB seats, block discounts, holder changes, and ETF flows into structured JSON."""
    signals = _dedup_cn_signals(bundle)
    by_ticker: dict[str, list[SmartSignal]] = defaultdict(list)
    for sig in signals:
        if sig.ticker:
            by_ticker[sig.ticker.strip()].append(sig)

    ticker_packs: list[dict[str, Any]] = []
    for tk, rows in by_ticker.items():
        rows.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
        is_watch = any(s.is_watchlist for s in rows)
        max_score = max(s.score for s in rows)
        total_val = sum(max(0.0, float(s.value_usd or 0.0)) for s in rows)
        buy_n = sum(1 for s in rows if s.signal_type in {"OPPORTUNITY", "CONSENSUS"})
        risk_n = sum(1 for s in rows if s.signal_type == "RISK")
        sources = sorted({s.source for s in rows if s.source})
        events = [
            {
                "source": s.source,
                "action": s.action_label or s.signal_type,
                "actor": s.actor[:50],
                **_signal_time_fields(s, is_cn=True),
                "value_cny": round(float(s.value_usd or 0.0)),
                "value_text": format_cny(s.value_usd) if s.value_usd else "",
                "summary": _strip_md(s.summary)[:150],
            }
            for s in rows[:5]
        ]
        ticker_packs.append(
            {
                "ticker": tk,
                "company": rows[0].company[:30],
                "is_watchlist": is_watch,
                "max_score": max_score,
                "event_count": len(rows),
                "buy_count": buy_n,
                "risk_count": risk_n,
                "sources": sources,
                "total_value_cny": round(total_val),
                "total_value_text": format_cny(total_val) if total_val else "",
                "events": events,
            }
        )

    ticker_packs.sort(
        key=lambda item: (item["is_watchlist"], item["max_score"], item["total_value_cny"]),
        reverse=True,
    )
    ticker_packs = ticker_packs[:max_tickers]

    etfs = []
    net_etf_flow = 0.0
    for ef in bundle.etf_flows or []:
        flow_val = float(ef.est_flow_cny or 0.0)
        net_etf_flow += flow_val
        etfs.append(
            {
                "code": ef.code,
                "name": ef.name,
                "role": ef.role,
                "date": ef.date,
                "change_pct": round(float(ef.change_pct or 0.0), 2) if ef.change_pct is not None else None,
                "est_flow_cny": round(flow_val) if ef.est_flow_cny is not None else None,
                "est_flow_text": format_cny(ef.est_flow_cny) if ef.est_flow_cny is not None else "",
            }
        )

    return {
        "market": "CN",
        "window": bundle.lookback_window or bundle.generated_at[:10],
        "counts": {
            "total_signals": len(signals),
            "watchlist_tickers": sum(1 for t in ticker_packs if t["is_watchlist"]),
            "risk_signals": len(bundle.risk_signals),
            "opportunity_signals": len(bundle.opportunity_signals),
            "consensus_signals": len(bundle.non_watchlist_consensus),
        },
        "etf_net_flow_cny": round(net_etf_flow),
        "etf_net_flow_text": format_cny(net_etf_flow) if etfs else "",
        "etf_flows": etfs[:8],
        "tickers": ticker_packs,
    }


def build_rule_sections(fact_pack: dict[str, Any]) -> dict[str, Any]:
    """Generate deterministic 3-section fallback matching AI brief schema cleanly."""
    tickers = fact_pack.get("tickers", [])
    counts = fact_pack.get("counts", {})
    is_cn = fact_pack.get("market") == "CN"

    if not tickers:
        ark = fact_pack.get("ark_summary", [])
        if ark:
            top = ark[0]
            theme = f"本期主要追踪到 ARK 等主动基金针对 {top['ticker']} 等标的调仓 {len(ark)} 组。"
            cross = [f"{a['ticker']}：{', '.join(a['etfs'])} {a['direction']} {a['shares']:,} 股（{a['date']}）" for a in ark[:3]]
        else:
            theme = "本期常规扫描完成，自选与大资金披露暂无新增高权重异动。"
            cross = []
        return {"market_theme": theme, "cross_signals": cross, "watchlist_briefs": []}

    top_t = tickers[0]
    val_txt = top_t.get("total_value_text") or ""
    risk_n = int(counts.get("risk_signals", 0))
    if is_cn:
        opp_n = int(counts.get("opportunity_signals", 0))
        theme = f"本期共收录 {counts.get('total_signals', len(tickers))} 项 A 股有效披露（偏多 {opp_n} / 风险 {risk_n}），焦点集中于 {top_t['ticker']} {top_t['company']}"
    else:
        cons_n = int(counts.get("consensus_signals", 0))
        theme = f"本期共核实 {counts.get('total_signals', len(tickers))} 项美股监管与机构披露（共识 {cons_n} / 风险 {risk_n}），{top_t['ticker']} 动向权重最高"
    if val_txt:
        theme += f"（涉及 {val_txt}）。"
    else:
        theme += "。"

    cross: list[str] = []
    for t in tickers:
        if t["event_count"] >= 2 or len(t["sources"]) >= 2 or "CLUSTER_BUY" in t["sources"] or "CLUSTER_SELL" in t["sources"]:
            src_txt = "+".join(t["sources"][:3])
            amt = f"，涉及 {t['total_value_text']}" if t.get("total_value_text") else ""
            ev0 = (t.get("events") or [{}])[0]
            tm = ev0.get("trade_period") or ev0.get("date") or ""
            tm_txt = f"（{tm}）" if tm else ""
            cross.append(f"{t['ticker']}（{t['company']}）出现 {t['event_count']} 项信号（{src_txt}）{tm_txt}{amt}")
    if not cross:
        for t in tickers[:3]:
            ev = (t.get("events") or [{}])[0]
            tm = ev.get("time_text") or ev.get("date") or ""
            cross.append(f"{t['ticker']}：{ev.get('action', '')}（{tm}）")

    briefs = []
    watch_first = [t for t in tickers if t.get("is_watchlist")] or tickers[:3]
    for t in watch_first[:6]:
        ev = (t.get("events") or [{}])[0]
        parts = [f"{ev.get('action', '')}"]
        if ev.get("time_text"):
            parts.append(str(ev["time_text"]))
        elif ev.get("date"):
            parts.append(f"日期 {ev['date']}")
        if t.get("total_value_text"):
            parts.append(f"涉及 {t['total_value_text']}")
        if t["buy_count"] and (t.get("sell_count") or t.get("risk_count")):
            parts.append("多空信号并存，需跟踪后续披露")
        if t.get("ark_rebalance"):
            parts.append(str(t["ark_rebalance"]))
        briefs.append({"ticker": t["ticker"], "summary": "，".join(p for p in parts if p)})

    rebalance_notes = fact_pack.get("rebalance_notes") or []
    if rebalance_notes:
        cross = [f"组合调仓识别：{'；'.join(str(n) for n in rebalance_notes[:2])}"] + cross
    return {
        "market_theme": theme,
        "cross_signals": cross[:4],
        "watchlist_briefs": briefs,
    }


def build_brief_prompt(fact_pack: dict[str, Any], guidance: str = "") -> str:
    """Build structured JSON summarization prompt honoring env guidance and strict factual constraints."""
    market = fact_pack.get("market", "US")
    default_guidance = (
        "你是专业买方投研信息整理编辑。基于下面已核实的 A 股公告/资金/席位聚合 JSON 事实包，撰写当日买方速览。"
        if market == "CN"
        else "你是专业买方投研信息整理编辑。基于下面已核实的美股 SEC 披露/内部人集群/ETF 聚合 JSON 事实包，撰写当日买方速览。"
    )
    lead = public_text(guidance.strip()) or default_guidance
    return (
        lead
        + "\n请严格输出一个 JSON 对象，不要包含 Markdown 代码块或多余解释，格式如下：\n"
        + '{"market_theme": "一句话市场资金与披露主线（不超过90字）", '
        + '"cross_signals": ["跨标的/多维信号共振要点（不超过80字）"], '
        + '"watchlist_briefs": [{"ticker": "标的代码", "summary": "自选或高权重标的披露归纳与时间/金额要点（不超过95字）"}]}\n'
        + "硬性约束：\n"
        + "1) 只依据下方 JSON 事实，必须在要点或归纳中写明增持/减持/成交的具体日期（或日期区间）；若 `disclosure_time`/`time_text` 含精确到小时分钟的披露/受理时刻可一并注明，未披露小时分钟时只写到某一天，严禁编造几点几分或未出现的金额/比例；\n"
        + "2) 允许将 JSON 中的美元/人民币整数金额换算为万美元/亿美元/万元/亿元（保留最多两位小数）；\n"
        + "3) 不得出现买入/卖出指令、目标价、止损价或收益承诺，多空分歧标的可提示「多空信号并存、需跟踪后续披露」；\n"
        + "4) watchlist_briefs 的 ticker 必须原样取自下方 JSON 的 tickers/ark_summary/etf_flows；\n"
        + "5) 若 rebalance_notes 或某标的的 ark_rebalance 显示某基金为「全组合约 X% 等比例加仓/减仓」，必须把相关个股写成「该基金全组合等比例调仓的一部分」，严禁解读为对该标的的定向看多/看空；只有被标注为「例外」的标的才可单独描述为该基金的差异化动作（并写明偏离幅度或倍数）。\n\n"
        + public_text(json.dumps(fact_pack, ensure_ascii=False))
    )


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def validate_brief_sections(
    raw_text: str,
    fact_pack: dict[str, Any],
    rule_sections: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, bool]]:
    """Validate structured AI JSON per section independently; bad sections fall back to rules."""
    parsed = _extract_json_object(raw_text)
    if parsed is None:
        return None, {"market_theme": False, "cross_signals": False, "watchlist_briefs": False}

    # Ensure structured brief keys exist so legacy/unrelated JSON objects don't accidentally match
    if not any(k in parsed for k in ("market_theme", "cross_signals", "watchlist_briefs")):
        return None, {"market_theme": False, "cross_signals": False, "watchlist_briefs": False}

    fallback = rule_sections if rule_sections is not None else build_rule_sections(fact_pack)
    allowed_nums = json_allowed_numbers(fact_pack)
    allowed_times = json_allowed_times(fact_pack)
    known_tickers = (
        {str(t.get("ticker") or "").upper() for t in fact_pack.get("tickers", [])}
        | {str(t.get("ticker") or "").upper() for t in fact_pack.get("ark_summary", [])}
        | {str(e.get("code") or "").upper() for e in fact_pack.get("etf_flows", [])}
    ) - {""}

    used_ai = {"market_theme": False, "cross_signals": False, "watchlist_briefs": False}
    result: dict[str, Any] = {}

    theme_raw = str(parsed.get("market_theme") or "").strip()
    if theme_raw and validate_ai_text(theme_raw, allowed_nums, allowed_times, max_len=140) and scoped_claim(theme_raw, fact_pack):
        result["market_theme"] = theme_raw
        used_ai["market_theme"] = True
    else:
        result["market_theme"] = fallback["market_theme"]

    raw_cross = parsed.get("cross_signals")
    valid_cross = (
        [x for x in validate_ai_bullets([str(x) for x in raw_cross], allowed_nums, allowed_times, max_len=130)
         if scoped_claim(x, fact_pack)][:4]
        if isinstance(raw_cross, list)
        else []
    )
    if valid_cross:
        result["cross_signals"] = valid_cross
        used_ai["cross_signals"] = True
    else:
        result["cross_signals"] = fallback["cross_signals"]

    raw_briefs = parsed.get("watchlist_briefs")
    valid_briefs: list[dict[str, str]] = []
    if isinstance(raw_briefs, list):
        for entry in raw_briefs:
            if not isinstance(entry, dict):
                continue
            tk = str(entry.get("ticker") or "").strip()
            sm = str(entry.get("summary") or "").strip()
            if not tk or not sm:
                continue
            if tk.upper() not in known_tickers:
                continue
            facts = ticker_facts(fact_pack, tk)
            if (validate_ai_text(sm, json_allowed_numbers(facts), json_allowed_times(facts), max_len=150)
                    and grounded(sm, facts) and scoped_claim(sm, fact_pack)):
                valid_briefs.append({"ticker": tk, "summary": sm})
            if len(valid_briefs) >= 8:
                break
    if valid_briefs:
        result["watchlist_briefs"] = valid_briefs
        used_ai["watchlist_briefs"] = True
    else:
        result["watchlist_briefs"] = fallback["watchlist_briefs"]

    if not any(used_ai.values()):
        return None, used_ai
    names = {"market_theme": "本窗口主线", "cross_signals": "信号交叉", "watchlist_briefs": "标的归纳"}
    missing = [name for key, name in names.items() if not used_ai[key]]
    if missing:
        result["_fallback_note"] = "以下部分沿用规则数据：" + "、".join(missing) + "。"
    return result, used_ai


def generate_structured_brief_sections(
    fact_pack: dict[str, Any],
    *,
    enable_llm: bool = True,
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    guidance: str = "",
    call_gemini: Any = None,
    call_deepseek: Any = None,
) -> tuple[dict[str, Any], str]:
    """Generate validated 3-section brief dict + normalized v1 engine (`Gemini`/`DeepSeek`/`规则`)."""
    rule_sections = build_rule_sections(fact_pack)
    if not enable_llm or not fact_pack.get("tickers"):
        return rule_sections, "规则"

    from src.llm_summarizer import _call_deepseek, _call_gemini

    g_key = (gemini_key if gemini_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
    d_key = (deepseek_key if deepseek_key is not None else os.getenv("DEEPSEEK_API_KEY", "")).strip()
    fn_g = call_gemini or _call_gemini
    fn_d = call_deepseek or _call_deepseek
    prompt = build_brief_prompt(fact_pack, guidance=guidance)

    for eng_name, key_str, fn in (("Gemini", g_key, fn_g), ("DeepSeek", d_key, fn_d)):
        if not key_str:
            continue
        try:
            sections, _ = validate_brief_sections(call_with_public_facts(fn, prompt, key_str), fact_pack, rule_sections)
            if sections is not None:
                return sections, eng_name
        except Exception:  # noqa: BLE001
            continue
    return rule_sections, "规则"


def render_brief_markdown(
    sections: dict[str, Any],
    *,
    engine_label: str,
    title: str = "## 🧭 买方 AI 结构化速览",
    disclaimer: str = "",
) -> str:
    """Format validated 3-section brief into concise Markdown."""
    from src.v1_format import UNIFIED_DISCLAIMER

    disc = disclaimer or UNIFIED_DISCLAIMER
    lines = [f"{title}（{engine_label}）", ""]
    theme = str(sections.get("market_theme") or "").strip()
    if theme:
        lines.append(f"**本窗口主线**：{theme}")
        lines.append("")
    cross = [str(x).strip() for x in (sections.get("cross_signals") or []) if str(x).strip()]
    if cross:
        lines.append("**关键共振与信号交叉**")
        for bullet in cross:
            lines.append(f"- {bullet}")
        lines.append("")
    briefs = sections.get("watchlist_briefs") or []
    if briefs:
        lines.append("**核心标的一句话归纳**")
        for item in briefs:
            tk = str(item.get("ticker") or "").strip()
            sm = str(item.get("summary") or "").strip()
            if tk and sm:
                lines.append(f"- **`{tk}`**：{sm}")
        lines.append("")
    if sections.get("_fallback_note"):
        lines.append(sections["_fallback_note"])
    lines.append(disc)
    return public_text("\n".join(lines))


def _norm_watch_symbol(market: str, sym: str) -> str:
    clean = str(sym or "").strip().upper()
    if market == "cn":
        m = re.search(r"(\d{6})", clean)
        return m.group(1) if m else clean
    return clean.lstrip("$")


def build_watchlist_fact_pack(
    market: str,
    matched_signals: list[SmartSignal],
) -> dict[str, Any]:
    """Aggregate matched signals per ticker for one subscriber's own watchlist."""
    is_cn = market == "cn"
    by_tk: dict[str, list[SmartSignal]] = defaultdict(list)
    for sig in matched_signals:
        tk = _norm_watch_symbol(market, sig.ticker)
        if tk:
            by_tk[tk].append(sig)

    tickers: list[dict[str, Any]] = []
    for tk, rows in sorted(by_tk.items(), key=lambda kv: -max(s.score for s in kv[1])):
        rows.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
        total_val = sum(max(0.0, float(s.value_usd or 0.0)) for s in rows)
        pos_n = sum(1 for s in rows if s.signal_type in {"OPPORTUNITY", "CONSENSUS"})
        neg_n = sum(1 for s in rows if s.signal_type == "RISK")
        tickers.append(
            {
                "ticker": tk,
                "company": rows[0].company[:32],
                "positive_count": pos_n,
                "risk_count": neg_n,
                "total_value_text": (format_cny(total_val) if is_cn else format_usd(total_val)) if total_val else "",
                "total_value_num": round(total_val),
                "events": [
                    {
                        "source": s.source,
                        "action": s.action_label or s.signal_type,
                        "actor": s.actor[:45],
                        **_signal_time_fields(s, is_cn=is_cn),
                        "value_amount": round(float(s.value_usd or 0.0)),
                        "value_text": (format_cny(s.value_usd) if is_cn else format_usd(s.value_usd)) if s.value_usd else "",
                        "summary": _strip_md(s.summary)[:120],
                    }
                    for s in rows[:4]
                ],
            }
        )
    return {"market": market.upper(), "tickers": tickers[:10]}


def _rule_watchlist_item(tk_pack: dict[str, Any]) -> tuple[str, str]:
    pos_n = int(tk_pack.get("positive_count", 0))
    neg_n = int(tk_pack.get("risk_count", 0))
    if pos_n > 0 and neg_n > 0:
        verdict = "多空分歧"
    elif neg_n > 0:
        verdict = "偏谨慎"
    elif pos_n > 0:
        verdict = "偏多"
    else:
        verdict = "中性跟踪"
    evs = tk_pack.get("events") or [{}]
    ev0 = evs[0]
    time_part = ev0.get("trade_period") or ev0.get("date") or ""
    if ev0.get("disclosure_time") and ":" in str(ev0["disclosure_time"]):
        time_part = f"{time_part}（披露 {ev0['disclosure_time']}）" if time_part else str(ev0["disclosure_time"])
    bits = [f"{ev0.get('action', '')}"]
    if time_part:
        bits.append(f"时间 {time_part}")
    if tk_pack.get("total_value_text"):
        bits.append(f"涉及 {tk_pack['total_value_text']}")
    if len(evs) > 1:
        bits.append(f"共 {len(evs)} 项披露同日汇总")
    if pos_n and neg_n:
        bits.append("买方与风险信号并存，需跟踪后续演变")
    return verdict, "，".join(b for b in bits if b)


def render_watchlist_analysis(
    items: list[dict[str, str]],
    *,
    engine_label: str = "规则定性",
) -> str:
    if not items:
        return ""
    lines = [f"**🧭 自选标的一句话定性（{engine_label}）**"]
    for it in items:
        tk = str(it.get("ticker") or "").strip()
        co = str(it.get("company") or "").strip()
        vd = str(it.get("verdict") or "跟踪").strip()
        an = str(it.get("analysis") or "").strip()
        label = f"`{tk}` {co}".strip() if co and co.upper() != tk.upper() else f"`{tk}`"
        if tk and an:
            lines.append(f"- **{label} [{vd}]**：{an}")
    return "\n".join(lines) if len(lines) > 1 else ""


def generate_watchlist_analyses(
    market: str,
    users: list[Any],
    all_signals: list[SmartSignal],
    *,
    enable_llm: bool = True,
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    call_gemini: Any = None,
    call_deepseek: Any = None,
) -> dict[int, str]:
    """Build personalized per-user watchlist analysis (AI for entitled users, cached by hit signature)."""
    from src.llm_summarizer import _call_deepseek, _call_gemini

    g_key = (gemini_key if gemini_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
    d_key = (deepseek_key if deepseek_key is not None else os.getenv("DEEPSEEK_API_KEY", "")).strip()
    fn_g = call_gemini or _call_gemini
    fn_d = call_deepseek or _call_deepseek

    out: dict[int, str] = {}
    cache_by_sig: dict[tuple[Any, ...], str] = {}
    for user in users:
        uid = getattr(user, "id", None)
        if uid is None:
            continue
        user_syms = {
            _norm_watch_symbol(market, str(w.get("symbol") or ""))
            for w in (getattr(user, "watchlists", None) or [])
            if w.get("market") == market and str(w.get("symbol") or "").strip()
        }
        if not user_syms:
            continue
        matched = [s for s in all_signals if _norm_watch_symbol(market, s.ticker) in user_syms]
        if not matched:
            continue

        pack = build_watchlist_fact_pack(market, matched)
        rule_items = []
        for tk_p in pack["tickers"]:
            vd, txt = _rule_watchlist_item(tk_p)
            rule_items.append({
                "ticker": tk_p["ticker"],
                "company": tk_p["company"],
                "verdict": vd,
                "analysis": txt,
            })

        use_ai = bool(enable_llm and getattr(user, "ai_analysis_enabled", False) and (g_key or d_key))
        sig_key = (
            use_ai,
            json.dumps(pack, ensure_ascii=False, sort_keys=True),
        )
        if sig_key in cache_by_sig:
            out[int(uid)] = cache_by_sig[sig_key]
            continue

        rendered = ""
        if use_ai:
            prompt = (
                "你是买方投研编辑。针对用户自选股命中的公开披露事实，为每只股票写一句简明中性分析（不超过95字）。\n"
                '只输出 JSON：{"items": [{"ticker": "代码", "verdict": "偏多/偏谨慎/多空分歧/中性", "analysis": "要点含日期或时段、金额与后续观察点"}]}\n'
                "约束：1) 写明发生日期或区间（如有小时分钟可注明），禁止编造数字/时刻；2) 禁止买卖建议、目标价、收益承诺。\n\n"
                + public_text(json.dumps(pack, ensure_ascii=False))
            )
            known_tks = {tk_p["ticker"].upper(): tk_p for tk_p in pack["tickers"]}
            rule_by_tk = {r["ticker"].upper(): r for r in rule_items}

            for eng_label, key_str, fn in (
                ("AI · Gemini", g_key, fn_g),
                ("AI · DeepSeek", d_key, fn_d),
            ):
                if not key_str:
                    continue
                try:
                    raw = call_with_public_facts(fn, prompt, key_str).strip()
                    parsed = _extract_json_object(raw)
                    if not parsed or not isinstance(parsed.get("items"), list):
                        continue
                    ai_by_tk: dict[str, dict[str, str]] = {}
                    any_ai = False
                    for entry in parsed["items"]:
                        if not isinstance(entry, dict):
                            continue
                        tk_u = str(entry.get("ticker") or "").strip().upper()
                        an = str(entry.get("analysis") or "").strip()
                        vd = str(entry.get("verdict") or "").strip()
                        if tk_u not in known_tks or not an:
                            continue
                        if vd not in {rule_by_tk[tk_u]["verdict"], "中性", "中性跟踪"}:
                            vd = rule_by_tk[tk_u]["verdict"]
                        facts = known_tks[tk_u]
                        if (validate_ai_text(an, json_allowed_numbers(facts), json_allowed_times(facts), max_len=140)
                                and grounded(an, facts) and scoped_claim(an, pack)):
                            ai_by_tk[tk_u] = {
                                "ticker": known_tks[tk_u]["ticker"],
                                "company": known_tks[tk_u]["company"],
                                "verdict": vd,
                                "analysis": an,
                            }
                            any_ai = True
                    if any_ai:
                        final_items = [ai_by_tk.get(r["ticker"].upper(), r) for r in rule_items]
                        rendered = render_watchlist_analysis(final_items, engine_label=eng_label)
                        break
                except Exception:  # noqa: BLE001
                    continue

        if not rendered:
            rendered = render_watchlist_analysis(rule_items, engine_label="买方定性")
        rendered = public_text(rendered)
        cache_by_sig[sig_key] = rendered
        out[int(uid)] = rendered
    return out

