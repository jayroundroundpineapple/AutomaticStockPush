"""Render A-share evidence without promoting a disclosure or snapshot to a trade time."""

from __future__ import annotations

from collections import defaultdict
import os
import sys

from src.analyzer import SmartSignal
from src.cn_commentary import Case, choose_cases, group_cases, model_prompt, parse_analysis, render_intro
from src.cn_analyzer import CnAnalysisBundle, _fmt_cny
from src.llm_summarizer import _call_deepseek, _call_gemini


def _time_evidence(sig: SmartSignal) -> str:
    day = sig.event_date or "未披露"
    if sig.source == "CN_NOTICE":
        parts = [f"公告日期 {sig.filing_date or '未披露'}"]
        if sig.filing_at:
            parts.append("公开展示时间 " + sig.filing_at)
        return "，".join(parts)
    if sig.source == "CN_BLOCK":
        return f"买卖双方成交日 {day}（北京时间），具体时刻未披露"
    if sig.source == "CN_LHB":
        period = (getattr(sig, "evidence", None) or {}).get("period_kind")
        if period == "day" or (not period and sig.actor_tier == "cn_lhb_day"):
            return f"买入与卖出统计日 {day}（北京时间），逐笔成交时刻未披露"
        scope = "多日累计榜" if period == "multi_day" else "榜单统计"
        return f"买入与卖出均按{scope}，截至 {day}（北京时间）。逐笔买卖日及时刻未披露"
    if sig.source == "CN_HOLDER":
        direction = "买入" if sig.actor_tier == "cn_holder_buy" else "卖出"
        if sig.period_start and sig.period_start == day:
            period = f"{direction}日期 {day}"
        elif sig.period_start:
            period = f"{direction}区间 {sig.period_start} 至 {day}"
        else:
            period = f"{direction}区间截至 {day}，起始日未披露"
        return f"{period}，逐笔成交时刻未披露。公告日期 {sig.filing_date or '未披露'}"
    return f"事项日期 {day}，披露日期 {sig.filing_date or '未披露'}"


def _format_cn_card(sig: SmartSignal) -> list[str]:
    link = f" [查看原始记录]({sig.sec_url})" if sig.sec_url else ""
    return [
        f"- **{sig.ticker} {sig.company}｜{sig.action_label}**",
        f"  - {_time_evidence(sig)}",
        f"  - {sig.actor}。{sig.summary}{link}",
    ]


def _unique(signals: list[SmartSignal]) -> list[SmartSignal]:
    out = {}
    for sig in signals:
        key = sig.source_id or (sig.source, sig.ticker, sig.event_date, sig.filing_date, sig.actor, sig.summary)
        out.setdefault(key, sig)
    return list(out.values())


def _timeline(records: list[SmartSignal]) -> list[SmartSignal]:
    groups: dict[str, list[SmartSignal]] = defaultdict(list)
    for sig in _unique(records):
        groups[sig.ticker].append(sig)
    ordered = []
    for rows in sorted(groups.values(), key=lambda group: max(s.score for s in group), reverse=True):
        ordered.extend(sorted(rows, key=lambda s: (s.event_date or s.filing_at[:10] or s.filing_date,
                                                   s.source, s.value_usd, s.source_id), reverse=True))
    return ordered


def cn_fast_candidates(bundle: CnAnalysisBundle, min_score: int = 85) -> list[SmartSignal]:
    pool = _unique(bundle.watchlist_signals + bundle.non_watchlist_consensus + bundle.risk_signals + bundle.opportunity_signals)
    return sorted((s for s in pool if s.score >= (70 if s.is_watchlist else min_score)),
                  key=lambda s: (s.score, s.value_usd), reverse=True)


def render_cn_fast_alert_markdown(bundle: CnAnalysisBundle, min_score: int = 85) -> str:
    lines = ["# A股聪明钱极速快讯", f"扫描完成 {bundle.generated_at}", ""]
    candidates = cn_fast_candidates(bundle, min_score)
    for sig in candidates[:8]:
        lines.extend(_format_cn_card(sig))
    if not candidates:
        lines.append("本轮没有达到提醒条件的记录。")
    return "\n".join(lines)


