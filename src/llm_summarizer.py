"""3-tier LLM summarizer: Gemini (primary) -> DeepSeek (fallback) -> Visual Card Template."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

from src.analyzer import AnalysisBundle, SmartSignal
from src.http_utils import get_ssl_context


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
    time_parts: list[str] = []
    if sig.event_date:
        time_parts.append(f"变动/交易日 `{sig.event_date}`")
    if sig.filing_date and sig.filing_date != sig.event_date:
        time_parts.append(f"SEC披露 `{sig.filing_date}`")
    time_str = " ｜ ".join(time_parts) if time_parts else "近期窗口"

    link_str = f" · [查看SEC原文]({sig.sec_url})" if sig.sec_url else ""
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
        f"> 更新时间：`{bundle.generated_at}` ｜ 摘要引擎：`{engine_tag}`",
        "",
        "### 📡 本期数据扫描仪表盘",
        f"- 🗓️ **数据窗口**：{window_str}",
        f"- 🧾 **SEC 公告**：Form 4 `{bundle.stats.get('form4_parsed', 0)}` 份 ｜ 13D/13G `{bundle.stats.get('sc13_parsed', 0)}` 份 ｜ 8-K 重大事项 `{bundle.stats.get('form8k_signals', 0)}` 条",
        f"- 🎯 **命中统计**：自选池 `{bundle.stats.get('watchlist_hits', 0)}` ｜ 非自选高共识 `{bundle.stats.get('non_watchlist_consensus', 0)}` ｜ 机会 `{bundle.stats.get('opportunities', 0)}` ｜ 风险 `{bundle.stats.get('risks', 0)}`",
    ]
    if bundle.vix_snapshot:
        v = bundle.vix_snapshot
        lines.append(
            f"- 🌡️ **宏观恐慌温度计 (VIX)**：`{v.get('close')}`（日涨跌 `{v.get('day_change_pct', 0):+.2f}%`，**{v.get('regime', '')}**，20日分位 `{v.get('pct_rank_20d', 0):.0f}%`，数据 `{v.get('date', '')}`）"
        )
    if bundle.options_sentiment:
        o = bundle.options_sentiment
        lines.append(
            f"- ⚖️ **期权情绪温度计 (Put/Call)**：`{o.get('pcr')}`（5日均值 `{o.get('ma5_pcr')}`，**{o.get('regime', '')}**，来源 `{o.get('source', '')}`）"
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
            else:
                lines.append("  - 🧾 **最新 Form 4**：近180天暂无高管买卖申报")
            f144_list = prof.get("form144_latest", [])
            if f144_list:
                for item in f144_list:
                    lines.append(f"  - 📋 **最新 Form 144（限售股/拟减持）**：{item}")
            else:
                lines.append("  - 📋 **最新 Form 144（限售股/拟减持）**：近90天暂无新增减持申报")
            sc_list = prof.get("sc13_latest", [])
            if sc_list:
                for item in sc_list:
                    lines.append(f"  - 🏛️ **最新 13D/13G**：{item}")
            else:
                lines.append("  - 🏛️ **最新 13D/13G**：近90天暂无新增举牌/大股东5%+变更")
            f13_list = prof.get("f13_latest", [])
            if f13_list:
                lines.append(f"  - 🏦 **最新 13F 对冲基金**：{' ； '.join(f13_list)}")
            etf_line = prof.get("etf_summary", "")
            lines.append(f"  - 📈 **主动 ETF (ARK)**：{etf_line}")
        lines.append("")

    lines.append("### 📌 1. 自选池异动（本窗口新增信号）")
    if bundle.watchlist_signals:
        for sig in bundle.watchlist_signals[:10]:
            lines.extend(_format_signal_card(sig))
    else:
        lines.append("- ✅ 本窗口内自选池暂无高优非计划性异动或大股东举牌，整体平稳。")
    lines.append("")

    seen_in_consensus: set[str] = set()
    lines.append("### 🔥 2. 非自选高共识雷达（多人/多机构同步动作）")
    if bundle.non_watchlist_consensus:
        for sig in bundle.non_watchlist_consensus[:5]:
            seen_in_consensus.add(sig.ticker)
            lines.extend(_format_signal_card(sig))
    else:
        lines.append("- 暂无非自选标的触发跨机构/多内部人同步共振。")
    lines.append("")

    lines.append("### 🟢 3. 重点机会信号（13D 举牌 / 主动买入）")
    opp_items = [s for s in bundle.opportunity_signals if s.ticker not in seen_in_consensus]
    shown_opp: set[str] = set()
    opp_count = 0
    for sig in opp_items:
        if sig.ticker in shown_opp:
            continue
        shown_opp.add(sig.ticker)
        lines.extend(_format_signal_card(sig))
        opp_count += 1
        if opp_count >= 5:
            break
    if opp_count == 0:
        lines.append("- 今日暂无新增高质量主动买入或维权举牌信号。")
    lines.append("")

    lines.append("### 🔴 4. 重点风险预警（非 10b5-1 临时减持 / 撤退）")
    risk_items = [s for s in bundle.risk_signals if s.ticker not in seen_in_consensus]
    shown_risk: set[str] = set()
    risk_count = 0
    for sig in risk_items:
        if sig.ticker in shown_risk:
            continue
        shown_risk.add(sig.ticker)
        lines.extend(_format_signal_card(sig))
        risk_count += 1
        if risk_count >= 5:
            break
    if risk_count == 0:
        lines.append("- 今日暂无新增高危大额抛售信号。")
    lines.append("")

    if bundle.elite_13f_alerts:
        lines.append("### 🏛️ 5. 顶级机构季报（SEC 13F-HR）新发布提醒")
        for sig in bundle.elite_13f_alerts[:5]:
            lines.extend(_format_signal_card(sig))
        lines.append("")

    if bundle.etf_deltas:
        lines.append("### 📈 6. 主动管理 ETF 持仓股数变化（T vs T-1 对比）")
        for d in bundle.etf_deltas[:10]:
            arrow = "🟢 [加仓]" if d.delta_shares > 0 else "🔴 [减仓]"
            if d.action == "NEW":
                arrow = "🆕 [新建仓]"
            elif d.action == "EXIT":
                arrow = "🚨 [清仓]"
            lines.append(f"- {arrow} **主动ETF {d.etf}** → **{_display_ticker(d.ticker, d.company)}**")
            lines.append(f"  - 📅 **调仓日期**：`{d.date or '最新交易日'}` ｜ 📦 **变动**：`{d.delta_shares:+,.0f} 股`（约 `${abs(d.est_flow_usd):,.0f}`，权重 `{d.weight_curr:.2f}%`）")
        lines.append("")

    if bundle.ark_trades:
        latest_ark_dt = max((str(t.get("date") or "") for t in bundle.ark_trades), default="")
        recent_trades = [t for t in bundle.ark_trades if str(t.get("date") or "") == latest_ark_dt] if latest_ark_dt else list(bundle.ark_trades)
        grouped_ark: dict[tuple[str, str], dict[str, object]] = {}
        for t in recent_trades:
            tk = str(t.get("ticker") or "").upper()
            direction = str(t.get("direction") or "").strip().title() or "Buy"
            key = (direction, tk)
            bucket = grouped_ark.setdefault(
                key,
                {"ticker": tk, "company": str(t.get("company") or ""), "direction": direction, "total_shares": 0.0, "funds": []},
            )
            sh = float(t.get("shares") or 0.0)
            bucket["total_shares"] = float(bucket["total_shares"]) + sh
            funds_list: list[tuple[str, float, float]] = bucket["funds"]  # type: ignore[assignment]
            funds_list.append((str(t.get("etf") or ""), sh, float(t.get("etf_percent") or 0.0)))

        grouped_rows = sorted(
            grouped_ark.values(),
            key=lambda r: (1 if r["direction"] == "Buy" else 0, len(r["funds"]), float(r["total_shares"])),  # type: ignore[arg-type]
            reverse=True,
        )
        lines.append(f"### 📈 主动管理 ETF 最新官方交易汇总（ARK 全基金 · `{latest_ark_dt or '最近交易日'}`）")
        for r in grouped_rows[:20]:
            is_buy = r["direction"] == "Buy"
            funds_list = r["funds"]  # type: ignore[assignment]
            n_funds = len(funds_list)
            badge = f"🟢 [买入 · {n_funds}只ETF齐买]" if (is_buy and n_funds >= 2) else ("🟢 [买入 · 主动ETF]" if is_buy else f"🔴 [卖出 · {n_funds}只ETF]")
            detail = " / ".join(f"{f} `{s:,.0f}`股({w:.2f}%)" for f, s, w in funds_list)
            lines.append(f"- {badge} **{_display_ticker(str(r['ticker']), str(r['company']))}** ｜ 合计 **`{float(r['total_shares']):,.0f}` 股**（{detail}）")
        lines.append("")

    lines.append("---")
    lines.append("*已过滤：10b5-1 预设自动减持、股权激励/扣税、被动指数巨头例行 13G、及纯并购换股型 13D。*")
    return "\n".join(lines)


def render_fast_alert_markdown(bundle: AnalysisBundle, min_score: int = 85) -> str:
    """Render ultra-concise <1s fast-channel alert for P0 intraday events (bypasses LLM latency)."""
    candidates: list[SmartSignal] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    for sig in (
        bundle.watchlist_signals
        + bundle.non_watchlist_consensus
        + bundle.risk_signals
        + bundle.opportunity_signals
    ):
        threshold = 70 if sig.is_watchlist else min_score
        if sig.score < threshold:
            continue
        key = (sig.source, sig.ticker, sig.actor, sig.event_date)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        candidates.append(sig)

    candidates.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
    lines: list[str] = [
        "# ⚡ 美股聪明钱极速快讯（直发快通道）",
        f"> 触发时间：`{bundle.generated_at}` ｜ 摘要引擎：`极速直发模板 (<1s)`",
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
        lines.append(f"- {emoji} **{_display_ticker(sig.ticker, sig.company)}** ｜ `[{sig.action_label} · {badge}]`（分值 `{sig.score}`）")
        lines.append(f"  - 👤 {sig.actor} ｜ 📅 `{sig.event_date or sig.filing_date}`")
        lines.append(f"  - 📝 {sig.summary}{link}")

    if not candidates:
        lines.append("- 本窗口暂无达到 P0 阈值的突发异动。")
    return "\n".join(lines)


def _build_llm_prompt(raw_digest: str) -> str:
    return (
        "你是一位华尔街资深买方投研总监，正在给一位用**手机微信**看简报的美股投资者写每日早报（核心关注：NVDA英伟达、MU美光、SPCX SpaceX、TSLA特斯拉、QQQ、VOO、SNDK闪迪）。\n"
        "下面是刚刚从 SEC EDGAR（Form 4、Schedule 13D/13G）与主动管理 ETF 抓取并去噪后的结构化事实数据：\n\n"
        f"{raw_digest}\n\n"
        "请你**严格遵守以下内容、翻译与排版规范**，生成一份有深度、有判断、一眼看懂的中文买方简报：\n"
        "1. **绝对禁止使用 Markdown 表格**（不要出现 `|---|---|`），全部使用**可视化分组卡片（Emoji 标签 + 简洁项目符号）**。\n"
        "2. **彻底中文化（绝不留英文职位/英文公司名）**：\n"
        "   - 每只美股必须写成 **`代码`（中文公司名 · 一句话主营业务）**。\n"
        "   - **所有人物职务必须翻译成地道中文**（例如 `VP, Chief Accounting Officer` 必须写成 `副总裁兼首席会计官`，绝不能写成 `CFO` 或留英文；`EVP, President Real Estate` 写成 `地产业务执行副总裁`；`Group Pres, EMEA` 写成 `欧非中东区总裁`；`General Counsel` 写成 `法务长`；`COO` 写成 `首席运营官`）。\n"
        "3. **自动忽略纯“财务背景板”噪音**：\n"
        "   - 不要把扣税抵股、股权授予、零元信托赠与、内部股权类别转换（J类）或贝莱德/先锋的例行持仓拿来占篇幅；只聚焦**二级市场真实买卖（P/S）**、**外部专业基金举牌（13D/13G）**和**主动 ETF 调仓**。\n"
        "   - 注：`10b5-1` 是提前几个月签好的自动定投/定卖计划（不代表高管临时看空）；`非10b5-1` 才是高管临时手动下单（信号强度远高于计划单），请在解读中自然点出含义。\n"
        "   - **严禁拿过时旧闻做当下定性**：若某只标的近90天没有新的 13D/13G，**必须优先看最新季报 13F 对冲基金动向（如 11月中旬刚披露的 Q3 13F 增减仓数据）、最新 Form 4 与 Form 144 拟减持申报（尤其能捕捉前高管/关联方不报 Form 4 时的减持动作）**，写清披露日与较上季增减幅。\n"
        "4. **必须包含以下 4 个核心板块，每个板块都要带“专业解读”，而不仅仅是罗列数字**：\n"
        "   - **🎯 一、 重点三巨头与自选池现状深度解读（`NVDA` / `MU` / `SPCX` / `SNDK` 等）**：\n"
        "     - 每只标的一定要写出**最新 Form 4 买卖（精确交易日与披露日）+ 最新 Form 144 拟减持（若有，注明是否10b5-1）+ 最新 13D/13G（若有）+ 最新 13F 对冲基金增减仓（标明披露日及较上季变化%）+ 最新 ARK 持仓/调仓**；\n"
        "     - **每只下方必须紧跟一句 `🧭 买方定性`**：说明内部稳不稳、是不是真看空信号、机构和内部人是否出现分歧、当前应该如何应对（如分批观察还是短线谨慎）。\n"
        "   - **🔥 二、 全市场板块怎么挑着看（避雷样本 vs 真正机会线索）**：\n"
        "     - **🔴 重点避雷样本（最多 Top 3）**：如多人同日非计划协同清仓（列出主要高管中文职务与清仓/减持比例，如 100%清仓）或高层大比例临时套现（写出人物中文职务、交易日/披露日、套现金额与减持占比，并点评为什么危险），附 `[原文](url)`。\n"
        "     - **🟢 值得留意的机会线索（最多 Top 3）**：**必须优先挑选有顶级专业/垂直基金背书的信号（板块 2 的多方共识如 OrbiMed 奥博资本、RA Capital，或真正首次新进 13D 举牌）**，不要让老股东例行 `13D/A` 控盘微调霸占前排（老股东微调统一一句话带过提醒勿盲目跟风即可），附 `[原文](url)`。\n"
        "   - **📈 三、 主动 ETF（ARK）今日主线动向**：**必须覆盖全部 ARK 基金（ARKK/ARKW/ARKQ/ARKG/ARKF/ARKX）的汇总买卖明细**（例如多只基金齐买同一标的一定要写出合计股数与涉及哪几只基金，同时列出主要卖出方向），并用一句话总结资金正在“卖什么旧板块、买什么新主线”。\n"
        "   - **🧭 四、 结尾买方行动总结（必须完整保留在最后）**：用 4～5 条极简要点收尾，给 `NVDA`、`MU`、`SPCX`、`SNDK` 以及今日全市场风险/机会各下一句明确操作定调。\n"
        "5. 严格忠于原始数据中的数字、日期和 URL，**绝不编造任何未给出的数字或链接**；控制总字数在 **1500～2300 中文字**，确保完整收尾不被截断。\n"
    )


def _call_gemini(prompt: str, api_key: str, timeout: int = 25) -> str:
    models = ["gemini-3.8-flash", "gemini-2.5-flash"]
    last_err: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(str(p.get("text", "")) for p in parts).strip()
                if text:
                    return f"> 摘要引擎：`Gemini ({model})`\n\n{text}"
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
                {"role": "system", "content": "你是严谨的美股机构买方分析师，严格按照结构化卡片模板输出完整、精炼、绝不截断的中文研究简报。"},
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
                    return f"> 摘要引擎：`DeepSeek ({model})`\n\n{text}"
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            last_err = exc
            continue
    raise RuntimeError(f"All DeepSeek models failed: {last_err}")


def summarize_with_fallback(
    bundle: AnalysisBundle,
    mode: str = "daily",
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    enable_llm: bool = True,
) -> tuple[str, str]:
    """Generate final Markdown summary using Gemini -> DeepSeek -> Visual Card Template."""
    raw_md = render_fallback_markdown(bundle, mode=mode, engine_tag="默认模板兜底")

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
    if not enable_llm or not has_meaningful_events:
        return raw_md, "template"

    g_key = (gemini_key if gemini_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    d_key = (deepseek_key if deepseek_key is not None else os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    prompt = _build_llm_prompt(raw_md)

    if g_key:
        try:
            return _call_gemini(prompt, g_key), "gemini"
        except Exception as exc:  # noqa: BLE001
            print(f"[LLM] Gemini failed, falling back to DeepSeek: {exc}", file=sys.stderr)

    if d_key:
        try:
            return _call_deepseek(prompt, d_key), "deepseek"
        except Exception as exc:  # noqa: BLE001
            print(f"[LLM] DeepSeek failed, falling back to deterministic template: {exc}", file=sys.stderr)

    return raw_md, "template"
