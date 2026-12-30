"""3-tier LLM summarizer: Gemini (primary) -> DeepSeek (fallback) -> Visual Card Template."""

from __future__ import annotations

import json
import os
import sys
from typing import Any
import urllib.error
import urllib.request

from src.ai_evidence import call_with_public_facts, public_text
from src.ai_brief import (
    build_brief_prompt,
    build_rule_sections,
    build_us_fact_pack,
    configured_gemini_models,
    generate_structured_brief_sections,
    render_brief_markdown,
    validate_brief_sections,
)
from src.analyzer import AnalysisBundle, SmartSignal
from src.http_utils import get_ssl_context
from src.event_time import describe_time, market_day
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


TICKER_CN_MAP: dict[str, str] = {
    "NVDA": "英伟达 · AI算力芯片",
    "TSLA": "特斯拉 · 电动车/自动驾驶",
    "SNDK": "闪迪 · NAND存储芯片",
    "SPCX": "SpaceX · 商业航天/星链",
    "MU": "美光科技 · DRAM/HBM存储",
    "QQQ": "纳指100 ETF",
    "VOO": "标普500 ETF",
    "AAPL": "苹果 · 消费电子",
    "MSFT": "微软 · 云服务与AI软件",
    "AMZN": "亚马逊 · 电商与AWS云",
    "META": "Meta · 社交平台与AI",
    "GOOGL": "谷歌 · 搜索与云计算",
    "GOOG": "谷歌 · 搜索与云计算",
    "AVGO": "博通 · AI网络与定制芯片",
    "NFLX": "奈飞 · 流媒体",
    "COST": "开市客 · 会员制零售",
    "AMD": "超威半导体 · CPU/AI芯片",
    "ILMN": "因美纳 · 基因测序设备",
    "ANT": "Anthropic · AI大模型",
    "BEAM": "Beam医疗 · 碱基基因编辑",
    "TWST": "Twist生物 · 合成DNA制造",
    "CRSP": "CRISPR · 基因编辑疗法",
    "PLTR": "Palantir · 企业AI数据平台",
    "COIN": "Coinbase · 加密资产交易",
    "ROKU": "Roku · 流媒体电视平台",
    "SHOP": "Shopify · 独立站电商SaaS",
    "HOOD": "Robinhood · 散户券商平台",
    "TEM": "Tempus AI · AI精准医疗",
    "TSM": "台积电 · 晶圆代工龙头",
    "ASML": "阿斯麦 · 光刻机设备",
    "ARM": "Arm · 芯片架构IP",
    "VIX": "Cboe 恐慌指数 · 宏观波动率",
    "PCR": "Cboe 全市场看跌/看涨比",
    "MACRO": "美国重磅宏观事件",
}


def _display_ticker(ticker: str, company: str) -> str:
    cn = TICKER_CN_MAP.get(ticker.upper())
    if cn:
        return f"`{ticker}`（{cn}）"
    short_co = company[:28] if company else ""
    return f"`{ticker}`（{short_co}）" if short_co else f"`{ticker}`"


def _source_badge(sig: SmartSignal) -> str:
    if sig.source_label:
        return sig.source_label
    mapping = {
        "FORM4": "SEC Form 4 公告",
        "FORM144": "SEC Form 144 拟减持",
        "FORM8K": "SEC Form 8-K 重大事项",
        "MACRO_VIX": "宏观波动率 VIX",
        "EARNINGS_CAL": "财报日历",
        "MACRO_CAL": "宏观经济日历",
        "OPTIONS_SENTIMENT": "Cboe 期权情绪",
        "SC13D": "SEC 13D 举牌",
        "SC13G": "SEC 13G 大股东",
        "FORM13F": "SEC 13F-HR 季报",
        "ETF_DIFF": "主动管理 ETF 调仓",
        "ETF_CONSENSUS": "主动管理 ETF 共振",
        "CLUSTER_BUY": "SEC Form 4 集群",
        "CLUSTER_SELL": "SEC Form 4 集群",
        "SC13_CONSENSUS": "SEC 13D/13G 多方同步",
    }
    return mapping.get(sig.source, sig.source)