def _daily_evidence(bundle, watch, market):
    lines = ["## 逐项证据", "", "### 我的关注"]
    for sig in watch:
        lines.extend(_format_cn_card(sig))
    if not watch:
        lines.append("本次成功读取的记录中，自选暂无新增入选事项。")
    lines += ["", "## 市场重要变化"]
    # Keep a compact front page and all original evidence in the full archive.
    top = set()
    for category in ("风险", "其他"):
        candidates = sorted((s for s in market if ("风险" if s.signal_type == "RISK" else "其他") == category),
                            key=lambda s: (s.score, s.event_date or s.filing_date, s.value_usd), reverse=True)
        for sig in candidates[:3]:
            top.add(id(sig))
    for sig in (s for s in market if id(s) in top):
        lines.extend(_format_cn_card(sig))
    if not market:
        lines.append("本次成功读取的记录中，暂无新增入选事项。")
    if bundle.etf_flows:
        lines += ["", "## ETF 行情与份额变化"]
        for flow in bundle.etf_flows:
            price = f"¥{flow.price:.3f}" if flow.price is not None else "价格未知"
            change = f"{flow.change_pct:+.2f}%" if flow.change_pct is not None else "涨跌未知"
            turnover = _fmt_cny(flow.turnover_cny)
            if flow.est_flow_cny is None:
                amount = "缺少可比份额或价格，净申赎金额待比较"
            elif flow.est_flow_cny == 0:
                amount = "两期份额相同，估算净申赎为零"
            else:
                kind = "净申购" if flow.est_flow_cny > 0 else "净赎回"
                amount = f"估算{kind} {_fmt_cny(abs(flow.est_flow_cny))}"
            dates = f"{flow.start_date} 至 {flow.end_date}" if flow.start_date and flow.end_date else "区间未知"
            lines.append(f"- **{flow.code} {flow.name}**｜{flow.provider}行情 {flow.quote_at or flow.date or '日期未披露'} · {price}（{change}） · 成交 {turnover}。份额快照 {dates}，{amount}。")
        lines.append("估算采用两期行情快照的份额差乘期末价格。来源未给出基金公司份额披露时刻及逐笔申赎时间。")
    if bundle.coverage:
        lines += ["", "## 采集覆盖"]
        names = {"RPT_ORGANIZATION_TRADE_DETAILS": "龙虎榜", "RPT_DATA_BLOCKTRADE": "大宗交易", "RPT_SHARE_HOLDER_INCREASE": "股东变动"}
        lines.extend(f"- {names.get(name, name)}：{status}" for name, status in bundle.coverage.items())
    invalid = bundle.stats.get("block_unverified", 0)
    if invalid:
        lines.append(f"- 有 {invalid} 条大宗交易金额或折溢价待核实，未参与阈值筛选。")
    filtered_cross = bundle.stats.get("block_inst_cross_filtered", 0)
    if filtered_cross:
        lines.append(f"- 已自动过滤 {filtered_cross} 笔机构对机构平价对倒大宗交易（中性换手噪音）。")
    remaining = [s for s in market if id(s) not in top]
    if remaining:
        lines += ["", f"## 其余市场记录（{len(remaining)} 项）"]
        for sig in remaining:
            lines.extend(_format_cn_card(sig))
    return "\n".join(lines)


def _write_intro(cases: list[Case], enable_llm: bool, gemini_key=None, deepseek_key=None) -> tuple[str, str]:
    if not cases or not enable_llm:
        return render_intro(cases, {}), "template"
    prompt = model_prompt(cases)
    for engine, key, fn in (
        ("gemini", gemini_key if gemini_key is not None else os.getenv("GEMINI_API_KEY"), _call_gemini),
        ("deepseek", deepseek_key if deepseek_key is not None else os.getenv("DEEPSEEK_API_KEY"), _call_deepseek),
    ):
        if not key or not key.strip():
            continue
        try:
            notes = parse_analysis(fn(prompt, key), cases)
        except Exception as exc:
            print(f"[CN-AI] {engine} commentary unavailable: {type(exc).__name__}", file=sys.stderr)
            continue
        intro = render_intro(cases, notes, {"gemini": "Gemini", "deepseek": "DeepSeek"}[engine])
        print(f"[CN-AI] provider={engine} validated_cards={len(notes)}")
        return intro, engine
    return render_intro(cases, {}), "template"


def compact_cn_intraday(signals: list[SmartSignal], *, enable_llm: bool = True) -> tuple[str, str]:
    records = _timeline(signals)
    intro, engine = _write_intro(group_cases(records)[:3], enable_llm)
    details = "\n".join(line for sig in records for line in _format_cn_card(sig))
    return intro + "\n\n## 逐项证据\n\n" + details, engine


def summarize_cn_with_fallback(
    bundle: CnAnalysisBundle, mode: str = "daily", gemini_key: str | None = None,
    deepseek_key: str | None = None, enable_llm: bool = True,
) -> tuple[str, str]:
    if mode == "intraday":
        return compact_cn_intraday(cn_fast_candidates(bundle), enable_llm=enable_llm)
    watch = _timeline(bundle.watchlist_signals)
    market = _timeline([s for s in bundle.risk_signals + bundle.non_watchlist_consensus + bundle.opportunity_signals
                        + bundle.market_news if not s.is_watchlist])
    cases = choose_cases(watch + market, bundle)
    intro, engine = _write_intro(cases, enable_llm, gemini_key, deepseek_key)
    heading = f"# A股聪明钱每日汇总晚报\n自选 {len(watch)} 项 · 市场 {len(market)} 项 · 扫描完成 {bundle.generated_at}"
    return "\n\n".join([heading, intro, _daily_evidence(bundle, watch, market)]), engine


def render_cn_fallback_markdown(bundle: CnAnalysisBundle, mode: str = "daily", engine_tag: str = "") -> str:
    if mode == "intraday":
        return render_cn_fast_alert_markdown(bundle)
    return summarize_cn_with_fallback(bundle, mode=mode, enable_llm=False)[0]
