"""Render A-share evidence without promoting a disclosure or snapshot to a trade time."""

from __future__ import annotations

from collections import defaultdict
import os
import sys
from typing import Any

from src.ai_brief import (
    build_brief_prompt,
    build_cn_fact_pack,
    build_rule_sections,
    generate_structured_brief_sections,
    json_allowed_numbers,
    json_allowed_times,
    render_brief_markdown,
    validate_ai_bullets,
    validate_brief_sections,
)
from src.analyzer import SmartSignal
from src.ai_evidence import grounded, call_with_public_facts, public_text, scoped_claim
from src.cn_commentary import Case, choose_cases, group_cases, model_prompt, parse_analysis, render_intro
from src.cn_analyzer import CnAnalysisBundle, _fmt_cny
from src.llm_summarizer import _call_deepseek, _call_gemini
from src.v1_format import (
    UNIFIED_DISCLAIMER,
    engine_label_v1,
    evidence_emoji_for_source,
    format_v1_buy_side_l5,
    format_v1_header,
    format_v1_title,
    mmdd_from_iso,
    normalize_time_token,
    normalize_window,
    top_title_conclusion,
)


def _time_evidence(sig: SmartSignal) -> str:
    day = sig.event_date or "未披露"
    if sig.source in ("CN_NOTICE", "CN_STAKE"):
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
    if sig.source == "CN_EXEC_HOLDER":
        direction = "增持" if sig.actor_tier == "cn_exec_buy" else "减持"
        return f"{direction}日期 {day}（精确到日，盘中具体成交时刻未披露）"
    if sig.source == "CN_HOLDER":
        direction = "买入" if sig.actor_tier == "cn_holder_buy" else "卖出"
        if sig.period_start and sig.period_start == day:
            period = f"{direction}日期 {day}"
        elif sig.period_start:
            period = f"{direction}区间 {sig.period_start} 至 {day}"
        else:
            period = f"{direction}区间截至 {day}，起始日未披露"
        base = f"{period}，逐笔成交时刻未披露。公告日期 {sig.filing_date or '未披露'}"
        if sig.filing_at:
            return f"{base}，数据披露 {sig.filing_at}"
        return base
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
        names = {
            "RPT_ORGANIZATION_TRADE_DETAILS": "龙虎榜",
            "RPT_BILLBOARD_DAILYDETAILSBUY": "龙虎榜买五席位",
            "RPT_BILLBOARD_DAILYDETAILSSELL": "龙虎榜卖五席位",
            "RPT_DAILYBILLBOARD_DETAILSNEW": "龙虎榜个股名单",
            "RPT_DATA_BLOCKTRADE": "大宗交易",
            "RPT_SHARE_HOLDER_INCREASE": "股东变动",
            "RPT_EXECUTIVE_HOLD_DETAILS": "董监高持股变动",
        }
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
            notes = parse_analysis(call_with_public_facts(fn, prompt, key), cases)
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
    return public_text(intro + "\n\n## 逐项证据\n\n" + details), engine


_STANCE_WEIGHTS: dict[str, float] = {
    "cn_holder_buy": 2.0,
    "cn_holder_sell": -2.0,
    "cn_exec_buy": 2.0,
    "cn_exec_sell": -1.5,
    "cn_block_inst_buy": 1.5,
    "cn_block_discount": -1.5,
}


def _compact_cn_when(sig: SmartSignal, fallback_day: str = "") -> str:
    day = normalize_time_token(sig.event_date or sig.filing_date or "", fallback_date=fallback_day)
    if sig.period_start and sig.event_date and sig.period_start != sig.event_date:
        when = f"{sig.period_start} ~ {sig.event_date}"
    else:
        when = day
    if sig.filing_at:
        return f"{when}｜披露 {sig.filing_at}"
    return when


def _format_cn_v1_card(sig: SmartSignal, fallback_day: str) -> list[str]:
    link = f" · [查看原文]({sig.sec_url})" if sig.sec_url else ""
    ev_emoji = evidence_emoji_for_source(sig.source)
    when = _compact_cn_when(sig, fallback_day=fallback_day)
    return [
        f"- {ev_emoji} **{sig.ticker} {sig.company}｜{sig.action_label}**（`{when}`）",
        f"  - {sig.actor}：{sig.summary}{link}",
    ]


