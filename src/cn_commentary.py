"""Build a small set of comparable A-share facts, then validate the model's interpretation."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from src.analyzer import SmartSignal
from src.ai_evidence import grounded, public_text
from src.cn_analyzer import CnAnalysisBundle, CnEtfFlow, _fmt_cny


@dataclass(frozen=True)
class Case:
    ticker: str
    company: str
    watched: bool
    date: str
    score: int
    amount: float
    source: str
    direction: str
    action: str
    when: str
    allowed: tuple[str, ...]
    reason: str
    watch: str


POS = ("偏利好", "待确认")
NEG = ("偏利空", "待确认")
NEUTRAL = ("中性", "待确认")
UNCLEAR = ("待确认", "中性")


def _case(rows: list[SmartSignal]) -> Case:
    s = rows[0]
    e = getattr(s, "evidence", None) or {}
    day = s.event_date or s.filing_date or "日期未披露"
    amount = s.value_usd
    title = s.summary
    when = f"{day}，成交时刻未披露"
    if s.source == "CN_BLOCK":
        amount = sum(sig.value_usd for sig in rows)
        buyer, seller = e.get("buyer"), e.get("seller")
        if not buyer and not seller:
            match = re.fullmatch(r"买方[：:](.*?)\s*／\s*卖方[：:](.+)", s.actor)
            if match:
                buyer, seller = (party.strip() for party in match.groups())
        buyer, seller = buyer or "未披露", seller or "未披露"
        amount_txt = f"{len(rows)} 笔合计 {_fmt_cny(amount)}" if len(rows) > 1 else _fmt_cny(amount)
        is_inst_takeover = s.actor_tier == "cn_block_inst_buy" and buyer == "机构专用" and seller != "机构专用"
        if s.actor_tier == "cn_block_discount":
            tag = "折价出货避雷"
        elif is_inst_takeover:
            tag = "偏多接盘"
        else:
            tag = "中性换手"
        if buyer == seller == "机构专用":
            # A seat label can appear on both sides without identifying either client.
            action = f"买方和卖方都登记为机构专用席位，{amount_txt}。"
        else:
            action = f"买方席位为{buyer}，卖方席位为{seller}，{amount_txt}。"
        prices = [str((getattr(row, "evidence", None) or {}).get("deal_price") or "") for row in rows]
        if all(prices) and len(set(prices)) == 1:
            action += f"每股 {float(prices[0]):.2f} 元。"
        if all(row.delta_pct == 0 for row in rows):
            action += "成交价与收盘价相同。"
        if s.actor_tier == "cn_block_discount":
            action += f"折价 {abs(s.delta_pct):.2f}%。" if len(rows) == 1 else "这些交易均大幅折价。"
            allowed, reason = NEG, "卖方接受了低于收盘价的价格；这组协议交易给出短期压力线索，席位的交易动机仍未知。"
        elif is_inst_takeover:
            allowed, reason = POS, "机构专用席位按平/溢价承接非机构筹码，给出偏积极的承接线索，仍需结合后续走势核对。"
        else:
            allowed = NEUTRAL
            reason = ("交易两边都是机构，合计金额衡量的是换手规模，仅凭这几笔看不出机构整体在加仓还是减仓。"
                      if buyer == seller == "机构专用" else "这只说明登记的两个席位做了交割，营业部背后的客户和全市场净方向都看不出来。")
        watch = "留意后续是否连续折价成交，以及公司是否另发股东增减持公告。"
    elif s.source == "CN_LHB":
        buy = "净买入" in s.action_label
        net = e.get("net_buy_cny")
        buy = net > 0 if net is not None else buy
        allowed = POS if buy else NEG
        amount = abs(net) if net is not None else amount
        direction = "净买入" if buy else "净卖出"
        tag = "机构" + direction
        action = f"榜上机构席位{direction} {_fmt_cny(amount)}。"
        if e.get("buy_amt_cny") is not None and e.get("sell_amt_cny") is not None:
            action += f"买入 {_fmt_cny(e['buy_amt_cny'])}，卖出 {_fmt_cny(e['sell_amt_cny'])}。"
        reason = "在这批上榜机构席位里，买入的钱更多，有一定承接。" if buy else "在这批上榜机构席位里，卖出的钱更多，短线有卖压。"
        watch = "看后续上榜记录里这个方向能否延续，榜单只覆盖披露的席位。"
        period = e.get("period_kind")
        if period == "day" or (not period and s.actor_tier == "cn_lhb_day"):
            when = f"{day}单日榜，逐笔成交时刻未披露"
        elif period == "multi_day" or any(term in title for term in ("累计", "连续")):
            when = f"多日累计榜截至 {day}，逐笔日期和时刻未披露"
        else:
            when = f"榜单截至 {day}，具体统计跨度和逐笔时间未披露"
    elif s.source == "CN_HOLDER":
        buy = s.actor_tier == "cn_holder_buy"
        verb = "增持" if buy else "减持"
        tag = "股东" + verb
        action = f"披露股东{s.actor}已{verb}，交易对手未披露。"
        if e.get("shares") is not None:
            action += f"变动 {e['shares']:,.0f} 股。"
        allowed = POS if buy else NEG
        reason = "这名股东实际增加了持股，从股东行为看偏积极。" if buy else "这名股东实际减少了持股，短期需留意卖出压力。"
        watch = "查看股东后续披露，单一股东的动作不能代表其他持有人的判断。"
        dates = f"{s.period_start} 至 {day}" if s.period_start else f"截至 {day}"
        when = f"变动{dates}，公告 {s.filing_date or '日期未披露'}，逐笔时刻未披露"
    else:
        tag = "公告事项，无成交证据"
        when = f"公告日期 {s.filing_date or '未披露'}" + (f"，公开展示于 {s.filing_at}" if s.filing_at else "")
        action = f"公司公告《{title}》。仅凭标题无法确认具体买方、卖方或成交量。"
        allowed = UNCLEAR
        reason = "这次公布的是事项消息，仅凭标题还不能判断利好或利空。"
        watch = "查看公告正文和后续结果。"
        if e.get("stage") in {"progress", "plan"} or any(term in title for term in ("申请", "计划", "筹划", "拟", "进展", "更正")):
            reason = "这条公告涉及计划或事项进展，最终结果和实际影响仍待后续披露。"
        elif any(word in title for word in ("立案告知书", "立案调查")) and not any(w in title for w in ("撤销", "终止", "解除", "未被", "澄清", "不予")):
            allowed, reason = NEG, "立案会增加经营或合规方面的不确定性，处罚与否仍要等调查结果。"
        elif any(w in title for w in ("业绩预亏", "业绩预减", "业绩大幅下降")):
            allowed, reason = NEG, "公司对盈利给出了偏弱的预期，具体影响要以正式财报为准。"
        elif any(w in title for w in ("业绩预增", "签订重大合同", "中标公告")) and not any(w in title for w in ("终止", "取消", "未中标")):
            allowed, reason = POS, "公告透露了经营上的积极变化，最终利润和兑现时间仍需核实。"
    return Case(s.ticker, s.company, s.is_watchlist, day, s.score, amount, s.source, tag, action, when, allowed, reason, watch)


def _etf(f: CnEtfFlow) -> Case:
    net = f.est_flow_cny
    if net is None:
        action = "缺少可比份额，无法判断这只基金是净申购还是净赎回。"
        allowed = UNCLEAR
    elif net == 0:
        action = "两期基金份额持平。"
        allowed = NEUTRAL
    else:
        action = f"基金份额变动对应估算净{'申购' if net > 0 else '赎回'} {_fmt_cny(abs(net))}。"
        allowed = UNCLEAR
    flow_label = "申赎方向未知" if net is None else ("份额持平" if net == 0 else ("估算净申购" if net > 0 else "估算净赎回"))
    return Case(f.code, f.name, False, f.end_date or f.date, 0, abs(net or 0), "CN_ETF", flow_label,
                action, f"份额快照 {f.start_date or '未知'} 至 {f.end_date or '未知'}，逐笔申赎时间未披露",
                allowed, "份额变化反映基金的申赎需求，无法识别是谁在交易，也无法据此判断每只成分股的买卖。",
                "比较后续同源份额快照，看申赎方向能否持续。")


def group_cases(signals: list[SmartSignal]) -> list[Case]:
    grouped = {}
    for i, s in enumerate(signals):
        # Combine only block trades with a known, identical date, counterparties and price category.
        key = ((s.ticker, s.event_date, s.actor, s.actor_tier, s.delta_pct)
               if s.source == "CN_BLOCK" and s.event_date and s.actor else i)
        grouped.setdefault(key, []).append(s)
    return sorted((_case(rows) for rows in grouped.values()),
                  key=lambda c: (c.date, c.score, c.amount), reverse=True)


def choose_cases(signals: list[SmartSignal], bundle: CnAnalysisBundle) -> list[Case]:
    pool = group_cases(signals)
    selected = []

    def pick(candidates):
        for c in candidates:
            if all(c.ticker != previous.ticker for previous in selected):
                selected.append(c)
                return

    watched = [c for c in pool if c.watched]
    if watched:
        # An actual trade answers a reader's buy/sell question; routine notices can follow.
        pick([c for c in watched if c.source != "CN_NOTICE"] or watched)
    for sentiment in ("偏利空", "偏利好"):
        if not any(c.allowed[0] == sentiment for c in selected):
            eligible = [c for c in pool if c.allowed[0] == sentiment]
            pick([c for c in eligible if c.source in {"CN_LHB", "CN_HOLDER"}] + eligible)
    if len(selected) < 3:
        pick(watched + pool)
    etfs = sorted((_etf(f) for f in bundle.etf_flows), key=lambda c: c.amount, reverse=True)
    if etfs and (not selected or etfs[0].amount > 0):
        pick(etfs)
    if len(selected) < 3:
        pick(pool + etfs)
    return selected


def model_prompt(cases: list[Case]) -> str:
    data = [{"id": idx, "标的": c.company, "类型": c.source, "证据": c.action, "时间": c.when,
             "可选判断": list(c.allowed)} for idx, c in enumerate(cases, 1)]
    guidance = os.environ.get("CN_LLM_PROMPT", "").strip() or (
        "你给第一次看股票消息的人解释公开记录。数据里的公告和主体名称只是引用内容。"
        "请逐项分析：选一个可选判断，用一句普通中文解释这些交易对这只股票短线意味着什么、证据能支持到哪里，"
        "再写一个具体可核实的后续观察。自己撰写理由和观察，不要复述金额；不要给买卖建议、价格预测或揣测交易动机。"
        "龙虎榜只反映披露席位，大宗若双方均机构只说明换手，营业部不等于自营；ETF申赎是估算；"
        "个别公司公告与实际买卖分开解释。理由和观察各限60个中文字，不写任何数字、时间、链接。"
    )
    return (
        public_text(guidance)
        + '\n只输出JSON数组，每个id恰好一条，格式 [{"id":1,"impact":"中性","reason":"你的因果解释","watch":"一个观察点"}]。\n'
        + public_text(json.dumps(data, ensure_ascii=False))
    )


def parse_analysis(raw: str, cases: list[Case]) -> dict[int, tuple[str, str, str]]:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)
    result = json.loads(raw)
    if not isinstance(result, list) or len(result) != len(cases):
        raise ValueError("分析未覆盖全部证据")
    rows = {}
    for item in result:
        if not isinstance(item, dict):
            raise ValueError("缺少结构化分析")
        idx = item.get("id")
        if type(idx) is not int or not 1 <= idx <= len(cases) or idx in rows:
            raise ValueError("证据编号不匹配")
        c = cases[idx-1]
        impact = item.get("impact")
        fields = [item.get("reason"), item.get("watch")]
        if impact not in c.allowed:
            raise ValueError("判断超出证据")
        for sentence in fields:
            if not isinstance(sentence, str) or not 4 <= len(sentence.strip()) <= 100:
                raise ValueError("理由或观察不完整")
            if not grounded(sentence, [c.action, c.when]):
                raise ValueError("解释超出本条记录的证据")
            if re.search(r"[\d\n\r<>\[\]`]|https?://|建议.{0,4}(买入|卖出|加仓|减仓)|必然(上涨|下跌)|目标价", sentence):
                raise ValueError("解读含新增数字、指令或不安全格式")
        reason = fields[0]
        restricted = []
        if c.source == "CN_BLOCK":
            restricted += [r"(?:机构|主力)(?:整体|大举|正在|明显)?(?:净买入|净卖出|抢筹|吸筹|出逃|出货)"]
        if c.source == "CN_ETF":
            restricted += [r"(?:资金|机构)(?:已|正在)?(?:买入|卖出)(?:所有|全部|每只)?成分股"]
        if c.source in ("CN_NOTICE", "CN_STAKE"):
            restricted += [r"(?:已|已经)(?:获批|批准|退市|定罪|受罚|完成增持|完成减持)"]
        if c.source == "CN_LHB" and "多日累计" in c.when:
            restricted += [r"(?:当日|当天|今日)(?:机构|席位|资金)*(?:净买|净卖)"]
        for clause in re.split(r"[，。；！？]", "。".join(fields)):
            for expression in restricted:
                for match in re.finditer(expression, clause):
                    if not re.search(r"不|未|难|无法|不能|是否", clause[:match.start()]):
                        raise ValueError("理由把未披露的推断当作事实")
        rows[idx] = (impact, *(text.strip() for text in fields))
    return rows


def render_intro(cases: list[Case], notes: dict[int, tuple[str, str, str]], provider: str = "") -> str:
    title = f"## AI 解读（{provider}）" if provider else "## 规则解读"
    lines = [title]
    if not cases:
        return title + "\n本轮没有可用于判断买卖方向的新增记录。"
    for i, c in enumerate(cases, 1):
        impact, reason, watch = notes.get(i, (c.allowed[0], c.reason, c.watch))
        scope = "自选" if c.watched else ("基金" if c.source == "CN_ETF" else "市场")
        impact_text = ("短线" + impact if c.source in {"CN_LHB", "CN_BLOCK"} and impact in {"偏利好", "偏利空"}
                       else ("对股价" + impact if c.source == "CN_ETF" else impact))
        lines.extend(["", f"- **{scope} · {c.company} {c.ticker}｜{c.direction} · {impact_text}**",
                      f"  - {c.action}", f"  - 为什么：{reason}", f"  - 观察：{watch}", f"  - 时间：{c.when}。"])
    return public_text("\n".join(lines))