def _action_emoji(sig: SmartSignal) -> str:
    if sig.signal_type == "RISK" or "减" in sig.action_label or "卖" in sig.action_label or "清" in sig.action_label:
        return "🔴"
    if sig.signal_type == "CONSENSUS":
        return "🔥"
    return "🟢"


def _format_signal_card(sig: SmartSignal) -> list[str]:
    badge = _source_badge(sig)
    action = sig.action_label or ("预警" if sig.signal_type == "RISK" else "关注")
    emoji = _action_emoji(sig)
    time_str = describe_time(sig)

    link_str = f" · [查看原文]({sig.sec_url})" if sig.sec_url else ""
    return [
        f"- {emoji} **[{action} · {badge}]** **{_display_ticker(sig.ticker, sig.company)}**",
        f"  - 👤 **主体**：{sig.actor}",
        f"  - 📅 **时间**：{time_str}",
        f"  - 📦 **变动详情**：{sig.summary}{link_str}",
    ]


def render_fallback_markdown(bundle: AnalysisBundle, mode: str = "daily", engine_tag: str = "默认模板兜底") -> str:
    """Deterministic mobile-first visual card Markdown report (zero tables, deduplicated tickers)."""
    title_prefix = "⚡ 美股聪明钱盘中异动快报" if mode == "intraday" else "📊 美股聪明钱每日汇总早报"
    window_str = f"`{bundle.lookback_window}`" if bundle.lookback_window else "近期窗口"

    lines: list[str] = [
        f"# {title_prefix}",
        f"> 报告生成 {bundle.generated_at}",
        "",
    ]
    shown = set()
    for title, group in (
        ("我的关注", bundle.watchlist_signals),
        ("市场重要变化 · 多方披露", bundle.non_watchlist_consensus),
        ("市场重要变化 · 卖出及风险事项", bundle.risk_signals),
        ("市场重要变化 · 买入及其他事项", bundle.opportunity_signals),
        ("机构季度持仓披露", bundle.elite_13f_alerts),
    ):
        cards = []
        for sig in group:
            identity = _signal_key(sig)
            if identity in shown:
                continue
            shown.add(identity)
            cards.extend(_format_signal_card(sig))
        if cards or title == "我的关注":
            lines.extend([f"### {title}", *(cards or ["本窗口已取得的记录中无新增自选事项。"]), ""])
    lines.extend([
        "### 数据覆盖",
        f"- SEC 查询窗口 {window_str}。本次解析 Form 4 {bundle.stats.get('form4_filings', 0)} 份、"
        f"{bundle.stats.get('form4_parsed', 0)} 笔交易，入选 {bundle.stats.get('form4_selected', 0)} 笔。"
        f"13D/13G {bundle.stats.get('sc13_parsed', 0)} 份。",
        *[f"- {note}" for note in bundle.coverage_notes],
    ])
    if bundle.vix_snapshot:
        v = bundle.vix_snapshot
        lines.append(
            f"- 🌡️ **宏观恐慌温度计 (VIX)**：`{v.get('close')}`（日涨跌 `{v.get('day_change_pct', 0):+.2f}%`，**{v.get('regime', '')}**，20日分位 `{v.get('pct_rank_20d', 0):.0f}%`，数据 `{v.get('date', '')}`）"
        )
    if bundle.options_sentiment:
        o = bundle.options_sentiment
        lines.append(
            f"- ⚖️ **期权情绪温度计 (Put/Call)**：`{o.get('pcr')}`（5日均值 `{o.get('ma5_pcr')}`，**{o.get('regime', '')}**，来源 `{o.get('source', '')}`，截至 `{o.get('date', '未知')}`）"
        )
    lines.append("")

    if bundle.upcoming_events:
        lines.append("### 📅 未来 7 天关键事件日历（财报 / 宏观）")
        for ev in bundle.upcoming_events[:10]:
            icon = "🏛️" if ev.get("kind") == "MACRO" else "🧾"
            dleft = ev.get("days_left", 0)
            tag = "今日" if dleft == 0 else f"T-{dleft}"
            lines.append(f"- {icon} **[{tag}]** {ev.get('label', '')}")
        lines.append("")

    if bundle.spotlight_profiles:
        sp_names = " · ".join(str(p.get("ticker", "")) for p in bundle.spotlight_profiles)
        lines.append(f"### 🎯 重点自选深度官方档案（{sp_names}｜含精确日期）")
        for prof in bundle.spotlight_profiles:
            tk = prof["ticker"]
            lines.append(f"- **{_display_ticker(tk, prof.get('company', ''))}**")
            f4_list = prof.get("form4_latest", [])
            if f4_list:
                for item in f4_list:
                    lines.append(f"  - 🧾 **最新 Form 4**：{item}")
            f144_list = prof.get("form144_latest", [])
            if f144_list:
                for item in f144_list:
                    lines.append(f"  - 📋 **最新 Form 144（限售股/拟减持）**：{item}")
            sc_list = prof.get("sc13_latest", [])
            if sc_list:
                for item in sc_list:
                    lines.append(f"  - 🏛️ **最新 13D/13G**：{item}")
            f13_list = prof.get("f13_latest", [])
            if f13_list:
                lines.append(f"  - 🏦 **最新 13F 对冲基金**：{' ； '.join(f13_list)}")
            etf_line = prof.get("etf_summary", "")
            lines.append(f"  - 📈 **主动 ETF (ARK)**：{etf_line}")
        lines.append("")

    if bundle.etf_deltas:
        lines.append("### 📈 主动管理 ETF 持仓股数变化（两次快照对比）")
        for d in bundle.etf_deltas:
            arrow = "🟢 [持股数增加]" if d.delta_shares > 0 else "🔴 [持股数减少]"
            if d.action == "NEW":
                arrow = "🆕 [快照新出现]"
            elif d.action == "EXIT":
                arrow = "🔻 [快照中消失]"
            lines.append(f"- {arrow} **主动ETF {d.etf}** → **{_display_ticker(d.ticker, d.company)}**")
            lines.append(f"  - 📅 **快照区间**：{d.previous_date or '上期未知'} 至 {d.date or '本期未知'}（逐笔买卖时间未知） ｜ 📦 **变动**：`{d.delta_shares:+,.0f} 股`（约 `${abs(d.est_flow_usd):,.0f}`，权重 `{d.weight_curr:.2f}%`）")
        lines.append("")

    if bundle.ark_trades:
        latest_by_fund = {}
        for t in bundle.ark_trades:
            fund = t.get("etf", "")
            latest_by_fund[fund] = max(latest_by_fund.get(fund, ""), market_day(t.get("date")))
        start_day, _, end_day = bundle.lookback_window.partition(" ~ ")
        grouped_ark: dict[tuple[str, str, str], dict[str, object]] = {}
        for t in bundle.ark_trades:
            day = market_day(t.get("date"))
            in_window = start_day and end_day and start_day <= day <= end_day
            if not in_window and day != latest_by_fund[t.get("etf", "")]:
                continue
            tk = str(t.get("ticker") or "").upper()
            direction = str(t.get("direction") or "").strip().title() or ""
            if direction not in ("Buy", "Sell"):
                continue
            key = (day, direction, tk)
            bucket = grouped_ark.setdefault(
                key,
                {"date": day, "ticker": tk, "company": str(t.get("company") or ""), "direction": direction, "total_shares": 0.0, "funds": []},
            )
            sh = float(t.get("shares") or 0.0)
            bucket["total_shares"] = float(bucket["total_shares"]) + sh
            funds_list: list[tuple[str, float, float]] = bucket["funds"]  # type: ignore[assignment]
            funds_list.append((str(t.get("etf") or ""), sh, float(t.get("etf_percent") or 0.0)))

        grouped_rows = sorted(
            grouped_ark.values(),
            key=lambda r: (r["date"], len(r["funds"]), float(r["total_shares"])),  # type: ignore[arg-type]
            reverse=True,
        )
        lines.append("### 主动 ETF 交易披露（各基金最近记录及本窗口明细，具体时刻未披露）")
        for r in grouped_rows:
            is_buy = r["direction"] == "Buy"
            funds_list = r["funds"]  # type: ignore[assignment]
            n_funds = len({fund for fund, _, _ in funds_list})
            badge = f"🟢 [买入 · {n_funds}只ETF齐买]" if (is_buy and n_funds >= 2) else ("🟢 [买入 · 主动ETF]" if is_buy else f"🔴 [卖出 · {n_funds}只ETF]")
            detail = " / ".join(f"{f} `{s:,.0f}`股({w:.2f}%)" for f, s, w in funds_list)
            stale = " · 往期记录" if start_day and str(r["date"]) < start_day else ""
            lines.append(f"- {badge} {r['date'] or '日期未知'}{stale} · **{_display_ticker(str(r['ticker']), str(r['company']))}** ｜ 合计 **`{float(r['total_shares']):,.0f}` 股**（{detail}）")
        lines.append("")

    lines.append("---")
    lines.append(f"报告方式 · {engine_tag}")
    return public_text("\n".join(lines))


