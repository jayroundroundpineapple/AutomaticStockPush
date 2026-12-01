"""China A-share Markdown card renderer, <1s fast-channel alert, and 3-tier LLM summarizer."""

from __future__ import annotations

import os
import sys

from src.analyzer import SmartSignal
from src.cn_analyzer import CnAnalysisBundle, _fmt_cny
from src.llm_summarizer import _call_deepseek, _call_gemini


def _cn_emoji(sig: SmartSignal) -> str:
    if sig.signal_type == "RISK":
        return "🔴"
    if sig.signal_type == "CONSENSUS":
        return "🔥"
    return "🟢"


def _format_cn_card(sig: SmartSignal) -> list[str]:
    emoji = _cn_emoji(sig)
    link = f" · [查看详情]({sig.sec_url})" if sig.sec_url else ""
    return [
        f"- {emoji} **[{sig.action_label} · {sig.source_label}]** **`{sig.ticker}`（{sig.company}）**",
        f"  - 👤 **主体**：{sig.actor}",
        f"  - 📅 **日期**：`{sig.event_date or sig.filing_date}`",
        f"  - 📝 **详情**：{sig.summary}{link}",
    ]


def render_cn_fallback_markdown(bundle: CnAnalysisBundle, mode: str = "daily", engine_tag: str = "默认模板兜底") -> str:
    title_prefix = "⚡ A股聪明钱盘中异动快报" if mode == "intraday" else "📊 A股聪明钱每日汇总晚报"
    lines: list[str] = [
        f"# {title_prefix}",
        f"> 更新时间：`{bundle.generated_at}` ｜ 摘要引擎：`{engine_tag}`",
        "",
        "### 📡 本期 A 股数据扫描仪表盘",
        f"- 🧾 **扫描规模**：公告 `{bundle.stats.get('notices_scanned', 0)}` ｜ 增减持 `{bundle.stats.get('holder_rows', 0)}` ｜ 龙虎榜机构 `{bundle.stats.get('lhb_rows', 0)}` ｜ 大宗交易 `{bundle.stats.get('block_rows', 0)}`",
        f"- 🎯 **命中统计**：自选池 `{bundle.stats.get('watchlist_hits', 0)}` ｜ 机构共识 `{bundle.stats.get('non_watchlist_consensus', 0)}` ｜ 机会 `{bundle.stats.get('opportunities', 0)}` ｜ 风险 `{bundle.stats.get('risks', 0)}`",
        "",
    ]

    lines.append("### 🎯 一、A股自选池异动")
    if bundle.watchlist_signals:
        for sig in bundle.watchlist_signals[:10]:
            lines.extend(_format_cn_card(sig))
    else:
        names = "、".join(f"`{s['code']}`({s['name']})" for s in bundle.core_stocks[:8])
        lines.append(f"- ✅ 本窗口内自选池（{names or '默认池'}）暂无高优增减持、机构龙虎榜或重大风险公告，整体平稳。")
    lines.append("")

    lines.append("### 🔥 二、全市场：避雷样本 vs 机构机会线索")
    lines.append("#### 🔴 重点避雷样本（Top 3）")
    if bundle.risk_signals:
        shown: set[str] = set()
        cnt = 0
        for sig in bundle.risk_signals:
            if sig.ticker in shown:
                continue
            shown.add(sig.ticker)
            lines.extend(_format_cn_card(sig))
            cnt += 1
            if cnt >= 3:
                break
    else:
        lines.append("- 本期暂无高危立案、大幅折价大宗或清仓式减持信号。")
    lines.append("")

    lines.append("#### 🟢 值得留意的机构机会线索（Top 3）")
    opp_pool = bundle.non_watchlist_consensus + bundle.opportunity_signals
    if opp_pool:
        shown_o: set[str] = set()
        cnt_o = 0
        for sig in opp_pool:
            if sig.ticker in shown_o:
                continue
            shown_o.add(sig.ticker)
            lines.extend(_format_cn_card(sig))
            cnt_o += 1
            if cnt_o >= 3:
                break
    else:
        lines.append("- 本期暂无高共识机构龙虎榜买入或大额增持回购信号。")
    lines.append("")

    if bundle.etf_flows:
        lines.append("### 📈 三、核心宽基与行业 ETF 资金流向")
        for f in bundle.etf_flows:
            flow_txt = (
                f"估算净申购 **+{_fmt_cny(f.est_flow_cny)}**"
                if f.est_flow_cny > 0
                else (f"估算净赎回 **{_fmt_cny(f.est_flow_cny)}**" if f.est_flow_cny < 0 else "份额持平/首日建基线")
            )
            lines.append(
                f"- **`{f.code}` {f.name}**（{f.role}）：现价 `¥{f.price:.3f}`（`{f.change_pct:+.2f}%`）｜ 成交 `{_fmt_cny(f.turnover_cny)}` ｜ {flow_txt}"
            )
        lines.append("")

    lines.append("---")
    lines.append("*已过滤：普通游资单席位一日游、低折价小额大宗及常规程序性公告；本报告与美股通道完全独立播报。*")
    return "\n".join(lines)


