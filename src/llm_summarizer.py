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
        f"- 🧾 **SEC 公告**：Form 4 高管交易 `{bundle.stats.get('form4_parsed', 0)}` 份 ｜ 13D/13G 大股东举牌 `{bundle.stats.get('sc13_parsed', 0)}` 份",
        f"- 🎯 **命中统计**：自选池 `{bundle.stats.get('watchlist_hits', 0)}` ｜ 非自选高共识 `{bundle.stats.get('non_watchlist_consensus', 0)}` ｜ 机会 `{bundle.stats.get('opportunities', 0)}` ｜ 风险 `{bundle.stats.get('risks', 0)}`",
        "",
    ]

    if bundle.spotlight_profiles:
        lines.append("### 🎯 重点三巨头最新官方档案（NVDA · MU · SPCX｜含精确日期）")
        for prof in bundle.spotlight_profiles:
            tk = prof["ticker"]
            lines.append(f"- **{_display_ticker(tk, prof.get('company', ''))}**")
            f4_list = prof.get("form4_latest", [])
            if f4_list:
                for item in f4_list:
                    lines.append(f"  - 🧾 **最新 Form 4**：{item}")
            else:
                lines.append("  - 🧾 **最新 Form 4**：近180天暂无高管买卖申报")
            sc_list = prof.get("sc13_latest", [])
            if sc_list:
                for item in sc_list:
                    lines.append(f"  - 🏛️ **最新 13D/13G**：{item}")
            else:
                lines.append("  - 🏛️ **最新 13D/13G**：近1年暂无新增举牌/大股东5%+变更")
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
        for d in bundle.etf_deltas[:8]:
            arrow = "🟢 [加仓]" if d.delta_shares > 0 else "🔴 [减仓]"
            if d.action == "NEW":
                arrow = "🆕 [新建仓]"
            elif d.action == "EXIT":
                arrow = "🚨 [清仓]"
            lines.append(f"- {arrow} **主动ETF {d.etf}** → **{_display_ticker(d.ticker, d.company)}**")
            lines.append(f"  - 📅 **调仓日期**：`{d.date or '最新交易日'}` ｜ 📦 **变动**：`{d.delta_shares:+,.0f} 股`（约 `${abs(d.est_flow_usd):,.0f}`，权重 `{d.weight_curr:.2f}%`）")
        lines.append("")
    elif bundle.ark_trades:
        lines.append("### 📈 6. 主动管理 ETF 最新官方交易日志（ARK 公开披露）")
        for t in bundle.ark_trades[:8]:
            is_buy = str(t.get("direction", "")).lower() == "buy"
            badge = "🟢 [买入 · 主动ETF]" if is_buy else "🔴 [卖出 · 主动ETF]"
            tk = str(t.get("ticker") or "")
            co = str(t.get("company") or "")
            lines.append(f"- {badge} **{t.get('etf')}** → **{_display_ticker(tk, co)}**")
            lines.append(f"  - 📅 **交易日期**：`{t.get('date') or '最近交易日'}` ｜ 📦 **变动**：`{float(t.get('shares') or 0):,.0f} 股`（占基金 `{float(t.get('etf_percent') or 0):.2f}%`）")
        lines.append("")

    lines.append("---")
    lines.append("*已过滤：10b5-1 预设自动减持、股权激励/扣税、被动指数巨头例行 13G、及纯并购换股型 13D。*")
    return "\n".join(lines)


def _build_llm_prompt(raw_digest: str) -> str:
    return (
        "你是一位华尔街资深买方投研总监，正在给一位用**手机微信**看简报的美股投资者写每日早报（核心关注：NVDA英伟达、MU美光、SPCX SpaceX、TSLA特斯拉、QQQ、VOO、SNDK闪迪）。\n"
        "下面是刚刚从 SEC EDGAR（Form 4、Schedule 13D/13G、13F-HR）与主动管理 ETF 抓取并去噪后的结构化事实数据：\n\n"
        f"{raw_digest}\n\n"
        "请你**严格遵守以下排版与内容规范**整理输出中文 Markdown 报告：\n"
        "1. **绝对禁止使用 Markdown 表格**（不要出现 `|---|---|`），全部使用**可视化分组卡片（Emoji 标签 + 项目符号嵌套）**。\n"
        "2. **必须完整保留【🎯 重点三巨头最新官方档案（NVDA · MU · SPCX）】板块**，逐一写清三只股票各自的 **最新 Form 4 公告、最新 13D/13G 举牌、以及最新主动 ETF (ARK) 持仓/买卖**，每条都必须保留精确的`交易日 / 披露日 / ETF持仓日`和具体数字，不能遗漏。\n"
        "3. **全市场每条异动信号必须标出这 5 个要素**：\n"
        "   - **方向与来源标签**：如 `🟢 [买入 · SEC Form 4]`、`🟢 [举牌 · SEC 13D]`、`🔴 [非计划卖出 · SEC Form 4]`、`🟢 [买入 · 主动ETF]`\n"
        "   - **中文公司名 + 行业**：格式统一为 **`代码`（中文公司名 · 一句话主营业务）**\n"
        "   - **主体身份**：高管姓名与职务 / 机构名称\n"
        "   - **明确时间**：写出具体`交易日/调仓日`与`SEC披露日`（只写数据中有的日期，绝不编造）\n"
        "   - **仓位变动明细**：股数、金额、比例变动 + 内联 `[查看SEC原文](url)`\n"
        "4. **控制篇幅防截断**：各全市场板块（非自选高共识 / 重点机会 / 重点风险）每块只精选**最重磅的 Top 3**，同一只股票不在多处重复；确保总篇幅完整收尾、**绝不在中途被截断**（总字数约 1400～2200 中文字）。\n"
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