def _signal_key(sig: SmartSignal) -> tuple:
    return (sig.source, sig.ticker, sig.source_id or (sig.sec_url, sig.event_date, sig.actor, sig.action_label, sig.summary))


def render_fast_alert_markdown(bundle: AnalysisBundle, min_score: int = 85) -> str:
    """Render ultra-concise <1s fast-channel alert for P0 intraday events (bypasses LLM latency)."""
    candidates: list[SmartSignal] = []
    seen_keys = set()
    for sig in (
        bundle.watchlist_signals
        + bundle.non_watchlist_consensus
        + bundle.risk_signals
        + bundle.opportunity_signals
    ):
        threshold = 70 if sig.is_watchlist else min_score
        if sig.score < threshold:
            continue
        key = _signal_key(sig)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        candidates.append(sig)

    candidates.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
    lines: list[str] = [
        "# ⚡ 美股聪明钱极速快讯（直发快通道）",
        f"> 触发时间：`{bundle.generated_at}`",
        "",
    ]
    if bundle.vix_snapshot:
        v = bundle.vix_snapshot
        lines.append(
            f"> 🌡️ VIX：`{v.get('close')}`（`{v.get('day_change_pct', 0):+.2f}%` · {v.get('regime', '')}）"
        )
        lines.append("")

    for sig in candidates[:8]:
        emoji = _action_emoji(sig)
        badge = _source_badge(sig)
        link = f" · [查看原文]({sig.sec_url})" if sig.sec_url else ""
        lines.append(f"- {emoji} **{_display_ticker(sig.ticker, sig.company)}** ｜ `[{sig.action_label} · {badge}]`")
        lines.append(f"  - 👤 {sig.actor} ｜ 📅 {describe_time(sig)}")
        lines.append(f"  - 📝 {sig.summary}{link}")

    if not candidates:
        lines.append("- 本窗口暂无达到 P0 阈值的突发异动。")
    return public_text("\n".join(lines))


