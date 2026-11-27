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


def _format_signal_line(sig: SmartSignal) -> str:
    link = f" ([SEC原文]({sig.sec_url}))" if sig.sec_url else ""
    return f"- **`{sig.ticker}`**｜{sig.actor}：{sig.summary}{link}"


def render_fallback_markdown(bundle: AnalysisBundle, mode: str = "daily", engine_tag: str = "默认模板兜底") -> str:
    """Deterministic local Markdown report used as Tier-3 fallback or raw context for LLMs."""
    title_prefix = "⚡ 美股聪明钱盘中异动快报" if mode == "intraday" else "📊 美股聪明钱每日汇总早报"
    lines: list[str] = [
        f"# {title_prefix}",
        f"> 更新时间：`{bundle.generated_at}` ｜ 摘要引擎：`{engine_tag}`",
        f"> 本次扫描：Form 4 `{bundle.stats.get('form4_parsed', 0)}` 份 · 13D/13G `{bundle.stats.get('sc13_parsed', 0)}` 份 · 主动ETF变动 `{bundle.stats.get('etf_deltas', 0)}` 条",
        "",
    ]

    lines.append("## 1. 📌 自选池动态（NVDA / TSLA / QQQ核心权重 / VOO / SNDK / SPCX / MU）")
    if bundle.watchlist_signals:
        for sig in bundle.watchlist_signals[:12]:
            lines.append(_format_signal_line(sig))
    else:
        lines.append("- 本窗口内自选池暂无高优非计划性异动或大股东权益变更。")
    lines.append("")

    lines.append("## 2. 🔥 全市场「非自选高共识」雷达（多人/多机构同时加减仓）")
    if bundle.non_watchlist_consensus:
        for sig in bundle.non_watchlist_consensus[:10]:
            lines.append(_format_signal_line(sig))
    else:
        lines.append("- 本窗口内暂无非自选标的触发跨机构/多内部人高共识共振。")
    lines.append("")

    lines.append("## 3. 🟢 机会信号（13D 举牌 / 内部人集群买入 / 大佬增持）")
    if bundle.opportunity_signals:
        for sig in bundle.opportunity_signals[:10]:
            lines.append(_format_signal_line(sig))
    else:
        lines.append("- 本窗口暂无显著新增机会信号。")
    lines.append("")

    lines.append("## 4. 🔴 风险预警（非 10b5-1 临时大额减持 / 机构撤退）")
    if bundle.risk_signals:
        for sig in bundle.risk_signals[:10]:
            lines.append(_format_signal_line(sig))
    else:
        lines.append("- 本窗口暂无显著风险减持预警。")
    lines.append("")

    if bundle.elite_13f_alerts:
        lines.append("## 5. 🏛️ 顶级机构季报（13F-HR）新发布提醒")
        for sig in bundle.elite_13f_alerts[:8]:
            lines.append(_format_signal_line(sig))
        lines.append("")

    if bundle.etf_deltas:
        lines.append("## 6. 📈 主动管理 ETF 真实股数流向 Top 8（按 ΔShares × 股价）")
        for d in bundle.etf_deltas[:8]:
            arrow = "🟢" if d.delta_shares > 0 else "🔴"
            lines.append(
                f"- {arrow} **{d.etf}** `{d.action}` **`{d.ticker}`** {d.delta_shares:+,.0f} 股（约 ${abs(d.est_flow_usd):,.0f}，当前权重 {d.weight_curr:.2f}%）"
            )
        lines.append("")
    elif bundle.ark_trades:
        lines.append("## 6. 📈 主动管理 ETF 最新官方交易日志（ARK Trades）")
        for t in bundle.ark_trades[:10]:
            arrow = "🟢" if str(t.get("direction", "")).lower() == "buy" else "🔴"
            lines.append(
                f"- {arrow} **{t.get('etf')}** `{t.get('direction')}` **`{t.get('ticker')}`** {float(t.get('shares') or 0):,.0f} 股（占基金 {float(t.get('etf_percent') or 0):.2f}%｜{t.get('date')}）"
            )
        lines.append("")

    lines.append("---")
    lines.append("*提示：Form 4 已自动过滤常规股权激励/扣税及预设 10b5-1 自动计划卖单，13G 已过滤大型指数基金例行微调。*")
    return "\n".join(lines)


def _build_llm_prompt(raw_digest: str) -> str:
    return (
        "你是一位华尔街机构级买方投研总监，服务对象是一位关注美股科技与太空赛道（NVDA、TSLA、QQQ、VOO、SNDK、SPCX SpaceX、MU）的个人投资者。\n"
        "下面是刚刚从 SEC EDGAR（Form 4、Schedule 13D/13G、13F-HR）与主动管理 ETF 每日持仓抓取并去噪后的结构化事实数据：\n\n"
        f"{raw_digest}\n\n"
        "请你基于**严格忠于上述事实数字（绝不编造任何未给出的价格、比例或消息）**的原则，生成一篇适合微信 PushPlus 阅读的精炼中文 Markdown 日报：\n"
        "1. 开头用 3 句话给出今日【核心结论：重点机会 vs 重点风险提示】。\n"
        "2. 分块清晰保留：① 自选股异动解读；② 非自选股里「多人/多机构同步加仓或减仓」的重点标的提示（哪怕不在自选股里也要重点点名）；③ 机会信号与风险预警核心要点（保留 SEC 原文链接）。\n"
        "3. 如果某个区块本来就没有异动，一笔带过即可，不要凑字数。\n"
        "4. 控制总长度在 1500–2500 中文字以内，排版清爽。\n"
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
