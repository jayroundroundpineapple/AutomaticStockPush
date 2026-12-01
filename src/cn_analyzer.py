"""China A-share smart-money denoising, scoring, ETF flow diff, and signal classification."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from src.analyzer import AnalysisBundle, SmartSignal
from src.cn_client import CnMarketClient

CST = timezone(timedelta(hours=8))

HIGH_RISK_NOTICE_KWS: tuple[str, ...] = (
    "立案调查",
    "立案告知书",
    "留置",
    "退市风险",
    "预亏",
    "业绩大幅下降",
    "清仓减持",
    "实控人变更",
    "违规担保",
    "终止上市",
)

HIGH_OPP_NOTICE_KWS: tuple[str, ...] = (
    "举牌",
    "权益变动报告书",
    "回购注销",
    "集中竞价交易方式回购",
    "业绩预增",
    "业绩快报",
    "增持计划",
    "中标",
    "重大合同",
)


@dataclass
class CnEtfFlow:
    code: str
    name: str
    role: str
    date: str
    price: float
    change_pct: float
    delta_shares: float
    est_flow_cny: float
    turnover_cny: float


@dataclass
class CnAnalysisBundle:
    generated_at: str
    lookback_window: str = ""
    core_stocks: list[dict[str, str]] = field(default_factory=list)
    watchlist_signals: list[SmartSignal] = field(default_factory=list)
    non_watchlist_consensus: list[SmartSignal] = field(default_factory=list)
    opportunity_signals: list[SmartSignal] = field(default_factory=list)
    risk_signals: list[SmartSignal] = field(default_factory=list)
    etf_flows: list[CnEtfFlow] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    def to_generic_bundle(self) -> AnalysisBundle:
        return AnalysisBundle(
            generated_at=self.generated_at,
            lookback_window=self.lookback_window,
            watchlist_signals=self.watchlist_signals,
            non_watchlist_consensus=self.non_watchlist_consensus,
            opportunity_signals=self.opportunity_signals,
            risk_signals=self.risk_signals,
            stats=self.stats,
        )


def _fmt_cny(val: float) -> str:
    abs_v = abs(val)
    sign = "-" if val < 0 else ""
    if abs_v >= 1e8:
        return f"{sign}{abs_v / 1e8:.2f} 亿元"
    if abs_v >= 1e4:
        return f"{sign}{abs_v / 1e4:,.0f} 万元"
    return f"{sign}{abs_v:,.0f} 元"


def diff_cn_etf_snapshots(
    prev_snap: dict[str, dict[str, Any]],
    curr_snap: dict[str, dict[str, Any]],
    date_str: str,
) -> list[CnEtfFlow]:
    flows: list[CnEtfFlow] = []
    for code, curr in curr_snap.items():
        prev = prev_snap.get(code, {})
        sh_curr = float(curr.get("shares") or 0.0)
        sh_prev = float(prev.get("shares") or 0.0)
        price = float(curr.get("price") or 0.0)
        delta_sh = (sh_curr - sh_prev) if (sh_prev > 0 and sh_curr > 0) else 0.0
        est_flow = delta_sh * price
        flows.append(
            CnEtfFlow(
                code=code,
                name=str(curr.get("name") or code),
                role=str(curr.get("role") or ""),
                date=date_str,
                price=price,
                change_pct=float(curr.get("change_pct") or 0.0),
                delta_shares=delta_sh,
                est_flow_cny=est_flow,
                turnover_cny=float(curr.get("turnover_cny") or 0.0),
            )
        )
    flows.sort(key=lambda x: abs(x.est_flow_cny) if x.est_flow_cny != 0 else x.turnover_cny, reverse=True)
    return flows


def run_cn_analysis(
    client: CnMarketClient,
    cfg: dict[str, Any],
    seen_events: set[str],
    prev_etf_snap: dict[str, dict[str, Any]],
    mode: str = "daily",
) -> tuple[CnAnalysisBundle, set[str], dict[str, dict[str, Any]]]:
    """Run full China A-share smart-money collection, denoising, and signal classification."""
    now_cst = datetime.now(CST)
    now_str = now_cst.strftime("%Y-%m-%d %H:%M:%S CST")
    today_str = now_cst.strftime("%Y-%m-%d")

    wl_cfg = cfg.get("watchlist", {})
    core_stocks: list[dict[str, str]] = wl_cfg.get("core_stocks", [])
    core_codes = {str(s["code"]).strip() for s in core_stocks if s.get("code")}
    etf_cfgs = wl_cfg.get("sector_etfs", [])
    th = cfg.get("thresholds", {})

    min_inc = float(th.get("min_holder_increase_cny", 10_000_000))
    min_dec = float(th.get("min_holder_decrease_cny", 50_000_000))
    min_lhb_buy = float(th.get("min_lhb_inst_net_buy_cny", 50_000_000))
    min_lhb_sell = float(th.get("min_lhb_inst_net_sell_cny", 80_000_000))
    min_lhb_seats = int(th.get("min_lhb_inst_seats", 2))
    min_block = float(th.get("min_block_trade_cny", 30_000_000))
    min_disc = float(th.get("min_block_discount_pct", 8.0))

    bundle = CnAnalysisBundle(
        generated_at=now_str,
        lookback_window=today_str,
        core_stocks=core_stocks,
    )
    new_seen = set(seen_events)

    # 1) Major company notices (runs in BOTH intraday & daily for fast alpha!)
    notices = client.fetch_major_notices(page_size=60, pages=1 if mode == "intraday" else int(th.get("max_notice_pages", 2)))
    for n in notices:
        ev_id = f"notice:{n['id']}"
        if ev_id in new_seen:
            continue
        code = n["code"]
        title = n["title"]
        is_watched = code in core_codes
        hit_risk = next((k for k in HIGH_RISK_NOTICE_KWS if k in title), None)
        hit_opp = next((k for k in HIGH_OPP_NOTICE_KWS if k in title), None)
        if not is_watched and not hit_risk and not hit_opp:
            continue

        if hit_risk:
            sig_type, action_lbl = "RISK", f"重大风险({hit_risk})"
            score = 96 if (is_watched or hit_risk in ("立案调查", "立案告知书", "留置", "退市风险")) else 88
        elif hit_opp:
            sig_type, action_lbl = "OPPORTUNITY", f"重大利好({hit_opp})"
            score = 90 if is_watched else 82
        else:
            sig_type, action_lbl = "WATCHLIST_INFO", "自选重要公告"
            score = 72

        sig = SmartSignal(
            signal_type=sig_type,
            source="CN_NOTICE",
            ticker=code,
            company=n["name"],
            actor=f"公司公告 ({n['name']})",
            actor_tier="cn_notice",
            summary=f"发布公告：**{title}**",
            event_date=n["notice_date"] or today_str,
            filing_date=n["notice_date"] or today_str,
            action_label=action_lbl,
            source_label="A股上市公司公告",
            is_watchlist=is_watched,
            sec_url=n["url"],
            score=score,
        )
        if is_watched:
            bundle.watchlist_signals.append(sig)
        if sig_type == "RISK":
            bundle.risk_signals.append(sig)
        elif sig_type == "OPPORTUNITY":
            bundle.opportunity_signals.append(sig)
        new_seen.add(ev_id)

    holder_rows: list[dict[str, Any]] = []
    lhb_rows: list[dict[str, Any]] = []
    block_rows: list[dict[str, Any]] = []
    curr_etf_snap = dict(prev_etf_snap)

    # 2) Post-market deep smart-money feeds (daily mode)
    if mode == "daily":
        holder_rows = client.fetch_holder_changes(page_size=60)
        for h in holder_rows:
            ev_id = f"holder:{h['code']}:{h['holder']}:{h['event_date']}:{int(h['shares'])}"
            if ev_id in new_seen:
                continue
            code = h["code"]
            is_watched = code in core_codes
            val = h["est_value_cny"]
            is_inc = "增" in h["direction"]
            is_dec = "减" in h["direction"]

            if is_inc and (val >= min_inc or is_watched or h["change_ratio_pct"] >= 1.0):
                sig = SmartSignal(
                    signal_type="OPPORTUNITY",
                    source="CN_HOLDER",
                    ticker=code,
                    company=h["name"],
                    actor=h["holder"] or "重要股东",
                    actor_tier="cn_holder_buy",
                    summary=(
                        f"二级市场增持 **`{h['shares']:,.0f}` 股**（估算 **{_fmt_cny(val)}**，"
                        f"占总股本 `+{h['change_ratio_pct']:.2f}%`，增持后持股 `{h['after_ratio_pct']:.2f}%`）"
                    ),
                    event_date=h["event_date"],
                    filing_date=h["notice_date"],
                    action_label="股东增持",
                    source_label="A股股东增减持",
                    value_usd=val,
                    delta_pct=h["change_ratio_pct"],
                    is_watchlist=is_watched,
                    sec_url=h["url"],
                    score=90 if (is_watched or val >= 50_000_000) else 78,
                )
                if is_watched:
                    bundle.watchlist_signals.append(sig)
                bundle.opportunity_signals.append(sig)
                new_seen.add(ev_id)

            elif is_dec and (val >= min_dec or h["change_ratio_pct"] >= 2.0 or (is_watched and val >= 10_000_000)):
                sig = SmartSignal(
                    signal_type="RISK",
                    source="CN_HOLDER",
                    ticker=code,
                    company=h["name"],
                    actor=h["holder"] or "重要股东",
                    actor_tier="cn_holder_sell",
                    summary=(
                        f"减持 **`{h['shares']:,.0f}` 股**（估算套现 **{_fmt_cny(val)}**，"
                        f"占总股本 `-{h['change_ratio_pct']:.2f}%`，剩余 `{h['after_ratio_pct']:.2f}%`）"
                    ),
                    event_date=h["event_date"],
                    filing_date=h["notice_date"],
                    action_label="股东大额减持",
                    source_label="A股股东增减持",
                    value_usd=val,
                    delta_pct=-h["change_ratio_pct"],
                    is_watchlist=is_watched,
                    sec_url=h["url"],
                    score=92 if (is_watched or h["change_ratio_pct"] >= 3.0) else 80,
                )
                if is_watched:
                    bundle.watchlist_signals.append(sig)
                bundle.risk_signals.append(sig)
                new_seen.add(ev_id)

        lhb_rows = client.fetch_lhb_institution_stats(page_size=80)
        for row in lhb_rows:
            ev_id = f"lhb:{row['code']}:{row['trade_date']}"
            if ev_id in new_seen:
                continue
            code = row["code"]
            is_watched = code in core_codes
            net = row["net_buy_cny"]
            if net >= min_lhb_buy and (row["buy_seats"] >= min_lhb_seats or is_watched):
                sig = SmartSignal(
                    signal_type="CONSENSUS" if row["buy_seats"] >= min_lhb_seats else "OPPORTUNITY",
                    source="CN_LHB",
                    ticker=code,
                    company=row["name"],
                    actor=f"{row['buy_seats']} 家机构专用席位买 / {row['sell_seats']} 家卖",
                    actor_tier="cn_lhb_inst",
                    summary=(
                        f"龙虎榜机构净买入 **{_fmt_cny(net)}**（买 {_fmt_cny(row['buy_amt_cny'])} / 卖 {_fmt_cny(row['sell_amt_cny'])}，"
                        f"当日涨跌 `{row['change_pct']:+.2f}%`）"
                    ),
                    event_date=row["trade_date"],
                    filing_date=row["trade_date"],
                    action_label="机构龙虎榜共振买入",
                    source_label="A股龙虎榜机构席位",
                    value_usd=net,
                    is_watchlist=is_watched,
                    sec_url=row["url"],
                    score=94 if (row["buy_seats"] >= 3 or net >= 150_000_000) else 86,
                )
                if is_watched:
                    bundle.watchlist_signals.append(sig)
                else:
                    bundle.non_watchlist_consensus.append(sig)
                bundle.opportunity_signals.append(sig)
                new_seen.add(ev_id)

            elif net <= -min_lhb_sell and (row["sell_seats"] >= min_lhb_seats or is_watched):
                sig = SmartSignal(
                    signal_type="RISK",
                    source="CN_LHB",
                    ticker=code,
                    company=row["name"],
                    actor=f"{row['sell_seats']} 家机构专用席位净卖出",
                    actor_tier="cn_lhb_inst_sell",
                    summary=(
                        f"龙虎榜机构净卖出 **{_fmt_cny(abs(net))}**（买 {_fmt_cny(row['buy_amt_cny'])} / 卖 {_fmt_cny(row['sell_amt_cny'])}，"
                        f"当日涨跌 `{row['change_pct']:+.2f}%`）"
                    ),
                    event_date=row["trade_date"],
                    filing_date=row["trade_date"],
                    action_label="机构龙虎榜集中撤退",
                    source_label="A股龙虎榜机构席位",
                    value_usd=abs(net),
                    is_watchlist=is_watched,
                    sec_url=row["url"],
                    score=90 if (row["sell_seats"] >= 3 or abs(net) >= 150_000_000) else 82,
                )
                if is_watched:
                    bundle.watchlist_signals.append(sig)
                bundle.risk_signals.append(sig)
                new_seen.add(ev_id)

        block_rows = client.fetch_block_trades(page_size=80)
        for b in block_rows:
            ev_id = f"block:{b['code']}:{b['trade_date']}:{int(b['amount_cny'])}"
            if ev_id in new_seen or b["amount_cny"] < min_block:
                continue
            code = b["code"]
            is_watched = code in core_codes
            prem = b["premium_pct"]
            inst_buyer = "机构专用" in b["buyer"]

            if prem <= -min_disc:
                sig = SmartSignal(
                    signal_type="RISK",
                    source="CN_BLOCK",
                    ticker=code,
                    company=b["name"],
                    actor=f"买方:{b['buyer'] or '未知'} / 卖方:{b['seller'] or '未知'}",
                    actor_tier="cn_block_discount",
                    summary=f"大宗交易大幅折价 **`{prem:+.2f}%`** 成交 **{_fmt_cny(b['amount_cny'])}**（成交价 `¥{b['deal_price']:.2f}`）",
                    event_date=b["trade_date"],
                    filing_date=b["trade_date"],
                    action_label="大宗高折价出货",
                    source_label="A股大宗交易",
                    value_usd=b["amount_cny"],
                    delta_pct=prem,
                    is_watchlist=is_watched,
                    sec_url=b["url"],
                    score=86 if is_watched else 78,
                )
                if is_watched:
                    bundle.watchlist_signals.append(sig)
                bundle.risk_signals.append(sig)
                new_seen.add(ev_id)

            elif inst_buyer and prem >= -1.0:
                sig = SmartSignal(
                    signal_type="OPPORTUNITY",
                    source="CN_BLOCK",
                    ticker=code,
                    company=b["name"],
                    actor="机构专用席位大宗接盘",
                    actor_tier="cn_block_inst_buy",
                    summary=f"机构专用席位以 **`{prem:+.2f}%`**（平/溢价）大宗接盘 **{_fmt_cny(b['amount_cny'])}**（成交价 `¥{b['deal_price']:.2f}`）",
                    event_date=b["trade_date"],
                    filing_date=b["trade_date"],
                    action_label="机构大宗平溢价接盘",
                    source_label="A股大宗交易",
                    value_usd=b["amount_cny"],
                    delta_pct=prem,
                    is_watchlist=is_watched,
                    sec_url=b["url"],
                    score=88 if is_watched else 82,
                )
                if is_watched:
                    bundle.watchlist_signals.append(sig)
                bundle.opportunity_signals.append(sig)
                new_seen.add(ev_id)

        fetched_etfs = client.fetch_etf_snapshots(etf_cfgs)
        if fetched_etfs:
            bundle.etf_flows = diff_cn_etf_snapshots(prev_etf_snap, fetched_etfs, today_str)
            curr_etf_snap = fetched_etfs

    for lst in (
        bundle.watchlist_signals,
        bundle.non_watchlist_consensus,
        bundle.opportunity_signals,
        bundle.risk_signals,
    ):
        lst.sort(key=lambda s: (s.score, s.value_usd), reverse=True)

    bundle.stats = {
        "notices_scanned": len(notices),
        "holder_rows": len(holder_rows),
        "lhb_rows": len(lhb_rows),
        "block_rows": len(block_rows),
        "watchlist_hits": len(bundle.watchlist_signals),
        "non_watchlist_consensus": len(bundle.non_watchlist_consensus),
        "opportunities": len(bundle.opportunity_signals),
        "risks": len(bundle.risk_signals),
    }
    return bundle, new_seen, curr_etf_snap