def render_cn_fast_alert_markdown(bundle: CnAnalysisBundle, min_score: int = 85) -> str:
    """Render ultra-concise <1s fast-channel alert for A-share P0 intraday notices/events."""
    candidates: list[SmartSignal] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for sig in (
        bundle.watchlist_signals
        + bundle.non_watchlist_consensus
        + bundle.risk_signals
        + bundle.opportunity_signals
    ):
        threshold = 70 if sig.is_watchlist else min_score
        if sig.score < threshold:
            continue
        key = (sig.source, sig.ticker, sig.summary[:30])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        candidates.append(sig)

    candidates.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
    lines: list[str] = [
        "# ⚡ A股聪明钱极速快讯（直发快通道）",
        f"> 触发时间：`{bundle.generated_at}` ｜ 摘要引擎：`极速直发模板 (<1s)`",
        "",
    ]
    for sig in candidates[:8]:
        emoji = _cn_emoji(sig)
        link = f" · [查看详情]({sig.sec_url})" if sig.sec_url else ""
        lines.append(f"- {emoji} **`{sig.ticker}`（{sig.company}）** ｜ `[{sig.action_label} · {sig.source_label}]`（分值 `{sig.score}`）")
        lines.append(f"  - 📝 {sig.summary}{link}")
    if not candidates:
        lines.append("- 本窗口暂无达到 P0 阈值的 A 股突发异动。")
    return "\n".join(lines)


def _build_cn_llm_prompt(raw_digest: str) -> str:
    return (
        "你是一位资深 A 股机构买方投研总监，正在给一位用**手机微信**看简报的投资者写《A股聪明钱每日汇总》（与美股完全分开播报）。\n"
        "下面是刚刚从东方财富数据中心与上市公司公告抓取并去噪后的结构化事实数据：\n\n"
        f"{raw_digest}\n\n"
        "请严格遵守以下排版与内容规范：\n"
        "1. **绝对禁止使用 Markdown 表格**（不要出现 `|---|---|`），全部使用 Emoji 标签 + 简洁卡片项目符号。\n"
        "2. 严格保留固定四大板块：\n"
        "   - **🎯 一、A股自选池现状深度解读**（逐只点出本窗口有无增减持/龙虎榜/大宗/公告，并附一句 `🧭 买方定性`）\n"
        "   - **🔥 二、全市场：避雷样本（Top 3） vs 机会线索（Top 3）**（点明高折价大宗、立案/减持风险以及多机构龙虎榜共振买入逻辑，保留原文链接）\n"
        "   - **📈 三、核心 ETF 资金流与市场主线**（结合沪深300/A500/科创50/创业板/半导体/AI/红利 ETF 成交与净申赎，一句话总结资金在买什么、撤什么）\n"
        "   - **🧭 四、买方行动总结**（4～5 条极简操作定调，结尾附一句非投资建议免责声明）\n"
        "3. 严格忠于原始数据中的数字、日期和链接，**绝不编造任何未给出的数字或新闻**；控制总字数在 1200～2000 中文字。\n"
    )


def summarize_cn_with_fallback(
    bundle: CnAnalysisBundle,
    mode: str = "daily",
    gemini_key: str | None = None,
    deepseek_key: str | None = None,
    enable_llm: bool = True,
) -> tuple[str, str]:
    raw_md = render_cn_fallback_markdown(bundle, mode=mode, engine_tag="默认模板兜底")
    has_events = any(
        (
            bundle.watchlist_signals,
            bundle.non_watchlist_consensus,
            bundle.opportunity_signals,
            bundle.risk_signals,
            bundle.etf_flows,
        )
    )
    if not enable_llm or not has_events:
        return raw_md, "template"

    g_key = (gemini_key if gemini_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    d_key = (deepseek_key if deepseek_key is not None else os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    prompt = _build_cn_llm_prompt(raw_md)

    if g_key:
        try:
            return _call_gemini(prompt, g_key), "gemini"
        except Exception as exc:  # noqa: BLE001
            print(f"[CN-LLM] Gemini failed, falling back to DeepSeek: {exc}", file=sys.stderr)

    if d_key:
        try:
            return _call_deepseek(prompt, d_key), "deepseek"
        except Exception as exc:  # noqa: BLE001
            print(f"[CN-LLM] DeepSeek failed, falling back to template: {exc}", file=sys.stderr)

    return raw_md, "template"
