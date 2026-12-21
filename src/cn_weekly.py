"""A 股周报：把一周的龙虎榜 / 大宗交易 / 股东变动 / 风险公告聚合成一份复盘。

日报回答「今天发生了什么」，周报回答「这一周钱往哪走」。数据源与日报完全一致
（东方财富数据中心 + 公告接口，接口本身按滚动 5 天窗口返回），所以周报不需要额外
接口，也不会因为回溯天数不够而漏采。

设计原则：
- 纯聚合 + 确定性渲染，不调 LLM（9.9 档位零成本可发）；
- 只统计窗口内的记录，跨周数据不混入；
- 每只股票一周内多条证据合并成一条，避免同一只票刷屏；
- 即使一周没有任何机构级信号，也照常出报告（写明扫描范围和「无」），
  不能出现「说好周五有周报，结果什么都不发」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from src.analyzer import SmartSignal
from src.cn_analyzer import DELISTING_RISK_KWS, HIGH_RISK_NOTICE_KWS, CnMarketClient, _fmt_cny
from src.v1_format import UNIFIED_DISCLAIMER

CST = timezone(timedelta(hours=8))
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


@dataclass
class WeeklyDigest:
    title: str
    markdown: str
    signals: list[SmartSignal] = field(default_factory=list)
    window_start: str = ""
    window_end: str = ""
    coverage: dict[str, str] = field(default_factory=dict)
    trades_days: int = 0


def week_range(now: datetime | None = None) -> tuple[date, date]:
    """本周一 → 本周最后交易日（周末运行时回看上周）。"""
    ref = (now or datetime.now(CST)).astimezone(CST)
    today = ref.date()
    if ref.weekday() >= 5:  # 周六 / 周日 → 回看上周五
        end = today - timedelta(days=ref.weekday() - 4)
    else:
        end = today
    start = end - timedelta(days=end.weekday())
    return start, end


def _in_window(day: Any, start: date, end: date) -> bool:
    text = str(day or "")[:10]
    return bool(text) and start.isoformat() <= text <= end.isoformat()


def _num(val: Any) -> float:
    try:
        return float(val or 0)
    except (TypeError, ValueError):
        return 0.0


def aggregate_lhb(rows: Iterable[dict[str, Any]], start: date, end: date) -> dict[str, dict[str, Any]]:
    """龙虎榜机构席位按股票合并：累计净买/净卖、上榜次数、最近一次日期与原因。"""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not _in_window(row.get("trade_date"), start, end):
            continue
        code = str(row.get("code") or "").strip()
        net = row.get("net_buy_cny")
        if not code or net is None or net == 0:
            continue
        item = out.setdefault(
            code,
            {
                "code": code,
                "name": str(row.get("name") or code),
                "net": 0.0,
                "times": 0,
                "last_date": "",
                "last_change": None,
                "reasons": [],
                "url": "",
                "seats": 0,
            },
        )
        item["net"] += _num(net)
        item["times"] += 1
        item["seats"] = max(item["seats"], int(_num(row.get("buy_seats") if net > 0 else row.get("sell_seats"))))
        day = str(row.get("trade_date") or "")[:10]
        if day >= item["last_date"]:
            item["last_date"] = day
            item["last_change"] = row.get("change_pct")
            if row.get("url"):
                item["url"] = str(row.get("url"))
        reason = str(row.get("reason") or "").strip()
        if reason and reason not in item["reasons"]:
            item["reasons"].append(reason)
    return out


def aggregate_holders(rows: Iterable[dict[str, Any]], start: date, end: date) -> dict[tuple[str, str], dict[str, Any]]:
    """股东增减持按（股票, 方向）合并。"""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if not _in_window(row.get("event_date") or row.get("notice_date"), start, end):
            continue
        code = str(row.get("code") or "").strip()
        direction = str(row.get("direction") or "").strip()
        if not code or direction not in {"增持", "减持"}:
            continue
        key = (code, direction)
        item = out.setdefault(
            key,
            {
                "code": code,
                "name": str(row.get("name") or code),
                "direction": direction,
                "value": 0.0,
                "times": 0,
                "holders": [],
                "last_date": "",
                "url": "",
            },
        )
        item["value"] += _num(row.get("est_value_cny"))
        item["times"] += 1
        holder = str(row.get("holder") or "").strip()
        if holder and holder not in item["holders"]:
            item["holders"].append(holder)
        day = str(row.get("event_date") or row.get("notice_date") or "")[:10]
        if day >= item["last_date"]:
            item["last_date"] = day
            if row.get("url"):
                item["url"] = str(row.get("url"))
    return out


def aggregate_blocks(rows: Iterable[dict[str, Any]], start: date, end: date) -> dict[str, dict[str, Any]]:
    """大宗交易按股票合并：累计成交额、最深折价、笔数。"""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not _in_window(row.get("trade_date"), start, end):
            continue
        code = str(row.get("code") or "").strip()
        amount = row.get("amount_cny")
        premium = row.get("premium_pct")
        if not code or amount is None or premium is None:
            continue
        item = out.setdefault(
            code,
            {
                "code": code,
                "name": str(row.get("name") or code),
                "amount": 0.0,
                "worst_premium": premium,
                "times": 0,
                "last_date": "",
                "url": "",
                "buyer": "",
                "seller": "",
            },
        )
        item["amount"] += _num(amount)
        item["times"] += 1
        day = str(row.get("trade_date") or "")[:10]
        if premium < item["worst_premium"]:
            item["worst_premium"] = premium
            item["buyer"] = str(row.get("buyer") or "")
            item["seller"] = str(row.get("seller") or "")
        if day >= item["last_date"]:
            item["last_date"] = day
            if row.get("url"):
                item["url"] = str(row.get("url"))
    return out


def pick_risky_notices(
    notices: Iterable[dict[str, Any]], start: date, end: date, limit: int = 5
) -> list[dict[str, Any]]:
    """只保留硬风险公告（立案/退市/预亏/清仓减持等），同一只票一周只留一条。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in notices:
        if not _in_window(row.get("notice_date"), start, end):
            continue
        title = str(row.get("title") or "")
        if any(kw in title for kw in DELISTING_RISK_KWS):
            continue
        if not any(kw in title for kw in HIGH_RISK_NOTICE_KWS):
            continue
        code = str(row.get("code") or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        out.append(row)
        if len(out) >= limit:
            break
    return out


def _bullet(code: str, name: str, body: str, url: str = "") -> str:
    link = f" · [原文]({url})" if url else ""
    return f"- **{code} {name}**｜{body}{link}"


DISC_MIN_AMOUNT = 30_000_000.0  # 与日报 min_block_trade_cny 对齐


def _holder_amount(value: float) -> str:
    """股东增减持金额：接口给不出均价时是 0，不能显示成「0 元」。"""
    return _fmt_cny(value) if value and value > 0 else "金额未披露"


def _stance_label(net: float) -> str:
    if net >= 500_000_000:
        return "机构整体偏多"
    if net >= 100_000_000:
        return "机构小幅偏多"
    if net <= -500_000_000:
        return "机构整体偏空"
    if net <= -100_000_000:
        return "机构小幅偏空"
    return "机构多空均衡"


def render_weekly(
    *,
    start: date,
    end: date,
    lhb: dict[str, dict[str, Any]],
    holders: dict[tuple[str, str], dict[str, Any]],
    blocks: dict[str, dict[str, Any]],
    risky: list[dict[str, Any]],
    coverage: dict[str, str],
    scanned: dict[str, int],
    today_cn: str = "",
) -> str:
    """渲染周报正文（确定性，不依赖 LLM）。"""
    buy = sorted((v for v in lhb.values() if v["net"] > 0), key=lambda v: -v["net"])
    sell = sorted((v for v in lhb.values() if v["net"] < 0), key=lambda v: v["net"])
    net_total = sum(v["net"] for v in lhb.values())
    hold_inc = sorted((v for v in holders.values() if v["direction"] == "增持"), key=lambda v: -v["value"])
    hold_dec = sorted((v for v in holders.values() if v["direction"] == "减持"), key=lambda v: -v["value"])
    # 只看「折价 ≥8% 且成交 ≥3000 万」的：小盘几十万的深折价是噪音，不是出货
    disc = sorted(
        (v for v in blocks.values() if v["worst_premium"] <= -8.0 and v["amount"] >= DISC_MIN_AMOUNT),
        key=lambda v: v["worst_premium"],
    )

    days = sum(1 for d in range((end - start).days + 1) if (start + timedelta(days=d)).weekday() < 5)
    lines = [
        f"# 📈 A股聪明钱周报｜{start.strftime('%m-%d')} ~ {end.strftime('%m-%d')}",
        "",
        f"> 本期覆盖 {days} 个交易日 · 龙虎榜 {scanned.get('lhb', 0)} 条 · 大宗交易 {scanned.get('block', 0)} 笔 · "
        f"股东变动 {scanned.get('holder', 0)} 条 · 公告 {scanned.get('notice', 0)} 条。",
        "",
        "## 一、本周资金面",
    ]
    if lhb:
        lines.append(
            f"- **机构席位（龙虎榜）**：净买入 {_fmt_cny(sum(v['net'] for v in buy))}（{len(buy)} 只）／"
            f"净卖出 {_fmt_cny(abs(sum(v['net'] for v in sell)))}（{len(sell)} 只），"
            f"**净额 {_fmt_cny(net_total)}，{_stance_label(net_total)}**。"
        )
    else:
        lines.append("- **机构席位（龙虎榜）**：本周未出现达到阈值的机构席位净买/净卖记录。")
    if holders:
        lines.append(
            f"- **大股东与高管**：增持 {len(hold_inc)} 家合计 {_holder_amount(sum(v['value'] for v in hold_inc))}／"
            f"减持 {len(hold_dec)} 家合计 {_holder_amount(sum(v['value'] for v in hold_dec))}。"
        )
    else:
        lines.append("- **大股东与高管**：本周无达到披露阈值的增减持记录。")
    if disc:
        lines.append(
            f"- **折价大宗**：{len(disc)} 只出现「折价 ≥8% 且成交 ≥3000 万」的大宗成交，"
            f"合计 {_fmt_cny(sum(v['amount'] for v in disc))}，属于明确的出货压力信号。"
        )
    else:
        lines.append("- **折价大宗**：本周无「折价 ≥8% 且成交 ≥3000 万」的大宗成交。")
    if risky:
        lines.append(f"- **风险公告**：本周 {len(risky)} 只出现立案/退市/预亏等硬风险公告（见第六节）。")

    lines += ["", "## 二、本周机构净买入 Top 5"]
    if buy:
        for v in buy[:5]:
            change = f"｜最近上榜 {v['last_date']} 涨跌 {v['last_change']:+.2f}%" if v.get("last_change") is not None else ""
            reason = f"｜原因：{v['reasons'][0]}" if v["reasons"] else ""
            lines.append(
                _bullet(v["code"], v["name"], f"累计净买入 **{_fmt_cny(v['net'])}**（上榜 {v['times']} 次）{change}{reason}", v["url"])
            )
    else:
        lines.append("本周没有股票达到机构净买入门槛，说明机构资金没有形成合力。")

    lines += ["", "## 三、本周机构净卖出 Top 3"]
    if sell:
        for v in sell[:3]:
            reason = f"｜原因：{v['reasons'][0]}" if v["reasons"] else ""
            lines.append(
                _bullet(v["code"], v["name"], f"累计净卖出 **{_fmt_cny(abs(v['net']))}**（上榜 {v['times']} 次）{reason}", v["url"])
            )
    else:
        lines.append("本周没有股票达到机构净卖出门槛。")

    lines += ["", "## 四、本周大宗折价出货 Top 3（折价 ≥8% 且成交 ≥3000 万）"]
    if disc:
        for v in disc[:3]:
            seat = f"｜买方 {v['buyer'] or '未披露'} ／ 卖方 {v['seller'] or '未披露'}" if v.get("buyer") or v.get("seller") else ""
            lines.append(
                _bullet(
                    v["code"],
                    v["name"],
                    f"最深折价 **{v['worst_premium']:+.2f}%**，成交 {v['times']} 笔合计 {_fmt_cny(v['amount'])}{seat}",
                    v["url"],
                )
            )
    else:
        lines.append("本周没有出现「折价 ≥8% 且成交 ≥3000 万」的大宗出货。")

    lines += ["", "## 五、本周大股东动作"]
    if hold_inc:
        lines.append("**增持（真金白银看多）**")
        for v in hold_inc[:3]:
            who = "、".join(v["holders"][:2]) or "重要股东"
            lines.append(_bullet(v["code"], v["name"], f"{who} 增持 **{_holder_amount(v['value'])}**（{v['times']} 笔，最新 {v['last_date']}）", v["url"]))
    if hold_dec:
        if hold_inc:
            lines.append("")
        lines.append("**减持（高位套现需警惕）**")
        for v in hold_dec[:3]:
            who = "、".join(v["holders"][:2]) or "重要股东"
            lines.append(_bullet(v["code"], v["name"], f"{who} 减持 **{_holder_amount(v['value'])}**（{v['times']} 笔，最新 {v['last_date']}）", v["url"]))
    if not hold_inc and not hold_dec:
        lines.append("本周没有达到披露阈值的股东增减持。")

    lines += ["", "## 六、本周风险公告"]
    if risky:
        for row in risky[:5]:
            lines.append(
                _bullet(
                    str(row.get("code") or ""),
                    str(row.get("name") or ""),
                    f"{str(row.get('title') or '').strip()}（{str(row.get('notice_date') or '')[:10]}）",
                    str(row.get("url") or ""),
                )
            )
    else:
        lines.append("本周未扫描到立案调查、退市风险、业绩预亏等硬风险公告。")

    lines += ["", "## 七、下周关注"]
    watch: list[str] = []
    repeat_buy = [v for v in buy if v["times"] >= 2][:3]
    if repeat_buy:
        watch.append(
            "- **机构连续净买入**：" + "、".join(f"{v['code']} {v['name']}" for v in repeat_buy) + "（一周上榜 ≥2 次，资金有连续性）"
        )
    double_risk = [
        v for v in disc if any(h["code"] == v["code"] for h in hold_dec)
    ][:3]
    if double_risk:
        watch.append(
            "- **折价大宗 + 股东减持同时出现**：" + "、".join(f"{v['code']} {v['name']}" for v in double_risk) + "（出货信号叠加，回避）"
        )
    if risky:
        watch.append("- **风险公告跟踪**：" + "、".join(f"{str(r.get('code'))} {str(r.get('name'))}" for r in risky[:3]) + "（等后续进展）")
    if not watch:
        watch.append("- 本周没有形成连续性的资金主线，下周以自选股的公告与龙虎榜为准，不追高。")
    lines += watch

    lines += ["", "## 覆盖说明"]
    names = {
        "RPT_ORGANIZATION_TRADE_DETAILS": "龙虎榜",
        "RPT_DATA_BLOCKTRADE": "大宗交易",
        "RPT_SHARE_HOLDER_INCREASE": "股东变动",
        "公告": "公告",
    }
    for key, status in coverage.items():
        lines.append(f"- {names.get(key, key)}：{status}")
    lines.append("- 周报按「本周一至本周最后交易日」统计，跨周记录不计入；同一只股票一周内多条证据合并展示。")
    lines += ["", UNIFIED_DISCLAIMER]
    return "\n".join(lines)


def _build_signals(
    *,
    start: date,
    end: date,
    lhb: dict[str, dict[str, Any]],
    holders: dict[tuple[str, str], dict[str, Any]],
    blocks: dict[str, dict[str, Any]],
    risky: list[dict[str, Any]],
    focus: set[str],
) -> list[SmartSignal]:
    """把聚合结果转成 SmartSignal，供分发层做「我的自选」个性化命中。"""
    span = f"{start.strftime('%m-%d')}~{end.strftime('%m-%d')}"
    sigs: list[SmartSignal] = []
    buy = sorted((v for v in lhb.values() if v["net"] > 0), key=lambda v: -v["net"])
    sell = sorted((v for v in lhb.values() if v["net"] < 0), key=lambda v: v["net"])
    for v in buy:
        if v["net"] < 50_000_000 and v["code"] not in focus:
            continue
        sigs.append(
            SmartSignal(
                signal_type="CONSENSUS" if v["times"] >= 2 else "OPPORTUNITY",
                source="CN_LHB",
                ticker=v["code"],
                company=v["name"],
                actor=f"机构席位（一周上榜 {v['times']} 次）",
                actor_tier="cn_lhb_period",
                action_label="本周机构净买入",
                source_label="龙虎榜",
                summary=f"本周累计净买入 {_fmt_cny(v['net'])}，上榜 {v['times']} 次。",
                event_date=span,
                value_usd=v["net"],
                is_watchlist=v["code"] in focus,
                score=92 if v["times"] >= 2 else 84,
                source_id=f"weekly:lhb:{v['code']}:{start}:{end}",
                sec_url=v["url"],
            )
        )
    for v in sell[:10]:
        sigs.append(
            SmartSignal(
                signal_type="RISK",
                source="CN_LHB",
                ticker=v["code"],
                company=v["name"],
                actor=f"机构席位（一周上榜 {v['times']} 次）",
                actor_tier="cn_lhb_period",
                action_label="本周机构净卖出",
                source_label="龙虎榜",
                summary=f"本周累计净卖出 {_fmt_cny(abs(v['net']))}，上榜 {v['times']} 次。",
                event_date=span,
                value_usd=abs(v["net"]),
                is_watchlist=v["code"] in focus,
                score=88,
                source_id=f"weekly:lhb_sell:{v['code']}:{start}:{end}",
                sec_url=v["url"],
            )
        )
    for (code, direction), v in sorted(holders.items(), key=lambda kv: -kv[1]["value"])[:20]:
        sigs.append(
            SmartSignal(
                signal_type="OPPORTUNITY" if direction == "增持" else "RISK",
                source="CN_HOLDER",
                ticker=code,
                company=v["name"],
                actor="、".join(v["holders"][:2]) or "重要股东",
                actor_tier="cn_holder_buy" if direction == "增持" else "cn_holder_sell",
                action_label=f"本周股东{direction}",
                source_label="股东增减持",
                summary=f"本周{direction} {_fmt_cny(v['value'])}，共 {v['times']} 笔。",
                event_date=span,
                value_usd=v["value"],
                is_watchlist=code in focus,
                score=86,
                source_id=f"weekly:holder:{code}:{direction}:{start}:{end}",
                sec_url=v["url"],
            )
        )
    for code, v in sorted(blocks.items(), key=lambda kv: kv[1]["worst_premium"])[:10]:
        if code not in focus and (v["worst_premium"] > -8.0 or v["amount"] < DISC_MIN_AMOUNT):
            continue
        sigs.append(
            SmartSignal(
                signal_type="RISK",
                source="CN_BLOCK",
                ticker=code,
                company=v["name"],
                actor=f"买方：{v['buyer'] or '未披露'} ／ 卖方：{v['seller'] or '未披露'}",
                actor_tier="cn_block_discount",
                action_label="本周大宗折价出货",
                source_label="大宗交易",
                summary=f"最深折价 {v['worst_premium']:+.2f}%，成交 {v['times']} 笔合计 {_fmt_cny(v['amount'])}。",
                event_date=span,
                value_usd=v["amount"],
                delta_pct=v["worst_premium"],
                is_watchlist=code in focus,
                score=86,
                source_id=f"weekly:block:{code}:{start}:{end}",
                sec_url=v["url"],
            )
        )
    for row in risky[:10]:
        code = str(row.get("code") or "")
        sigs.append(
            SmartSignal(
                signal_type="RISK",
                source="CN_NOTICE",
                ticker=code,
                company=str(row.get("name") or code),
                actor="公司公告",
                actor_tier="cn_notice",
                action_label="本周风险公告",
                source_label="公告",
                summary=str(row.get("title") or "").strip(),
                event_date=str(row.get("notice_date") or "")[:10],
                is_watchlist=code in focus,
                score=90,
                source_id=f"weekly:notice:{code}:{start}:{end}",
                sec_url=str(row.get("url") or ""),
            )
        )
    return sigs


def build_cn_weekly(
    *,
    cfg: dict[str, Any],
    watch_symbols: Iterable[str] = (),
    now: datetime | None = None,
    client: CnMarketClient | None = None,
) -> WeeklyDigest:
    """抓取一周数据并生成周报。网络失败时降级为「覆盖不足」版本，仍然发出。"""
    start, end = week_range(now)
    today_cn = (now or datetime.now(CST)).astimezone(CST).strftime("%m-%d")
    core_codes = {
        str(s.get("code") or "").strip()
        for s in (cfg.get("watchlist", {}).get("core_stocks") or [])
        if s.get("code")
    }
    focus = core_codes | {str(s).strip() for s in watch_symbols if str(s).strip()}

    cli = client or CnMarketClient(endpoints=cfg.get("endpoints"))
    coverage: dict[str, str] = {}
    scanned = {"lhb": 0, "block": 0, "holder": 0, "notice": 0}
    lhb_rows: list[dict[str, Any]] = []
    holder_rows: list[dict[str, Any]] = []
    block_rows: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []
    for name, fetch in (
        ("lhb", lambda: cli.fetch_lhb_institution_stats(page_size=100)),
        ("holder", lambda: cli.fetch_holder_changes(page_size=100)),
        ("block", lambda: cli.fetch_block_trades(page_size=100)),
        ("notice", lambda: cli.fetch_major_notices(page_size=100, pages=6)),
    ):
        try:
            rows = fetch()
        except Exception as exc:  # noqa: BLE001
            coverage[name] = f"读取失败（{type(exc).__name__}），本期该维度不完整"
            rows = []
        scanned[name] = len(rows)
        if name == "lhb":
            lhb_rows = rows
        elif name == "holder":
            holder_rows = rows
        elif name == "block":
            block_rows = rows
        else:
            notices = rows

    lhb = aggregate_lhb(lhb_rows, start, end)
    holders = aggregate_holders(holder_rows, start, end)
    blocks = aggregate_blocks(block_rows, start, end)
    risky = pick_risky_notices(notices, start, end)

    for key, label in (
        ("RPT_ORGANIZATION_TRADE_DETAILS", "lhb"),
        ("RPT_SHARE_HOLDER_INCREASE", "holder"),
        ("RPT_DATA_BLOCKTRADE", "block"),
        ("公告", "notice"),
    ):
        if key in cli.coverage:
            coverage[key] = cli.coverage[key]
        elif label not in coverage:
            coverage[label] = f"取得 {scanned[label]} 条"

    markdown = render_weekly(
        start=start,
        end=end,
        lhb=lhb,
        holders=holders,
        blocks=blocks,
        risky=risky,
        coverage=coverage,
        scanned=scanned,
        today_cn=today_cn,
    )
    signals = _build_signals(start=start, end=end, lhb=lhb, holders=holders, blocks=blocks, risky=risky, focus=focus)
    title = f"📈 {today_cn} A股聪明钱周报｜{start.strftime('%m-%d')}~{end.strftime('%m-%d')}"
    return WeeklyDigest(
        title=title,
        markdown=markdown,
        signals=signals,
        window_start=start.isoformat(),
        window_end=end.isoformat(),
        coverage=coverage,
        trades_days=sum(1 for d in range((end - start).days + 1) if (start + timedelta(days=d)).weekday() < 5),
    )
