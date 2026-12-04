"""A-share stake-change (举牌 / 权益变动报告书) structure extraction — pure stdlib, rule first.

The notice body is plain text from Eastmoney's content endpoint, so no PDF library is
needed. Everything here is regex + keyword heuristics; unknown fields degrade to "未披露"
instead of guessing, because these strings reach subscribers verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re

# Only these titles are worth downloading a body for. Pure "拟…可能发生权益变动" plans
# carry no report table and would waste a request, so they are matched elsewhere.
STAKE_TITLE_KWS: tuple[str, ...] = (
    "举牌",
    "权益变动报告书",
    "要约收购报告书",
    "股份达到5%",
    "股份达到或超过5%",
    "达到公司已发行股份的5%",
)

# Real titles vary too much for exact phrases ("持股达到5%", "增持至5%", "降至5%以下"),
# so the 5% wording is matched structurally while keeping the gate narrow.
_STAKE_TITLE_RE = re.compile(
    r"(?:持股|股份)(?:比例)?(?:达到|超过|达到或超过|降至|变动至)\s*5\s*%"
    r"|(?:增持|减持)[^，。；]{0,12}?5\s*%"
)

METHOD_WORDS: tuple[str, ...] = (
    "协议转让",
    "集中竞价交易",
    "集中竞价",
    "大宗交易",
    "司法拍卖",
    "司法划转",
    "继承",
    "赠与",
    "吸收合并",
    "换股",
    "可转债转股",
    "其他方式",
    "其他",
)

_INTERNAL_KWS: tuple[str, ...] = (
    "同一控制下",
    "同一实际控制人",
    "全资子公司",
    "内部转让",
    "内部持股结构",
    "持股结构优化",
    "持股结构调整",
    "结构调整",
    "持股架构优化",
    "架构优化",
    "内部调整",
    "内部转让安排",
)

_FUND_RE = re.compile(
    r"(自有和自筹资金|自有及自筹资金|自有或自筹资金|自有资金|自筹资金|"
    r"并购贷款|银行贷款|借款|杠杆资金|募集资金|资管计划|信托计划)"
)

_ROW_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9（）()·]{2,40})\s+"
    r"(" + "|".join(METHOD_WORDS) + r")\s+"
    r"([\d,]+)\s+([\d.]+)\s*%\s+([\d,]+)\s+([\d.]+)\s*%"
)

_HOLDER_RE = re.compile(r"信息披露义务人[：:]\s*([^\n，。；]{2,60})")
_NATURE_RE = re.compile(r"(?:股份变动性质|权益变动性质)[：:]\s*([^\n]{2,60})")
_PCT_RE = re.compile(r"([\d.]+)\s*%")
_ZERO_HOLD_RE = re.compile(r"本次权益变动前[^。]{0,80}未持有")
_SECTION_STOP = r"本次权益变动方式|第[四五]节|二、"
_STOP_BEFORE = re.compile(r"本次权益变动后|" + _SECTION_STOP)
_STOP_AFTER = re.compile(_SECTION_STOP)
_HOLD_CTX = ("总股本", "上市公司", "公司股份", "持股比例", "持有公司", "持有上市公司")
_EXCLUDE_CTX = ("万元", "注册资本", "认缴", "出资额", "出资比例", "股权", "财产份额", "净资产", "营业收入")
_RATIO_PATTERNS = (
    re.compile(r"占[^；。\n]{0,30}?总股本(?:的|比例)?(?:为|达到|约|系)?\s*([\d.]+)\s*%"),
    re.compile(r"持股比例(?:为|达到|约为|约|系)?\s*([\d.]+)\s*%"),
)

_INSURANCE_KWS = ("人寿", "平安", "太保", "新华保险", "泰康", "人保", "保险", "养老保险", "财险")
_STATE_KWS = ("国有", "国资", "国有资产", "财政", "汇金", "国新", "诚通", "城投", "产投", "省投", "投资控股集团")
_FOREIGN_KWS = (
    "香港中央结算", "摩根", "高盛", "瑞银", "花旗", "阿布达比", "新加坡政府",
    "挪威", "淡马锡", "贝莱德", "先锋", "qfii", "摩根士丹利",
)
_FUND_KWS = ("私募", "基金", "资产管理", "资本", "投资", "合伙")
_CORP_SUFFIX = ("公司", "集团", "合伙", "投资", "资本", "基金", "信托", "银行", "证券")


def _norm(text: str) -> str:
    """Collapse PDF-extraction padding without joining separate lines."""
    raw = str(text or "").replace("\u3000", " ").replace("\xa0", " ")
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r"\n\s*\n+", "\n", raw)
    return raw.strip()


def _num(value: str) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def is_stake_notice(title: str) -> bool:
    text = str(title or "")
    if any(kw in text for kw in STAKE_TITLE_KWS):
        return True
    return bool(_STAKE_TITLE_RE.search(text))


@dataclass
class EquityChangeEvent:
    holder: str = ""
    holder_kind: str = "其他"
    direction: str = ""
    ratio_from: float | None = None
    ratio_to: float | None = None
    shares_from: float | None = None
    shares_to: float | None = None
    method: str = ""
    fund_source: str = ""
    purpose: str = ""
    intent: str = "未明确"
    forward_plan: str = ""
    is_internal: bool = False
    is_passive: bool = False
    is_plan: bool = False
    crossed_at: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def ratio_delta(self) -> float | None:
        if self.ratio_from is None or self.ratio_to is None:
            return None
        return round(self.ratio_to - self.ratio_from, 2)

    def key_facts(self) -> dict[str, object]:
        return {
            "holder": self.holder,
            "holder_kind": self.holder_kind,
            "direction": self.direction,
            "ratio_from": self.ratio_from,
            "ratio_to": self.ratio_to,
            "ratio_delta": self.ratio_delta,
            "method": self.method,
            "fund_source": self.fund_source,
            "intent": self.intent,
            "forward_plan": self.forward_plan,
            "is_internal": self.is_internal,
            "is_passive": self.is_passive,
            "crossed_at": self.crossed_at,
        }


def classify_holder(name: str) -> str:
    """Keyword tiering. Approximate by nature — callers must render it as '疑似'."""
    low = str(name or "").lower()
    if not low:
        return "其他"
    if any(kw in low for kw in _INSURANCE_KWS):
        return "险资"
    if any(kw in low for kw in _FOREIGN_KWS):
        return "外资"
    if any(kw in low for kw in _STATE_KWS):
        return "国资"
    if any(kw in low for kw in _FUND_KWS):
        return "私募/资管"
    if len(name) <= 4 and not any(s in name for s in _CORP_SUFFIX):
        return "自然人"
    return "产业资本"


def _crossed_five(ratio_from: float | None, ratio_to: float | None) -> float | None:
    """Return the 5% multiple newly crossed upward, if any (举牌 semantics)."""
    if ratio_from is None or ratio_to is None or ratio_to <= ratio_from:
        return None
    level = 5.0
    while level <= ratio_to:
        if ratio_from < level <= ratio_to:
            return level
        level += 5.0
    return None


def _compress_plan(segment: str) -> str:
    text = str(segment or "")
    if not text:
        return ""
    if "不排除" in text and "增持" in text:
        return "不排除继续增持"
    if "拟继续增持" in text or "计划继续增持" in text:
        return "拟继续增持"
    if "无增持计划" in text:
        return "无增持计划"
    if "无减持计划" in text:
        return "无减持计划"
    if "继续减持" in text:
        return "可能继续减持"
    return ""


def _classify_intent(section: str) -> str:
    """Intent comes from the 目的 section only — the full body carries negated boilerplate.

    Standard reports say things like「本次权益变动不会导致控制权发生变更」, so scanning
    the whole body for 控制权 flips every filing into '谋求控制权'.
    """
    text = str(section or "")
    if not text:
        return "未明确"
    if any(kw in text for kw in _INTERNAL_KWS):
        return "内部调整"
    if re.search(r"(不谋求|无意|不会导致|不涉及|未谋求)[^。；]{0,20}(控制权|控制地位)", text):
        return "财务投资"
    if any(kw in text for kw in ("取得控制权", "谋求控制权", "控制权发生变更", "改组董事会", "提名董事", "参与公司治理")):
        return "可能谋求控制权"
    if any(kw in text for kw in ("财务投资", "看好", "价值投资", "长期投资", "战略投资")):
        return "财务投资"
    return "未明确"


def _purpose_snippet(text: str) -> str:
    """Grab the 目的小节 body, skipping the table of contents (which lists 页码 dots)."""
    for match in re.finditer(r"(?:本次)?权益变动目的", text):
        tail = text[match.end():match.end() + 320]
        if re.search(r"\.{3,}|…", tail[:60]):
            continue
        body = re.sub(r"\s+", "", tail)
        body = re.split(r"(?:二、|三、|第四节|本次权益变动方式)", body)[0]
        body = body.lstrip("：:，,")
        for prefix in ("一、本次权益变动的目的", "本次权益变动的目的", "一、", "本次权益变动目的"):
            body = body.removeprefix(prefix)
        if len(body) < 6:
            continue
        return re.split(r"[。；]", body)[0][:60]
    return ""


def _holding_pct(segment: str) -> float | None:
    """Percentage stated as a listed-company holding, taking the earliest in the slice.

    Only two phrasings are trusted —「占…总股本 X%」and「持股比例为 X%」— because a bare
    "first number ending in %" also matches the filer's own cap table
    ("合计持有金玘木 100%财产份额") and 详式 reports put that next to 本次权益变动 wording.
    """
    best: tuple[int, float | None] | None = None
    for pattern in _RATIO_PATTERNS:
        for match in pattern.finditer(segment):
            window = segment[max(0, match.start() - 20):match.end() + 20]
            if any(kw in window for kw in _EXCLUDE_CTX):
                continue
            if best is None or match.start() < best[0]:
                best = (match.start(), _num(match.group(1)))
    return best[1] if best else None


def _first_pct_after(body: str, anchor: str, stop: re.Pattern[str]) -> float | None:
    """First holding percentage after an anchor, skipping table-of-contents hits.

    The TOC also contains「本次权益变动前」but ends with dot leaders and page numbers, so
    a candidate slice without a real percentage is rejected rather than parsed.
    """
    for match in re.finditer(anchor, body):
        segment = body[match.end():match.end() + 320]
        if re.search(r"\.{3,}|…", segment[:50]):
            continue
        cut = stop.search(segment)
        if cut:
            segment = segment[:cut.start()]
        # "本次权益变动前…未直接或间接持有" is a real 0% starting point and belongs to the
        # filer; without it the scan would fall through to a third party's stake table.
        if re.search(r"未(?:直接或间接|间接|直接)?持有", segment):
            return 0.0
        pct = _holding_pct(segment)
        if pct is not None:
            return pct
    return None


def extract_equity_change(title: str, text: str) -> EquityChangeEvent | None:
    """Parse a 权益变动报告书 body. Returns None when the holder cannot be identified."""
    body = _norm(text)
    title_text = _norm(title)
    if not body and not title_text:
        return None

    ev = EquityChangeEvent()
    holder = _HOLDER_RE.search(body)
    if holder:
        ev.holder = holder.group(1).strip(" ：:")
    elif "举牌" in title_text:
        ev.notes.append("正文未取到信息披露义务人，仅按标题识别")
    else:
        return None

    ev.is_plan = any(kw in title_text for kw in ("拟", "可能发生", "提示性公告")) and "报告书" not in title_text

    row = _ROW_RE.search(body)
    if row:
        ev.shares_from = _num(row.group(3))
        ev.ratio_from = _num(row.group(4))
        ev.shares_to = _num(row.group(5))
        ev.ratio_to = _num(row.group(6))
        ev.method = row.group(2)
        if not ev.holder:
            ev.holder = row.group(1).strip()
    else:
        # The 变动前/变动后 paragraphs wrap across lines, so slice by section instead of
        # by line and take the first percentage in each slice. Anything vaguer than that
        # (e.g. picking any "占总股本 X%") lands on unrelated numbers and is not used.
        ev.ratio_from = _first_pct_after(body, "本次权益变动前", _STOP_BEFORE)
        ev.ratio_to = _first_pct_after(body, "本次权益变动后", _STOP_AFTER)
        if ev.ratio_from is None and _ZERO_HOLD_RE.search(body):
            ev.ratio_from = 0.0

    nature = _NATURE_RE.search(body)
    if nature:
        label = nature.group(1)
        if not ev.method:
            for word in METHOD_WORDS:
                if word in label:
                    ev.method = word
                    break
        if "增加" in label:
            ev.direction = "增持"
        elif "减少" in label:
            ev.direction = "减持"
        elif "不变" in label:
            ev.direction = "不变"
    if not ev.direction and ev.ratio_delta is not None:
        if ev.ratio_delta > 0:
            ev.direction = "增持"
        elif ev.ratio_delta < 0:
            ev.direction = "减持"
        else:
            ev.direction = "不变"

    ev.is_internal = any(kw in body for kw in _INTERNAL_KWS)
    ev.is_passive = ("被动稀释" in body) and not ev.method

    fund = _FUND_RE.search(body)
    if fund:
        raw = fund.group(1)
        ev.fund_source = "自有+自筹" if ("自有" in raw and "自筹" in raw) else raw

    ev.purpose = _purpose_snippet(body)
    ev.intent = _classify_intent(ev.purpose)
    # The section heading「未来12个月内的持股计划」matches first but carries no answer,
    # so keep scanning until a segment actually yields a plan keyword.
    for plan in re.finditer(r"未来\s*12\s*个月内(.{0,220}?)(?:。|；|\n)", body):
        compressed = _compress_plan(plan.group(1))
        if compressed:
            ev.forward_plan = compressed
            break

    ev.crossed_at = _crossed_five(ev.ratio_from, ev.ratio_to)
    if ev.crossed_at and ev.direction != "增持":
        ev.direction = "增持"
    if ev.ratio_delta is not None and abs(ev.ratio_delta) < 0.005:
        ev.notes.append("直接持股比例未变，变动或在间接持股/表决权层面")
    ev.holder_kind = classify_holder(ev.holder)
    return ev


def classify_event(ev: EquityChangeEvent) -> tuple[str, str, int]:
    """Map an event to (signal_type, action_label, score).

    Internal transfers and passive dilution are legally reportable but carry no
    information about conviction, so they are demoted to WATCHLIST_INFO.
    """
    if ev.is_internal:
        return "WATCHLIST_INFO", "权益变动（同一控制下内部转让）", 55
    if ev.is_passive:
        return "WATCHLIST_INFO", "权益变动（被动稀释）", 55
    if ev.is_plan:
        return "WATCHLIST_INFO", "权益变动（提示性公告）", 62
    if ev.ratio_delta is not None and abs(ev.ratio_delta) < 0.005:
        return "WATCHLIST_INFO", "权益变动（持股比例未变）", 52
    if ev.direction == "增持":
        if ev.crossed_at and ev.ratio_to is not None:
            return "OPPORTUNITY", f"举牌（持股至 {ev.ratio_to:.2f}%）", 92
        return "OPPORTUNITY", "权益变动（增持）", 82
    if ev.direction == "减持":
        delta = ev.ratio_delta
        if delta is not None and delta <= -5:
            return "RISK", "权益变动（大额减持）", 84
        return "WATCHLIST_INFO", "权益变动（减持）", 65
    return "WATCHLIST_INFO", "权益变动", 58


def _fmt_ratio(ev: EquityChangeEvent) -> str:
    if ev.ratio_from is None or ev.ratio_to is None:
        return "比例未披露"
    delta = ev.ratio_delta or 0.0
    return f"{ev.ratio_from:.2f}% → {ev.ratio_to:.2f}%（{delta:+.2f}pct）"


def stake_summary(ev: EquityChangeEvent) -> str:
    """One-line summary: the renderer prints this inline, so keep it flat."""
    parts: list[str] = [f"持股 {_fmt_ratio(ev)}"]
    if ev.method:
        parts.append(ev.method)
    if ev.holder_kind and ev.holder_kind != "其他":
        parts.append(f"疑似{ev.holder_kind}")
    if ev.fund_source:
        parts.append(f"资金来源 {ev.fund_source}")
    if ev.intent != "未明确":
        parts.append(f"目的 {ev.intent}")
    if ev.forward_plan:
        parts.append(f"未来12个月 {ev.forward_plan}")
    if ev.is_internal:
        parts.append("同一控制下内部转让，非市场化增持")
    if ev.is_passive:
        parts.append("被动稀释，非主动买入")
    if ev.notes:
        parts.extend(ev.notes)
    return "｜".join(parts)
