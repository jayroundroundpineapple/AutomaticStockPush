"""Shared formatting constants & helpers enforcing 推送模板规范 v1 across US, CN, and DCA digests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

CST = timezone(timedelta(hours=8))

UNIFIED_DISCLAIMER = (
    "> ⚠️ 本简报基于公开数据自动整理，仅为信息效率工具，不构成任何投资建议；"
    "数据存在滞后与口径误差，据此操作风险自担。"
)

EMOJI_SEMANTICS: dict[str, str] = {
    "🎯": "自选池 / 重点标的",
    "🧾": "原始披露（Form 4/144/公告）",
    "🏛️": "举牌与大股东",
    "🏦": "13F 机构持仓",
    "📈": "资金流 / 持仓变化",
    "🌡️": "阈值 / 温度 / 档位",
    "🧭": "AI 或规则归纳",
    "⚠️": "风险 / 免责",
    "📌": "补充说明、边界澄清",
}

_ISO_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_ISO_MIN_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})[T\s](\d{2}:\d{2})")
_MMDD_RE = re.compile(r"\b(\d{2}-\d{2})\b")


def mmdd_from_iso(day_or_dt: str, now: datetime | None = None) -> str:
    """Return MM-DD from an ISO date/datetime string, preserving concise v1 title dates."""
    raw = str(day_or_dt or "").strip()
    m_iso = _ISO_DATE_RE.search(raw)
    if m_iso:
        return m_iso.group(1)[5:]
    m_mm = _MMDD_RE.search(raw)
    if m_mm:
        return m_mm.group(1)
    ref = (now or datetime.now(CST)).astimezone(CST)
    return ref.strftime("%m-%d")


def normalize_generated_cst(raw: str = "", now: datetime | None = None) -> str:
    """Format generation timestamp strictly as `YYYY-MM-DD HH:MM CST` (dropping seconds)."""
    text = str(raw or "").strip()
    m = _ISO_MIN_RE.search(text)
    if m:
        return f"{m.group(1)} {m.group(2)} CST"
    m_d = _ISO_DATE_RE.search(text)
    if m_d:
        ref_t = (now or datetime.now(CST)).astimezone(CST).strftime("%H:%M")
        return f"{m_d.group(1)} {ref_t} CST"
    return (now or datetime.now(CST)).astimezone(CST).strftime("%Y-%m-%d %H:%M CST")


def normalize_window(window: str = "", fallback_day: str = "", now: datetime | None = None) -> str:
    """Format lookback window strictly as `YYYY-MM-DD ~ YYYY-MM-DD`."""
    raw = str(window or "").replace("`", "").strip()
    dates = _ISO_DATE_RE.findall(raw)
    if len(dates) >= 2:
        return f"{dates[0]} ~ {dates[-1]}"
    if len(dates) == 1:
        return f"{dates[0]} ~ {dates[0]}"
    fb = _ISO_DATE_RE.search(str(fallback_day or ""))
    if fb:
        d = fb.group(1)
        return f"{d} ~ {d}"
    d = (now or datetime.now(CST)).astimezone(CST).strftime("%Y-%m-%d")
    return f"{d} ~ {d}"


def normalize_time_token(val: str = "", fallback_date: str = "", now: datetime | None = None) -> str:
    """Normalize any evidence date/time token cleanly without relative words like 近期/今日."""
    text = str(val or "").strip()
    if text and not any(bad in text for bad in ("近期", "今日", "昨天", "日内")):
        return text
    fb = _ISO_DATE_RE.search(str(fallback_date or ""))
    if fb:
        return fb.group(1)
    return (now or datetime.now(CST)).astimezone(CST).strftime("%Y-%m-%d")


def engine_label_v1(raw_engine: str) -> str:
    """Normalize engine label strictly to {Gemini|DeepSeek|规则}."""
    low = str(raw_engine or "").strip().lower()
    if "gemini" in low:
        return "Gemini"
    if "deepseek" in low:
        return "DeepSeek"
    return "规则"


def clip_text(text: str, max_chars: int) -> str:
    """Trim prose cleanly without leaving dangling separators."""
    clean = re.sub(r"\s+", " ", str(text or "").replace("\r", " ").replace("\n", " ")).strip()
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 1:
        return clean[:max_chars]
    clipped = clean[: max_chars - 1].rstrip(" 、，,;；:：·|-/(")
    return (clipped or clean[: max_chars - 1]) + "…"


def format_v1_title(emoji: str, mmdd: str, product: str, conclusion: str, *, max_conclusion: int = 24) -> str:
    """Format unified v1 title `{emoji} {MM-DD} {产品名}｜{核心结论}`."""
    head = " ".join(part for part in (emoji.strip(), mmdd.strip(), product.strip()) if part)
    tail = clip_text(conclusion, max_conclusion)
    return f"{head}｜{tail}" if tail else head


def format_v1_header(
    *,
    window: str,
    generated_at: str,
    engine: str,
    coverage: str,
    headline: str,
    now: datetime | None = None,
) -> str:
    """Format exact v1 top-3 header lines (数据窗口 / 覆盖 / 一句话)."""
    gen = normalize_generated_cst(generated_at, now=now)
    win = normalize_window(window, fallback_day=gen[:10], now=now)
    eng = engine_label_v1(engine)
    cov = clip_text(coverage or "公开披露核心池", 72)
    hl = clip_text(headline or "本窗口暂无重大新增共振信号，维持常规观察。", 40)
    return "\n".join(
        [
            f"数据窗口：{win} ｜ 生成：{gen} ｜ 引擎：{eng}",
            f"覆盖：{cov}",
            f"一句话：{hl}",
        ]
    )


def format_v1_buy_side_l5(
    *,
    watchlist_note: str,
    market_note: str,
    flow_note: str,
    discipline_note: str,
    engine: str = "规则",
) -> str:
    """Format unified L5 dimensional buyer summary (`自选/市场/资金/纪律`)."""
    eng = engine_label_v1(engine)
    return "\n".join(
        [
            f"## 🧭 买方行动总结（{eng}）",
            "",
            f"- **自选**：{watchlist_note}",
            f"- **市场**：{market_note}",
            f"- **资金**：{flow_note}",
            f"- **纪律**：{discipline_note}",
        ]
    )


def ascii_progress_bar(drawdown_pct: float, full_scale_pct: float = 20.0, width: int = 10) -> str:
    """Render an intuitive drawdown gauge such as `[███████░░░]`."""
    ratio = min(1.0, max(0.0, abs(float(drawdown_pct)) / max(1.0, float(full_scale_pct))))
    filled = int(round(ratio * width))
    if drawdown_pct < -0.1 and filled == 0:
        filled = 1
    return f"[{'█' * filled}{'░' * (width - filled)}]"


def evidence_emoji_for_source(source: str) -> str:
    """Map signal source strictly to its canonical Section 4.3 emoji."""
    src = str(source or "").upper()
    if "13F" in src:
        return "🏦"
    if "SC13" in src or "HOLDER" in src or "EXECUTIVE" in src or "CLUSTER" in src:
        return "🏛️"
    if "ARK" in src or "ETF" in src or "LHB" in src or "BLOCK" in src:
        return "📈"
    return "🧾"


def top_title_conclusion(
    opps: list[Any],
    risks: list[Any],
    *,
    fallback: str = "本窗口无重大新增异动",
) -> str:
    """Derive a concise <=18-22 char headline conclusion from top opportunity & risk signals."""
    best_opp = opps[0] if opps else None
    best_risk = risks[0] if risks else None

    def _short_sig(sig: Any) -> str:
        name = str(getattr(sig, "company", "") or "").strip()
        tk = str(getattr(sig, "ticker", "") or "").strip()
        label = str(getattr(sig, "action_label", "") or getattr(sig, "source_label", "") or "").strip()
        label = re.sub(r"[（(][^）)]*[）)]", "", label).strip()
        # Use Chinese company name when concise (A-share), otherwise ticker (US)
        disp = name if (name and any("\u4e00" <= ch <= "\u9fff" for ch in name) and len(name) <= 5) else tk
        return f"{disp}{label[:6]}" if label else disp

    if best_opp and best_risk:
        o_score = float(getattr(best_opp, "score", 0) or 0)
        r_score = float(getattr(best_risk, "score", 0) or 0)
        first, second = (best_opp, best_risk) if o_score >= r_score else (best_risk, best_opp)
        combo = f"{_short_sig(first)} · {_short_sig(second)}"
        if len(combo) <= 22:
            return combo
        return clip_text(_short_sig(first), 22)
    if best_opp:
        return clip_text(_short_sig(best_opp), 22)
    if best_risk:
        return clip_text(_short_sig(best_risk), 22)
    return fallback


def split_leading_v1_header(body: str) -> tuple[str, str]:
    """Split a rendered v1 body into (leading title+top-3 header block, remaining sections).

    Used by SaaS dispatcher so personal watchlist sections slot directly *below* the top-3 header
    lines (keeping Part 1 guaranteed to contain the fixed 3-line header per Spec 4.6).
    """
    lines = (body or "").lstrip().splitlines()
    if len(lines) < 3:
        return "", (body or "").strip()
    idx = 0
    if lines[0].startswith("# "):
        idx = 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx + 1 >= len(lines) or not lines[idx].startswith("数据窗口："):
        return "", (body or "").strip()
    end = idx + 1
    while end < len(lines) and lines[end].strip() and not lines[end].startswith("#"):
        end += 1
    head = "\n".join(lines[:end]).strip()
    rest = "\n".join(lines[end:]).strip()
    return head, rest
