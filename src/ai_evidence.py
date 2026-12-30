"""Validate prose using the units, dates and entity in its public evidence records."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import unicodedata

_PRIVATE = re.compile(
    r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}"
    r"|(?<![0-9])(?:\+?86[ -]?)?1[3-9][0-9]{9}(?![0-9])"
    r"|\b(?:AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,}|sk-[A-Za-z0-9_-]{10,}|AP-[A-Z0-9]{4}-[A-Z0-9]{4})\b"
    r"|(?:api[_-]?key|access[_-]?token|token|secret|password|密钥|口令)\s*[\"']?\s*[:=：]\s*[\"']?[^\s\"'，,。&）)]+"
    r"|\bBearer\s+[a-zA-Z0-9._-]+"
    r"|(?<![0-9])[1-9][0-9]{5}(?:19|20)[0-9]{9}[0-9X](?![0-9])"
    r"|https?://[^\s\"'<>）)]*(?:webhook/|/bot[^/:\s]+:|api\.day\.app/|hooks\.slack\.com/|qyapi\.weixin\.qq\.com/)[^\s\"'<>）)]*",
    re.I,
)
_LINK = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.|mailto:|javascript:|data:|]\s*\(|<[^>]+>|(?<![a-z0-9.])(?:[a-z0-9-]+\.)+[a-z]{2,24}\b)", re.I | re.ASCII)
_DATE = re.compile(r"(?<![0-9])(?:(\d{4})[-年/])?(\d{1,2})[-月/](\d{1,2})(?:日|号)?(?!\d)")
_NUMBER = r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?"
_QUANTITY = re.compile(rf"(?:(?P<currency>[$¥])\s*(?P<n1>{_NUMBER})\s*(?P<s1>百万|千万|万|亿)?|"
                       rf"(?P<n2>{_NUMBER})\s*(?P<s2>百万|千万|万|亿)?\s*(?P<unit>美元|人民币|元|美金|股|%|USD|CNY))", re.I)
_CHINESE_VALUE = re.compile(r"(?<![0-9.])(?:[零〇一二两三四五六七八九十百千壹贰叁肆伍陆柒捌玖拾佰仟][零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]*)(?:点[零一二三四五六七八九]+)?"
                            r"(?:亿|万)?(?:美元|元|股|月|日|时|点钟|个百分点)")
_SCALES = {"": 1, "万": 10**4, "百万": 10**6, "千万": 10**7, "亿": 10**8}


def public_text(value: str) -> str:
    return _PRIVATE.sub("[已隐去]", value)


def safe_prose(value: str) -> bool:
    normalized = unicodedata.normalize("NFKC", value)
    return not (_PRIVATE.search(normalized) or _LINK.search(normalized) or re.search(r"[\x00-\x1f\u200b-\u200f\u202a-\u202e]", normalized))


def call_with_public_facts(provider, prompt: str, credential: str) -> str:
    protect_key = bool(credential and len(credential) >= 6)
    if protect_key:
        prompt = prompt.replace(credential, "[已隐去]")
    response = provider(public_text(prompt), credential) or ""
    if protect_key and credential in response:
        raise ValueError("model response contains private credentials")
    return response


def _direction_allowed(text: str, corpus: str) -> bool:
    terms = {"买": ("买入", "增持", "净申购", "净流入"), "卖": ("卖出", "减持", "净赎回", "净流出")}
    for side in terms.values():
        for verb in side:
            if verb in text and not any(t in corpus for t in side):
                if not re.search(r"(是否|观察|留意|待确认|待核实|未见|无法确认)[^。；！？]{0,12}" + verb, text):
                    return False
    return True


def _quantities(text):
    for match in _QUANTITY.finditer(text):
        n = Decimal((match["n1"] or match["n2"]).replace(",", ""))
        scale = _SCALES[match["s1"] or match["s2"] or ""]
        unit = (match["currency"] or match["unit"]).lower()
        kind = "usd" if unit in ("$", "美元", "美金", "usd") else "cny" if unit in ("¥", "人民币", "元", "cny") else unit
        yield n, scale, kind


def _facts(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (float, int)) and not isinstance(value, bool):
                if key == "est_flow_cny" and value:
                    yield "估算净申购/净流入" if value > 0 else "估算净赎回/净流出"
                for suffix, unit in (("usd", "美元"), ("cny", "元"), ("shares", "股"), ("pct", "%")):
                    if key.endswith(suffix):
                        yield f"{value}{unit}"
            yield from _facts(value)
    elif isinstance(data, (list, tuple)):
        for item in data:
            yield from _facts(item)
    elif isinstance(data, str):
        yield data


def grounded(text: str, facts) -> bool:
    """Verify complete dates and dimensional quantities; display rounding is allowed only at the stated scale."""
    if not safe_prose(text):
        return False
    text = unicodedata.normalize("NFKC", text)
    corpus = "\n".join(unicodedata.normalize("NFKC", s) for s in _facts(facts))
    dates = {(year or "", int(month), int(day)) for year, month, day in _DATE.findall(corpus)}
    for year, month, day in _DATE.findall(text):
        if not any((not year or year == y) and int(month) == m and int(day) == d for y, m, d in dates):
            return False
    if any(v not in corpus for v in _CHINESE_VALUE.findall(text)):
        return False
    if not _direction_allowed(text, corpus):
        return False
    for term in ("立案调查", "破产清算", "批准上市", "已退市", "股价翻倍", "完成收购", "已获批"):
        if term in text and term not in corpus:
            return False
    evidence = list(_quantities(corpus))
    for number, scale, kind in _quantities(text):
        quantum = Decimal(1).scaleb(number.as_tuple().exponent)
        try:
            supported = any(unit == kind and (raw * factor / scale).quantize(quantum) == number
                            for raw, factor, unit in evidence)
        except InvalidOperation:
            return False
        if not supported:
            return False
    # A real date from one disclosure and a real amount from another can still
    # make a false single-event claim. Aggregates without an event date are separate facts.
    if isinstance(facts, (list, dict)) and _DATE.search(text) and _QUANTITY.search(text):
        rows = [facts] if isinstance(facts, dict) else facts
        events = [ev for row in rows if isinstance(row, dict) for ev in row.get("events", [])]
        if events and not any(grounded(text, ev) for ev in events):
            return False
    return True


def ticker_facts(pack, ticker):
    return [row for group in ("tickers", "ark_summary", "etf_flows", "spotlight_13f") for row in pack.get(group, [])
            if str(row.get("ticker") or row.get("code") or "").upper() == ticker.upper()]


def scoped_claim(text: str, pack) -> bool:
    """Bind explicit ticker/company references to that symbol up to the next named subject."""
    subjects = {}
    for group in ("tickers", "ark_summary", "etf_flows", "spotlight_13f"):
        for row in pack.get(group, []):
            ticker = str(row.get("ticker") or row.get("code") or "")
            for key in (ticker, row.get("company"), row.get("name")):
                if key and ticker:
                    subjects[str(key)] = ticker
    if not subjects:
        return grounded(text, pack)
    pattern = "|".join(re.escape(k) for k in sorted(subjects, key=len, reverse=True))
    matches = list(re.finditer(pattern, text))
    if not matches:
        return grounded(text, pack)
    if not grounded(text[:matches[0].start()], pack):
        return False
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        if not grounded(text[match.start():end], ticker_facts(pack, subjects[match.group()])):
            return False
    return True
