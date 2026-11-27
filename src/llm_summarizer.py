"""3-tier LLM summarizer: Gemini (primary) -> DeepSeek (fallback) -> Deterministic Template."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

from src.analyzer import AnalysisBundle, SmartSignal
from src.http_utils import get_ssl_context


TICKER_CN_MAP: dict[str, str] = {
    "NVDA": "英伟达·AI算力芯片",
    "TSLA": "特斯拉·电动车/自动驾驶",
    "SNDK": "闪迪·NAND存储",
    "SPCX": "SpaceX·商业航天",
    "MU": "美光科技·DRAM/HBM存储",
    "QQQ": "纳指100 ETF",
    "VOO": "标普500 ETF",
    "AAPL": "苹果·消费电子",
    "MSFT": "微软·云与AI软件",
    "AMZN": "亚马逊·云与电商",
    "META": "Meta·社交与AI",
    "GOOGL": "谷歌·搜索与云",
    "GOOG": "谷歌·搜索与云",
    "AVGO": "博通·AI网络与定制芯片",
    "NFLX": "奈飞·流媒体",
    "COST": "开市客·会员零售",
    "AMD": "超威半导体·芯片",
}


def _display_ticker(ticker: str, company: str) -> str:
    cn = TICKER_CN_MAP.get(ticker.upper())
    if cn:
        return f"`{ticker}`（{cn}）"
    short_co = company[:24] if company else ""
    return f"`{ticker}`（{short_co}）" if short_co else f"`{ticker}`"


def _format_signal_line(sig: SmartSignal) -> str:
    link = f" [查看SEC原文]({sig.sec_url})" if sig.sec_url else ""
    return f"- **{_display_ticker(sig.ticker, sig.company)}**｜{sig.actor}：{sig.summary}{link}"


def render_fallback_markdown(bundle: AnalysisBundle, mode: str = "daily", engine_tag: str = "默认模板兜底") -> str:
    """Deterministic mobile-first Markdown report (no tables, deduplicated tickers)."""
    title_prefix = "⚡ 美股聪明钱盘中异动快报" if mode == "intraday" else "📊 美股聪明钱每日汇总早报"
    lines: list[str] = [
        f"# {title_prefix}",
        f"> 更新时间：`{bundle.generated_at}` ｜ 摘要引擎：`{engine_tag}`",
        "",
    ]

    lines.append("### 📌 1. 自选池动态（NVDA / TSLA / QQQ核心权重 / VOO / SNDK / SPCX / MU）")
    if bundle.watchlist_signals:
        for sig in bundle.watchlist_signals[:10]:
            lines.append(_format_signal_line(sig))
    else:
        lines.append("- 今日自选池无高优非计划性异动，整体平稳。")
    lines.append("")

    seen_in_consensus: set[str] = set()
    lines.append("### 🔥 2. 非自选高共识雷达（多人/多机构同步动作）")
    if bundle.non_watchlist_consensus:
        for sig in bundle.non_watchlist_consensus[:6]:
            seen_in_consensus.add(sig.ticker)
            lines.append(_format_signal_line(sig))
    else:
        lines.append("- 今日暂无非自选标的触发跨机构/多内部人同步共振。")
    lines.append("")

    lines.append("### 🟢 3. 重点机会信号（Top 6，已剔除重复）")
    opp_items = [s for s in bundle.opportunity_signals if s.ticker not in seen_in_consensus]
    shown_opp: set[str] = set()
    opp_count = 0
    for sig in opp_items:
        if sig.ticker in shown_opp:
            continue
        shown_opp.add(sig.ticker)
        lines.append(_format_signal_line(sig))
        opp_count += 1
        if opp_count >= 6:
            break
    if opp_count == 0:
        lines.append("- 今日暂无新增高质量主动买入或维权举牌信号。")
    lines.append("")

    lines.append("### 🔴 4. 重点风险预警（Top 6，非计划性减持/撤退）")
    risk_items = [s for s in bundle.risk_signals if s.ticker not in seen_in_consensus]
    shown_risk: set[str] = set()
    risk_count = 0
    for sig in risk_items:
        if sig.ticker in shown_risk:
            continue
        shown_risk.add(sig.ticker)
        lines.append(_format_signal_line(sig))
        risk_count += 1
        if risk_count >= 6:
            break
    if risk_count == 0:
        lines.append("- 今日暂无新增高危大额抛售信号。")
    lines.append("")

    if bundle.elite_13f_alerts:
        lines.append("### 🏛️ 5. 顶级机构季报（13F-HR）发布提醒")
        for sig in bundle.elite_13f_alerts[:5]:
            lines.append(_format_signal_line(sig))
        lines.append("")

    if bundle.etf_deltas:
        lines.append("### 📈 6. 主动 ETF 真实资金流向 Top 6（按股数变化）")
        for d in bundle.etf_deltas[:6]:
            arrow = "🟢" if d.delta_shares > 0 else "🔴"
            lines.append(
                f"- {arrow} **{d.etf}** `{d.action}` **{_display_ticker(d.ticker, d.company)}** {d.delta_shares:+,.0f} 股（约 ${abs(d.est_flow_usd):,.0f}，权重 {d.weight_curr:.2f}%）"
            )
        lines.append("")
    elif bundle.ark_trades:
        lines.append("### 📈 6. 主动 ETF 最新交易（ARK Trades）")
        for t in bundle.ark_trades[:6]:
            arrow = "🟢" if str(t.get("direction", "")).lower() == "buy" else "🔴"
            tk = str(t.get("ticker") or "")
            co = str(t.get("company") or "")
            lines.append(
                f"- {arrow} **{t.get('etf')}** `{t.get('direction')}` **{_display_ticker(tk, co)}** {float(t.get('shares') or 0):,.0f} 股（占基金 {float(t.get('etf_percent') or 0):.2f}%）"
            )
        lines.append("")

    lines.append("---")
    lines.append("*已过滤：10b5-1 预设减持、股权激励扣税、被动指数巨头例行 13G、及纯并购换股型 13D。*")
    return "\n".join(lines)


def _build_llm_prompt(raw_digest: str) -> str:
    return (
        "你是一位华尔街资深买方投研总监，正在给一位使用**手机微信**阅读简报的美股投资者写每日早报（核心自选：NVDA英伟达、TSLA特斯拉、QQQ纳指100、VOO标普500、SNDK闪迪、SPCX SpaceX、MU美光）。\n"
        "下面是刚刚从 SEC EDGAR 与主动管理 ETF 抓取并去噪后的结构化事实数据：\n\n"
        f"{raw_digest}\n\n"
        "请你**严格遵守以下排版与内容规则**输出中文 Markdown 报告（重点追求手机上 30 秒一眼看清）：\n"
        "1. **绝对禁止使用任何 Markdown 表格**（不要出现 `|---|---|`），全篇统一使用**简洁的项目符号列表（`- `）**！\n"
        "2. **每只美股代码都必须写上中文名和主营行业**：格式统一为 **`代码`（中文公司名 · 一句话主营业务）**，例如 **`ZIM`（以星航运 · 全球集装箱海运）**、**`ZBH`（捷迈邦美 · 骨科医疗器械）**、**`LTH`（Life Time · 美国连锁高端健身）**；绝不能只丢一个英文代码或英文公司名。\n"
        "3. **同一只股票不要在多个板块重复出现**：如果在“非自选高共识”已经重点写了某只股票，下面的“风险预警”或“机会信号”就不要再重复写同一只，改列其他标的，每块最多精选 **3～5 条**。\n"
        "4. **链接内联紧跟在条目末尾**：把 `[SEC原文](url)` 直接放在该条目的最后，不要把一堆链接单独堆在板块底部。\n"
        "5. **固定 4 段极简结构**（没有异动的板块一行带过）：\n"
        "   - **💡 今日核心结论**：2～3 句话说清“自选池今天安不安全 + 全市场最值得盯的 1 个机会和 1 个风险”。\n"
        "   - **📌 1. 自选池动态**：只写有真实动作的标的；无高优异动直接一句话说明。\n"
        "   - **🔥 2. 重点机会（含非自选高共识）**：标明谁买、买多少比例/金额、是不是二级市场主动买入（若是并购换股直接跳过或点明折扣）。\n"
        "   - **⚠️ 3. 重点风险（非 10b5-1 临时抛售 / 撤退）**：标明高管职务、减持金额与占个人持股比例（如 `-100%` 清仓或 `-32.9%`），用一句话点出风险点。\n"
        "6. 严格忠于上述数据中的数字与链接，**绝不编造未给出的数字或 URL**，总字数控制在 900～1500 中文字。\n"
    )


def _call_gemini(prompt: str, api_key: str, timeout: int = 25) -> str:
    models = ["gemini-3.8-flash", "gemini-2.5-flash"]
    last_err: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048},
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
                {"role": "system", "content": "你是严谨的美股机构买方分析师，只陈述已给事实数据并提炼清晰的风险与机会。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 2048,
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
    """Generate final Markdown summary using Gemini -> DeepSeek -> Deterministic Template."""
    raw_md = render_fallback_markdown(bundle, mode=mode, engine_tag="默认模板兜底")

    has_meaningful_events = any(
        (
            bundle.watchlist_signals,
            bundle.non_watchlist_consensus,
            bundle.opportunity_signals,
            bundle.risk_signals,
            bundle.elite_13f_alerts,
            bundle.etf_deltas,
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