def _stance(signals: list[SmartSignal]) -> tuple[str, list[str]]:
    """Rule-based buy-side stance per stock: 偏多 / 偏谨慎 / 分歧·中性."""
    score = 0.0
    reasons: list[str] = []
    for sig in signals:
        weight = _STANCE_WEIGHTS.get(str(sig.actor_tier or ""), 0.0)
        if not weight:
            label = str(sig.action_label or "")
            if sig.source == "CN_LHB" and "净买入" in label:
                weight = 1.5
            elif sig.source == "CN_LHB" and "净卖出" in label:
                weight = -1.5
            elif sig.signal_type == "RISK":
                weight = -1.5
            elif sig.signal_type == "OPPORTUNITY":
                weight = 1.5
        score += weight
        if weight and sig.action_label:
            reasons.append(str(sig.action_label))
    if score >= 1.5:
        return "偏多", reasons
    if score <= -1.5:
        return "偏谨慎", reasons
    return "分歧/中性", reasons


def _deep_dive(watch: list[SmartSignal], market: list[SmartSignal]) -> str:
    """逐股证据链 + 买方定性，对应美股版的「自选池现状深度解读」。"""
    groups: dict[str, list[SmartSignal]] = {}
    for sig in watch:
        groups.setdefault(sig.ticker, []).append(sig)
    extra: dict[str, list[SmartSignal]] = {}
    if len(groups) < 2:
        # 自选证据太少时补 1-2 只全市场焦点，避免「深度解读」变成一句话
        for sig in market:
            if sig.ticker not in groups:
                extra.setdefault(sig.ticker, []).append(sig)
    lines = ["## 一、自选池现状深度解读（买方版）", ""]
    if not groups and not extra:
        lines.append("本周期自选池与全市场均无新增证据，可结合下方覆盖说明判断。")
        return "\n".join(lines)
    ordered = sorted(groups.items(), key=lambda kv: -max(s.score for s in kv[1]))
    ordered += sorted(extra.items(), key=lambda kv: -max(s.score for s in kv[1]))[: 3 - min(len(groups), 3)]
    for ticker, rows in ordered[:8]:
        rows = sorted(rows, key=lambda s: s.score, reverse=True)
        label, reasons = _stance(rows)
        name = rows[0].company or ticker
        lines.append(f"### {ticker} {name}（{len(rows)} 条证据 · 定性：**{label}**）")
        for sig in rows[:5]:
            when = _compact_cn_when(sig)
            lines.append(f"- {sig.source_label or sig.source}｜{sig.action_label}｜{when}｜{sig.actor}")
        tail = "、".join(dict.fromkeys(reasons))[:80] if reasons else "本周期只有中性信息"
        lines.append(f"> 买方视角：{tail}，综合定性 **{label}**（规则判定，非投资建议）。")
        lines.append("")
    return "\n".join(lines).rstrip()


def _top_picks(bundle: CnAnalysisBundle, kind: str, limit: int = 3) -> str:
    pool = bundle.risk_signals if kind == "risk" else bundle.opportunity_signals
    rows = sorted(_unique(pool), key=lambda s: (s.score, s.value_usd), reverse=True)[:limit]
    head = "## 二、今日避雷 Top3" if kind == "risk" else "## 三、今日机会 Top3"
    lines = [head, ""]
    if not rows:
        lines.append("本周期没有达到入选阈值的标的。")
        return "\n".join(lines)
    for sig in rows:
        when = _compact_cn_when(sig)
        lines.append(f"- **{sig.ticker} {sig.company}**｜{sig.action_label}｜{sig.actor}（{when}）")
    lines.append("")
    lines.append("> 入选口径：风险＝折价大宗/立案/减持类，机会＝机构席位净买/增持/举牌类；排序按信号分与涉及金额。")
    return "\n".join(lines)