def _headline_choices(bundle: AnalysisBundle) -> list[str]:
    choices = []
    seen = set()
    for sig in (bundle.watchlist_signals + bundle.non_watchlist_consensus + bundle.risk_signals
                + bundle.opportunity_signals + bundle.elite_13f_alerts):
        if _signal_key(sig) not in seen:
            seen.add(_signal_key(sig))
            choices.append(f"{sig.ticker} · {sig.action_label or sig.source} · {sig.actor} · {describe_time(sig)}")
    if not choices:
        for trade in sorted(bundle.ark_trades, key=lambda t: str(t.get("date") or ""), reverse=True):
            side = {"buy": "买入", "sell": "卖出"}.get(str(trade.get("direction")).lower())
            if side:
                choices.append(f"{trade.get('etf')} {side} {trade.get('ticker')} · 交易日 {trade.get('date') or '未披露'}（具体时刻未披露）")
    return choices[:80]


def _select_headlines(response: str, choices: list[str], report: str, engine: str) -> str:
    ids = json.loads(response.strip())
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 3
            or any(type(i) is not int or not 1 <= i <= len(choices) for i in ids)):
        raise ValueError("摘要未提供有效的事实编号")
    selected = ["- " + choices[i - 1] for i in dict.fromkeys(ids)]
    head, _, tail = report.partition("\n")
    return public_text("\n".join([head, "", "**今日速览**", *selected, "", tail.replace("报告方式 · 默认模板兜底", "事实选摘 · " + engine)]))