def _ai_buy_side(
    groups: list[tuple[str, str, str, list[str]]],
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    *,
    fact_pack: dict | None = None,
    prefer_rule_brief: bool = False,
) -> tuple[str, str]:
    """AI 版买方行动总结（v2 结构化事实包 + 分区块独立校验）；失败或违规时逐区/整段回退规则版。"""
    rule_lines = [f"- **{ticker} {name}**（{label}）：{'、'.join(dict.fromkeys(reasons))[:60] or '无新增证据'}"
                  for ticker, name, label, reasons in groups]
    if not groups and not (fact_pack and (fact_pack.get("tickers") or fact_pack.get("etf_flows"))):
        return "## 买方行动总结\n\n本周期没有可总结的记录。", "template"

    has_pack = bool(fact_pack and (fact_pack.get("tickers") or fact_pack.get("etf_flows")))
    if has_pack and fact_pack is not None:
        guidance = os.getenv("CN_LLM_PROMPT", "").strip()
        prompt = build_brief_prompt(fact_pack, guidance=guidance)
        allowed_nums = json_allowed_numbers(fact_pack)
        allowed_times = json_allowed_times(fact_pack)
        rule_sections = build_rule_sections(fact_pack)
    else:
        prompt = (
            "你是 A 股信息披露的整理助手。下面每行是「代码 名称（规则定性）：证据标签」。\n"
            "请输出 3-6 条中文要点，每条一句话、不超过 60 字，只做中性描述与观察提示，"
            "禁止给出买入/卖出指令、目标价、收益率、仓位比例，禁止引入未提供的新数字。\n\n"
            + "\n".join(f"{t} {n}（{l}）：{'、'.join(dict.fromkeys(r)) or '无'}" for t, n, l, r in groups)
        )
        allowed_nums = json_allowed_numbers(groups)
        allowed_times = json_allowed_times(groups)
        rule_sections = None

    engine_titles = {"gemini": "Gemini", "deepseek": "DeepSeek"}
    for engine, key, fn in (
        ("gemini", gemini_key if gemini_key is not None else os.getenv("GEMINI_API_KEY"), _call_gemini),
        ("deepseek", deepseek_key if deepseek_key is not None else os.getenv("DEEPSEEK_API_KEY"), _call_deepseek),
    ):
        if not key or not key.strip():
            continue
        try:
            raw = call_with_public_facts(fn, prompt, key).strip()
        except Exception as exc:  # noqa: BLE001
            print(f"[CN-AI] {engine} action summary unavailable: {type(exc).__name__}", file=sys.stderr)
            continue

        if has_pack and fact_pack is not None:
            sections, _ = validate_brief_sections(raw, fact_pack, rule_sections)
            if sections is not None:
                md = render_brief_markdown(
                    sections,
                    engine_label=f"AI · {engine_titles[engine]}",
                    title="## 买方行动总结",
                    disclaimer="> AI 仅对公开披露做归纳，不构成投资建议。",
                )
                return md, engine

        # Backward-compatible bullet validation for non-JSON responses or missing JSON keys
        if not raw or len(raw) > 1200 or "{" in raw:
            print(f"[CN-AI] {engine} action summary rejected (invalid format or length)")
            continue
        bullets = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith(("-", "*", "·"))]
        check_lines = bullets or [raw]
        valid_bullets = validate_ai_bullets(check_lines, allowed_nums, allowed_times, max_len=240)
        valid_bullets = [line for line in valid_bullets if
                         (scoped_claim(line, fact_pack) if has_pack else grounded(line, groups))]
        if not valid_bullets or len(valid_bullets) != len(check_lines):
            print(f"[CN-AI] {engine} action summary rejected (numbers or compliance invalid)")
            continue
        body = "\n".join(valid_bullets)
        return (
            f"## 买方行动总结（AI · {engine_titles[engine]}）\n\n"
            f"{body}\n\n> AI 仅对公开披露做归纳，不构成投资建议。",
            engine,
        )
    if prefer_rule_brief and has_pack and fact_pack is not None:
        rule_sec = build_rule_sections(fact_pack)
        return (
            render_brief_markdown(
                rule_sec,
                engine_label="规则精选版",
                title="## 买方行动总结",
                disclaimer="> 规则版基于已核实高分信号自动归纳，不构成投资建议。",
            ),
            "template",
        )
    return "## 买方行动总结（规则版）\n\n" + "\n".join(rule_lines) + "\n\n> 规则版仅罗列证据定性，不构成投资建议。", "template"


def _cn_l5_from_sections(
    bundle: CnAnalysisBundle,
    top_opps: list[SmartSignal],
    top_risks: list[SmartSignal],
    sections: dict[str, Any] | None,
    eng_v1: str,
) -> str:
    sec = sections or {}
    briefs = sec.get("watchlist_briefs") or []
    cross = [str(x).strip() for x in (sec.get("cross_signals") or []) if str(x).strip()]
    theme = str(sec.get("market_theme") or "").strip()

    if briefs:
        wl_note = "；".join(f"{b.get('ticker', '')}：{b.get('summary', '')}" for b in briefs[:2] if b.get("ticker"))
    elif top_opps or top_risks:
        wl_note = f"精选机会 {len(top_opps)} 项、避雷警示 {len(top_risks)} 项，自选股异动见上方专属区块。"
    else:
        wl_note = "本窗口自选与高分市场池均无重大增减持或席位异动。"

    mkt_note = theme or (
        f"偏多高分机会 {len(top_opps)} 项对高危避雷 {len(top_risks)} 项，"
        + ("机构买盘相对占优。" if len(top_opps) > len(top_risks) else "减持及风险公告占比较高，防范高位接盘。")
    )

    if bundle.etf_flows:
        net_flow = sum(float(f.est_flow_cny or 0.0) for f in bundle.etf_flows if f.est_flow_cny is not None)
        dir_word = "净申购" if net_flow > 0 else ("净赎回" if net_flow < 0 else "持平")
        flow_note = f"核心宽基/行业 ETF 估算{dir_word} **{_fmt_cny(abs(net_flow))}**" if net_flow else "核心 ETF 份额整体平稳。"
        if cross:
            flow_note += f"；{cross[0]}"
    elif cross:
        flow_note = cross[0]
    else:
        flow_note = "本窗口无大额核心 ETF 份额突变记录。"

    discipline_note = "龙虎榜重点核查「净买占买入额比」与涨跌停位置，涨停单边出货与折价大宗不追高。"
    return format_v1_buy_side_l5(
        watchlist_note=wl_note,
        market_note=mkt_note,
        flow_note=flow_note,
        discipline_note=" ".join(filter(None, [discipline_note, sec.get("_fallback_note")])),
        engine=eng_v1,
    )


def _compact_cn_digest(
    bundle: CnAnalysisBundle,
    *,
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    enable_llm: bool = True,
) -> tuple[str, str]:
    """High-signal SaaS evening digest conforming strictly to 推送模板规范 v1."""
    fact_pack = build_cn_fact_pack(bundle, max_tickers=12)
    opps = sorted(
        _unique(bundle.non_watchlist_consensus + bundle.opportunity_signals + bundle.watchlist_signals),
        key=lambda s: (s.score, s.value_usd),
        reverse=True,
    )
    risks = sorted(
        _unique(bundle.risk_signals),
        key=lambda s: (s.score, s.value_usd),
        reverse=True,
    )
    top_opps = [s for s in opps if s.signal_type != "RISK"][:5]
    top_risks = risks[:5]
    notices_n = int(bundle.stats.get("notices_scanned", 0) or 0)
    holders_n = int(bundle.stats.get("holder_rows", 0) or 0) + int(bundle.stats.get("exec_rows", 0) or 0)
    lhb_n = int(bundle.stats.get("lhb_rows", 0) or 0)
    block_n = int(bundle.stats.get("block_rows", 0) or 0)
    filtered_n = max(0, (notices_n + lhb_n + holders_n) - len(top_opps) - len(top_risks))

    sections, eng_v1 = generate_structured_brief_sections(
        fact_pack,
        enable_llm=enable_llm,
        gemini_key=gemini_key,
        deepseek_key=deepseek_key,
        guidance=os.environ.get("CN_LLM_PROMPT", "").strip(),
        call_gemini=_call_gemini,
        call_deepseek=_call_deepseek,
    )
    buy_engine = {"Gemini": "gemini", "DeepSeek": "deepseek"}.get(eng_v1, "template")

    win = normalize_window(getattr(bundle, "lookback_window", ""), fallback_day=bundle.generated_at[:10])
    end_day = win.split("~")[-1].strip()
    mmdd = mmdd_from_iso(end_day or bundle.generated_at)
    title = format_v1_title("📊", mmdd, "A股聪明钱晚报", top_title_conclusion(top_opps, top_risks))

    headline = str(sections.get("market_theme") or "").strip()
    if not headline:
        if top_opps and top_risks:
            headline = f"机会 {len(top_opps)} 项（{top_opps[0].company}）对避雷 {len(top_risks)} 项（{top_risks[0].company}）"
        elif top_opps:
            headline = f"偏多机会 {len(top_opps)} 项，领衔 {top_opps[0].company}"
        elif top_risks:
            headline = f"避雷提示 {len(top_risks)} 项，重点防范 {top_risks[0].company}"
        else:
            headline = "本窗口无达到精选门槛的高危公告与强机构席位"

    cov = f"公告({notices_n}) / 股东高管({holders_n}) / 龙虎榜({lhb_n}) / 大宗({block_n})"
    header = format_v1_header(
        window=win,
        generated_at=bundle.generated_at,
        engine=eng_v1,
        coverage=cov,
        headline=headline,
    )

    opp_body = "\n".join(line for s in top_opps for line in _format_cn_v1_card(s, end_day)) or "- 本窗口暂无高置信度偏多机会。"
    risk_body = "\n".join(line for s in top_risks for line in _format_cn_v1_card(s, end_day)) or "- 本窗口暂无新增高危避雷信号。"
    parts = [
        f"# {title}\n{header}",
        f"## 🎯 机会 Top 5（本窗口高置信度）\n\n{opp_body}",
        f"## ⚠️ 避雷 Top 5（本窗口高危信号）\n\n{risk_body}",
    ]
    if bundle.etf_flows:
        etf_lines = ["## 📈 核心 ETF 资金流"]
        net_flow = sum(float(f.est_flow_cny or 0.0) for f in bundle.etf_flows if f.est_flow_cny is not None)
        if net_flow != 0:
            etf_lines.append(f"- 📈 宽基/行业 ETF 合计估算{'净申购' if net_flow > 0 else '净赎回'} **{_fmt_cny(abs(net_flow))}**")
        sorted_flows = sorted(
            bundle.etf_flows,
            key=lambda f: abs(float(f.est_flow_cny or 0.0)),
            reverse=True,
        )[:4]
        for flow in sorted_flows:
            chg = f"{flow.change_pct:+.2f}%" if flow.change_pct is not None else "--"
            if flow.est_flow_cny:
                fl_txt = f"估算{'净申购' if flow.est_flow_cny > 0 else '净赎回'} {_fmt_cny(abs(flow.est_flow_cny))}"
            else:
                fl_txt = "份额无变化/待对比"
            ev_t = normalize_time_token(str(flow.quote_at or flow.date or ""), fallback_date=end_day)
            etf_lines.append(f"- 📈 **{flow.code} {flow.name}**（{chg}）：{fl_txt}（{ev_t}）")
        parts.append("\n".join(etf_lines))

    parts.append(_cn_l5_from_sections(bundle, top_opps, top_risks, sections, eng_v1))
    parts.append(
        f"📌 降噪统计：全市场扫描公告 {notices_n} 条 / 股东高管 {holders_n} 条 / "
        f"龙虎榜 {lhb_n} 条 / 大宗 {block_n} 条；已自动折叠 {filtered_n} 条低分常规进展与多日重复项，仅推高信噪比精选。"
    )
    parts.append(UNIFIED_DISCLAIMER)
    return public_text("\n\n".join(p for p in parts if p)), buy_engine