def _call_gemini(prompt: str, api_key: str, timeout: int = 25) -> str:
    models = configured_gemini_models()
    last_err: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096,
                                 "responseMimeType": "application/json"},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(str(p.get("text", "")) for p in parts).strip()
                if text:
                    return text
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            last_err = exc
            continue
    raise RuntimeError(f"All Gemini models failed: {last_err}")


def _call_deepseek(prompt: str, api_key: str, timeout: int = 25) -> str:
    models = ["deepseek-chat", "deepseek-flash"]
    last_err: Exception | None = None
    for model in models:
        url = "https://api.deepseek.com/v1/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是金融信息解读编辑。依据所给证据回答，仅输出用户要求格式的有效 JSON。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 4096,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices", [])
            if choices:
                text = str(choices[0].get("message", {}).get("content", "")).strip()
                if text:
                    return text
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            last_err = exc
            continue
    raise RuntimeError(f"All DeepSeek models failed: {last_err}")


_LOW_SIGNAL_US_LABELS = {"微调", "持仓修订/重申", "大股东修订", "持股披露低于5%"}


def _compact_us_high_signal_groups(bundle: AnalysisBundle) -> tuple[list[SmartSignal], list[SmartSignal], int]:
    """Filter routine 13D/13G amendment noise and keep top 5 highest-conviction opportunities & risks."""
    seen: set[tuple] = set()
    opps: list[SmartSignal] = []
    risks: list[SmartSignal] = []
    filtered = 0
    for sig in (
        bundle.non_watchlist_consensus
        + bundle.opportunity_signals
        + bundle.risk_signals
        + bundle.elite_13f_alerts
        + bundle.watchlist_signals
    ):
        key = _signal_key(sig)
        if key in seen:
            continue
        seen.add(key)
        is_routine_amendment = (
            sig.source in {"SC13D", "SC13G"}
            and sig.action_label in _LOW_SIGNAL_US_LABELS
            and sig.score < 80
        )
        if is_routine_amendment:
            filtered += 1
            continue
        if sig.signal_type == "RISK":
            risks.append(sig)
        elif sig.signal_type in {"CONSENSUS", "OPPORTUNITY"}:
            opps.append(sig)
    opps.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
    risks.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
    return opps[:5], risks[:5], filtered


def _format_v1_signal_card(sig: SmartSignal, fallback_day: str) -> list[str]:
    """Render one US evidence card strictly honoring Section 4.3 emojis & Section 4.4 time rules."""
    badge = _source_badge(sig)
    action = sig.action_label or ("预警" if sig.signal_type == "RISK" else "关注")
    ev_emoji = evidence_emoji_for_source(sig.source)
    time_str = normalize_time_token(describe_time(sig), fallback_date=fallback_day)
    link_str = f" · [查看原文]({sig.sec_url})" if sig.sec_url else ""
    return [
        f"- {ev_emoji} **[{action} · {badge}]** **{_display_ticker(sig.ticker, sig.company)}**",
        f"  - 主体：{sig.actor}｜时间：{time_str}",
        f"  - 变动：{sig.summary}{link_str}",
    ]


def _us_l5_from_sections(
    bundle: AnalysisBundle,
    opps: list[SmartSignal],
    risks: list[SmartSignal],
    sections: dict[str, Any] | None,
    engine_v1: str,
) -> str:
    sec = sections or {}
    briefs = sec.get("watchlist_briefs") or []
    cross = [str(x).strip() for x in (sec.get("cross_signals") or []) if str(x).strip()]
    theme = str(sec.get("market_theme") or "").strip()

    if briefs:
        top_b = briefs[:2]
        wl_note = "；".join(f"{b.get('ticker', '')}：{b.get('summary', '')}" for b in top_b if b.get("ticker"))
    elif opps or risks:
        wl_note = f"高置信度机会 {len(opps)} 项、风险避雷 {len(risks)} 项，重点对照自选命中明细。"
    else:
        wl_note = "本窗口自选与重仓池未录得高置信度新增交易。"

    mkt_note = theme or (
        f"偏多机会 {len(opps)} 项对风险信号 {len(risks)} 项，"
        + ("信号倾向买方聚集。" if len(opps) > len(risks) else "避雷与减持权重偏高，谨防追高。")
    )

    flow_bits: list[str] = []
    if cross:
        flow_bits.append(cross[0])
    if bundle.ark_trades:
        buys = sum(1 for t in bundle.ark_trades if str(t.get("direction") or "").lower() == "buy")
        sells = sum(1 for t in bundle.ark_trades if str(t.get("direction") or "").lower() == "sell")
        flow_bits.append(f"ARK 日频调仓买入 {buys} 笔 / 卖出 {sells} 笔")
    if bundle.vix_snapshot:
        flow_bits.append(f"VIX {bundle.vix_snapshot.get('close')}（{bundle.vix_snapshot.get('regime', '')}）")
    flow_note = "；".join(flow_bits) if flow_bits else "本窗口无新增 ARK 调仓或波动率异常突变。"

    discipline_note = "严格区分 10b5-1 例行计划减持与非计划临时抛售，多源同向验证后再决策。"
    return format_v1_buy_side_l5(
        watchlist_note=wl_note,
        market_note=mkt_note,
        flow_note=flow_note,
        discipline_note=" ".join(filter(None, [discipline_note, sec.get("_fallback_note")])),
        engine=engine_v1,
    )