def summarize_cn_with_fallback(
    bundle: CnAnalysisBundle, mode: str = "daily", gemini_key: str | None = None,
    deepseek_key: str | None = None, enable_llm: bool = True, deep: bool = False,
    compact_digest: bool = False,
) -> tuple[str, str]:
    if mode == "intraday":
        return compact_cn_intraday(cn_fast_candidates(bundle), enable_llm=enable_llm)
    if compact_digest:
        return _compact_cn_digest(bundle, gemini_key=gemini_key, deepseek_key=deepseek_key, enable_llm=enable_llm)
    watch = _timeline(bundle.watchlist_signals)
    market = _timeline([s for s in bundle.risk_signals + bundle.non_watchlist_consensus + bundle.opportunity_signals
                        + bundle.market_news if not s.is_watchlist])
    cases = choose_cases(watch + market, bundle)
    intro, engine = _write_intro(cases, enable_llm, gemini_key, deepseek_key)
    heading = f"# A股聪明钱每日汇总晚报\n自选 {len(watch)} 项 · 市场 {len(market)} 项 · 扫描完成 {bundle.generated_at}"
    parts = [heading, intro]
    if deep:
        parts.append(_deep_dive(watch, market))
        parts.append(_top_picks(bundle, "risk"))
        parts.append(_top_picks(bundle, "opp"))
    parts.append(_daily_evidence(bundle, watch, market))
    if deep:
        groups: list[tuple[str, str, str, list[str]]] = []
        merged: dict[str, list[SmartSignal]] = {}
        for sig in watch + market:
            merged.setdefault(sig.ticker, []).append(sig)
        for ticker, rows in sorted(merged.items(), key=lambda kv: -max(s.score for s in kv[1]))[:8]:
            label, reasons = _stance(rows)
            groups.append((ticker, rows[0].company or ticker, label, reasons))
        summary, buy_engine = (
            _ai_buy_side(groups, gemini_key, deepseek_key, fact_pack=build_cn_fact_pack(bundle))
            if enable_llm
            else ("", "template")
        )
        if not summary:
            summary = "## 买方行动总结（规则版）\n\n" + "\n".join(
                f"- **{t} {n}**（{l}）：{'、'.join(dict.fromkeys(r))[:60] or '无新增证据'}" for t, n, l, r in groups
            )
        if engine == "template" and buy_engine != "template":
            engine = buy_engine
        parts.append(summary)
    return public_text("\n\n".join(parts)), engine


def render_cn_fallback_markdown(bundle: CnAnalysisBundle, mode: str = "daily", engine_tag: str = "") -> str:
    if mode == "intraday":
        return render_cn_fast_alert_markdown(bundle)
    return summarize_cn_with_fallback(bundle, mode=mode, enable_llm=False)[0]