def render_compact_us_digest_markdown(
    bundle: AnalysisBundle,
    *,
    brief_md: str = "",
    engine_tag: str = "规则",
    sections: dict[str, Any] | None = None,
) -> str:
    """Concise mobile-first US SaaS daily digest conforming strictly to 推送模板规范 v1."""
    opps, risks, filtered = _compact_us_high_signal_groups(bundle)
    eng_v1 = engine_label_v1(engine_tag)
    win = normalize_window(bundle.lookback_window, fallback_day=bundle.generated_at[:10])
    end_day = win.split("~")[-1].strip()
    mmdd = mmdd_from_iso(end_day or bundle.generated_at)
    title = format_v1_title("📊", mmdd, "美股聪明钱早报", top_title_conclusion(opps, risks))

    sec = sections or {}
    headline = str(sec.get("market_theme") or "").strip()
    if not headline:
        if opps and risks:
            headline = f"机会 {len(opps)} 项（{opps[0].ticker} 领衔）对风险 {len(risks)} 项（{risks[0].ticker}）"
        elif opps:
            headline = f"机会 {len(opps)} 项居前，重点关注 {opps[0].ticker}"
        elif risks:
            headline = f"高危减持 {len(risks)} 项提示，首重 {risks[0].ticker} 避雷"
        else:
            headline = "本窗口高置信度机会与高危避雷均较少，维持观察"

    f4_n = int(bundle.stats.get("form4_parsed", 0) or 0)
    sc13_n = int(bundle.stats.get("sc13_parsed", 0) or 0)
    cov_parts = [f"Form 4({f4_n})", f"13D/13G({sc13_n})"]
    if bundle.ark_trades:
        cov_parts.append(f"ARK({len(bundle.ark_trades)})")
    header = format_v1_header(
        window=win,
        generated_at=bundle.generated_at,
        engine=eng_v1,
        coverage="美股聪明钱核心池 · " + " / ".join(cov_parts),
        headline=headline,
    )
    lines: list[str] = [f"# {title}", header, ""]

    macro_bits: list[str] = []
    if bundle.vix_snapshot:
        v = bundle.vix_snapshot
        macro_bits.append(f"🌡️ VIX `{v.get('close')}`（`{v.get('day_change_pct', 0):+.2f}%`，**{v.get('regime', '')}**）")
    if bundle.options_sentiment:
        o = bundle.options_sentiment
        macro_bits.append(f"🌡️ 期权 Put/Call `{o.get('pcr')}`（**{o.get('regime', '')}**）")
    if macro_bits or bundle.upcoming_events:
        lines.append("## 🌡️ 宏观温度与事件日历")
        for bit in macro_bits:
            lines.append(f"- {bit}")
        for ev in (bundle.upcoming_events or [])[:4]:
            dleft = ev.get("days_left", 0)
            tag = "T-0" if dleft == 0 else f"T-{dleft}"
            lines.append(f"- 📌 **[{tag}]** {ev.get('label', '')}")
        lines.append("")

    if brief_md and not sections:
        lines.extend([brief_md, ""])

    lines.append("## 🎯 机会 Top 5（本窗口高置信度）")
    if opps:
        for s in opps:
            lines.extend(_format_v1_signal_card(s, end_day))
    else:
        lines.append("- 本窗口暂无达到精选门槛的高置信度买入/共识事件。")
    lines.append("")

    lines.append("## ⚠️ 避雷 Top 5（本窗口高危减持）")
    if risks:
        for s in risks:
            lines.extend(_format_v1_signal_card(s, end_day))
    else:
        lines.append("- 本窗口暂无达到精选门槛的高危减持/风险事件。")
    lines.append("")

    if bundle.ark_trades:
        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
        for t in bundle.ark_trades:
            day = market_day(t.get("date"))
            tk = str(t.get("ticker") or "").upper()
            direction = str(t.get("direction") or "").strip().title()
            if direction not in {"Buy", "Sell"} or not tk:
                continue
            bucket = grouped.setdefault(
                (day, direction, tk),
                {"date": day, "direction": direction, "ticker": tk, "company": str(t.get("company") or ""), "shares": 0.0, "funds": []},
            )
            bucket["shares"] = float(bucket["shares"]) + float(t.get("shares") or 0.0)
            bucket["funds"].append(str(t.get("etf") or ""))
        rows = sorted(grouped.values(), key=lambda r: (str(r["date"]), len(r["funds"]), float(r["shares"])), reverse=True)[:5]
        if rows:
            lines.append("## 📈 主动 ETF 重点调仓（ARK · 日频净变动）")
            for r in rows:
                dir_lbl = "买入" if r["direction"] == "Buy" else "卖出"
                funds_s = "/".join(dict.fromkeys(r["funds"]))
                ev_day = normalize_time_token(str(r["date"] or ""), fallback_date=end_day)
                lines.append(
                    f"- 📈 [{dir_lbl}] {ev_day} · **{_display_ticker(str(r['ticker']), str(r['company']))}** "
                    f"`{float(r['shares']):,.0f}`股（{funds_s}）"
                )
            lines.append("")

    lines.extend([_us_l5_from_sections(bundle, opps, risks, sec, eng_v1), ""])
    lines.extend([
        f"📌 降噪统计：SEC 窗口 `{win}`，解析 Form 4 `{f4_n}` 笔、13D/13G `{sc13_n}` 份；已自动精简折叠 `{filtered}` 条常规微调/重申记录。",
        "",
        UNIFIED_DISCLAIMER,
    ])
    return public_text("\n".join(lines))


def summarize_with_fallback(
    bundle: AnalysisBundle,
    mode: str = "daily",
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    enable_llm: bool = True,
    compact_digest: bool = False,
) -> tuple[str, str]:
    """Generate final Markdown summary using Gemini -> DeepSeek -> Visual Card Template."""
    raw_md = (
        render_fallback_markdown(bundle, mode=mode, engine_tag="默认模板兜底")
        if not compact_digest
        else ""
    )

    has_meaningful_events = any(
        (
            bundle.watchlist_signals,
            bundle.non_watchlist_consensus,
            bundle.opportunity_signals,
            bundle.risk_signals,
            bundle.elite_13f_alerts,
            bundle.etf_deltas,
            bundle.ark_trades,
            bundle.spotlight_profiles,
        )
    )
    if compact_digest:
        fact_pack = build_us_fact_pack(bundle, max_tickers=12)
        guidance = os.environ.get("US_LLM_PROMPT", "").strip()
        sections, eng_v1 = generate_structured_brief_sections(
            fact_pack,
            enable_llm=bool(enable_llm and has_meaningful_events),
            gemini_key=gemini_key,
            deepseek_key=deepseek_key,
            guidance=guidance,
            call_gemini=_call_gemini,
            call_deepseek=_call_deepseek,
        )
        eng_code = {"Gemini": "gemini", "DeepSeek": "deepseek"}.get(eng_v1, "template")
        return render_compact_us_digest_markdown(bundle, engine_tag=eng_v1, sections=sections), eng_code

    if not enable_llm or not has_meaningful_events:
        return raw_md, "template"

    g_key = (gemini_key if gemini_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    d_key = (deepseek_key if deepseek_key is not None else os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    choices = _headline_choices(bundle)
    fact_pack = build_us_fact_pack(bundle)
    if not choices and not fact_pack.get("tickers") and not fact_pack.get("ark_summary"):
        return raw_md, "template"
    guidance = os.environ.get("US_LLM_PROMPT", "").strip()
    prompt = build_brief_prompt(fact_pack, guidance=guidance)
    rule_sections = build_rule_sections(fact_pack)

    def _try_render(resp_text: str, engine_title: str) -> str:
        sections, _ = validate_brief_sections(resp_text, fact_pack, rule_sections)
        if sections is not None:
            brief_md = render_brief_markdown(sections, engine_label=engine_title)
            head, _, tail = raw_md.partition("\n")
            updated_tail = tail.replace("报告方式 · 默认模板兜底", f"AI 结构化总结 · {engine_title}")
            return public_text("\n".join([head, "", brief_md, "", updated_tail]))
        if choices:
            return _select_headlines(resp_text, choices, raw_md, engine_title)
        raise ValueError("AI response failed v2 schema validation")

    if g_key:
        try:
            return _try_render(call_with_public_facts(_call_gemini, prompt, g_key), "Gemini"), "gemini"
        except Exception as exc:  # noqa: BLE001
            print(f"[LLM] Gemini failed, falling back to DeepSeek: {type(exc).__name__}", file=sys.stderr)

    if d_key:
        try:
            return _try_render(call_with_public_facts(_call_deepseek, prompt, d_key), "DeepSeek"), "deepseek"
        except Exception as exc:  # noqa: BLE001
            print(f"[LLM] DeepSeek failed, falling back to deterministic template: {type(exc).__name__}", file=sys.stderr)

    return raw_md, "template"
