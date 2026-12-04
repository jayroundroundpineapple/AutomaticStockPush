"""China A-share smart-money denoising, scoring, ETF flow diff, and signal classification."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from src.analyzer import AnalysisBundle, SmartSignal
from src.cn_client import CnMarketClient
from src.cn_stake import classify_event, extract_equity_change, is_stake_notice, stake_summary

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
    price: float | None
    change_pct: float | None
    delta_shares: float | None
    est_flow_cny: float | None
    turnover_cny: float | None
    start_date: str = ""
    end_date: str = ""
    quote_at: str = ""
    provider: str = ""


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

    coverage: dict[str, str] = field(default_factory=dict)
    market_news: list[SmartSignal] = field(default_factory=list)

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


def _fmt_cny(val: float | None) -> str:
    if val is None:
        return "金额待核实"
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
        provider = curr.get("provider", "东方财富")
        if prev and prev.get("provider", "东方财富") != provider:
            prev = prev.get("other_sources", {}).get(provider, {})
        if curr.get("quote_date") and curr["quote_date"] == prev.get("quote_date"):
            prev = prev.get("prior", {})
        sh_curr = float(curr.get("shares") or 0.0)
        sh_prev = float(prev.get("shares") or 0.0)
        price = float(curr.get("price") or 0.0)
        start = str(prev.get("baseline_date") or prev.get("quote_date") or "")
        end = str(curr.get("quote_date") or "")
        # f38 is a quote snapshot, with no separately verified fund disclosure date.
        comparable = sh_prev > 0 and sh_curr > 0 and start and end and start < end
        delta_sh = sh_curr - sh_prev if comparable else None
        est_flow = delta_sh * price if delta_sh is not None and price > 0 else None
        flows.append(
            CnEtfFlow(
                code=code,
                name=str(curr.get("name") or code),
                role=str(curr.get("role") or ""),
                date=end,
                start_date=start, end_date=end, quote_at=curr.get("quote_at", ""), provider=provider,
                price=curr.get("price"),
                change_pct=curr.get("change_pct"),
                delta_shares=delta_sh,
                est_flow_cny=est_flow,
                turnover_cny=curr.get("turnover_cny"),
            )
        )
    flows.sort(key=lambda x: (x.est_flow_cny is not None, abs(x.est_flow_cny or 0)), reverse=True)
    return flows


def _revision(key: str, row: dict[str, Any]) -> str:
    # Keep the event's stable identity for delivery while revisiting revised facts.
    raw = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return f"revision:{key}:{sha256(raw).hexdigest()[:20]}"


def _notice_stage(title: str, progress: str | None) -> str:
    if progress:
        return "progress"
    if any(word in title for word in ("增持", "减持", "回购")) and any(
        word in title for word in ("实施结果", "实施完成", "实施完毕", "届满", "终止", "取消")
    ):
        return "progress"
    if "计划" in title or "预披露" in title or "拟" in title:
        return "plan"
    return "disclosure"


def _institutional_seat(name: str) -> bool | None:
    # The broker's name does not disclose its underlying customer's identity.
    return ("机构专用" in name) if name and name not in {"-", "未披露", "未知"} else None


def _classify_block_trade(
    buyer: str,
    seller: str,
    prem: float,
    min_disc: float,
) -> tuple[str, str, str, str, str]:
    """Classify a block trade into (signal_type, actor_tier, action_label, tag, one_liner)."""
    buyer_inst = bool(_institutional_seat(buyer))
    seller_inst = bool(_institutional_seat(seller))
    if prem <= -min_disc:
        return (
            "RISK",
            "cn_block_discount",
            "大宗交易【折价出货避雷】",
            "折价出货避雷",
            "卖方接受大幅折价变现，短期需警惕接盘方在二级市场形成抛压。",
        )
    if buyer_inst and not seller_inst and prem >= -1.0:
        return (
            "OPPORTUNITY",
            "cn_block_inst_buy",
            "大宗交易【偏多接盘】",
            "偏多接盘",
            "机构专用席位平/溢价承接非机构筹码，属于偏积极的承接信号。",
        )
    if buyer_inst and seller_inst:
        return (
            "WATCHLIST_INFO",
            "cn_block_neutral",
            "大宗交易【中性换手】",
            "中性换手",
            "买卖双方均为机构专用席位，属机构间筹码换手，不代表单边看多或砸盘。",
        )
    return (
        "WATCHLIST_INFO",
        "cn_block_neutral",
        "大宗交易【中性换手】",
        "中性换手",
        "席位间正常协议换手且折溢价温和，单凭此笔难以判断明确单边方向。",
    )


def _lhb_period(reason: str) -> str:
    if any(term in reason for term in ("连续", "累计", "三个交易日", "五个交易日")):
        return "multi_day"
    if any(term in reason for term in ("当日", "单日", "日涨幅", "日跌幅", "日换手", "日振幅", "日收盘")):
        return "day"
    return "unknown"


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
    prior_watermark = max((k.removeprefix("watermark:notice:") for k in seen_events if k.startswith("watermark:notice:")), default="")
    if isinstance(client, CnMarketClient):
        client.notice_watermark = prior_watermark
        cursor = max((k for k in seen_events if k.startswith("notice_cursor:")), default="")
        if cursor:
            client.notice_state = json.loads(cursor.split(":", 2)[2])
        for key in seen_events:
            if key.startswith("watermark:feed:"):
                _, _, source, day = key.split(":", 3)
                client.source_dates[source] = max(day, client.source_dates.get(source, ""))
    stake_budget = max(0, int(th.get("max_stake_fetch", 6)))
    stake_pages = max(1, int(th.get("max_stake_pages", 2)))
    stake_pages_deep = max(stake_pages, int(th.get("max_stake_pages_deep", 4)))
    stake_fetched = stake_hits = stake_structured = 0
    notices = client.fetch_major_notices(page_size=60, pages=max(2, int(th.get("max_notice_pages", 20))))
    for n in notices:
        code = n["code"]
        title = n["title"]
        is_watched = code in core_codes
        hit_risk = next((k for k in HIGH_RISK_NOTICE_KWS if k in title), None)
        hit_opp = next((k for k in HIGH_OPP_NOTICE_KWS if k in title), None)
        is_stake = is_stake_notice(title)
        progress = next((k for k in ("申请撤销", "申请解除", "撤销退市风险警示", "解除退市风险警示", "解除留置", "终止调查", "更正", "进展") if k in title), "")
        if not (is_watched or hit_risk or hit_opp or is_stake):
            continue

        # Only stake-change filings need the body download; the budget keeps a burst of
        # 权益变动 notices from turning into an unbounded crawl of the content API.
        stake_ev = None
        if is_stake:
            stake_hits += 1
            if stake_fetched < stake_budget and hasattr(client, "fetch_notice_text"):
                stake_fetched += 1
                # 详式 reports run 4-6 upstream pages and keep the 变动表 in 第四节,
                # so they need more headroom than the 2-page 简式 default.
                depth = stake_pages_deep if "详式" in title else stake_pages
                body = client.fetch_notice_text(n["id"], max_pages=depth)
                if body:
                    stake_ev = extract_equity_change(title, body)
            if stake_ev is not None:
                stake_structured += 1

        ev_id = f"notice:{n['id']}"
        rev = _revision(ev_id, {**n, "stake": stake_ev.key_facts() if stake_ev else ""})
        if rev in new_seen:
            continue

        # Progress wording ("申请撤销退市风险警示") must outrank the risk keyword it
        # contains, but a structured stake event must not be demoted by "更正 / 进展".
        if progress and stake_ev is None:
            sig_type, action_lbl, score = "WATCHLIST_INFO", f"事项进展（{progress}）", 55
        elif hit_risk:
            sig_type, action_lbl = "RISK", f"风险公告（{hit_risk}）"
            score = 96 if (is_watched or hit_risk in ("立案调查", "立案告知书", "留置", "退市风险")) else 88
        elif stake_ev is not None:
            sig_type, action_lbl, score = classify_event(stake_ev)
        elif hit_opp:
            sig_type, action_lbl = "OPPORTUNITY", f"公司事项（{hit_opp}）"
            score = 90 if is_watched else 82
        else:
            sig_type, action_lbl, score = "WATCHLIST_INFO", "自选常规公告", 50

        evidence: dict[str, Any] = {"stage": _notice_stage(title, progress), "notice_title": title}
        if stake_ev is not None:
            evidence["stake"] = stake_ev.key_facts()

        sig = SmartSignal(
            signal_type=sig_type, source="CN_STAKE" if stake_ev is not None else "CN_NOTICE",
            ticker=code, company=n["name"],
            actor=(stake_ev.holder or n["name"]) if stake_ev is not None else n["name"],
            actor_tier="cn_stake" if stake_ev is not None else "cn_notice",
            summary=stake_summary(stake_ev) if stake_ev is not None else title,
            filing_date=n["notice_date"], filing_at=n.get("published_at", ""),
            action_label=action_lbl,
            source_label="举牌 / 权益变动报告书" if stake_ev is not None else "上市公司公告",
            is_watchlist=is_watched, sec_url=n["url"], score=score, source_id=ev_id,
            evidence=evidence,
        )
        if is_watched:
            bundle.watchlist_signals.append(sig)
        if sig_type == "RISK":
            bundle.risk_signals.append(sig)
        elif sig_type == "OPPORTUNITY":
            bundle.opportunity_signals.append(sig)
        elif not is_watched:
            bundle.market_news.append(sig)
        new_seen.update((ev_id, rev))

    if stake_hits:
        coverage = getattr(client, "coverage", None)
        if isinstance(coverage, dict):
            coverage["举牌/权益变动"] = f"命中 {stake_hits} 条，取正文 {stake_fetched} 条，结构化 {stake_structured} 条"

    if isinstance(getattr(client, "next_notice_state", None), dict) and client.next_notice_state:
        encoded = json.dumps(client.next_notice_state, ensure_ascii=False, separators=(",", ":"))
        new_seen.add(f"notice_cursor:{time.time_ns()}:{encoded}")

    holder_rows: list[dict[str, Any]] = []
    lhb_rows: list[dict[str, Any]] = []
    block_rows: list[dict[str, Any]] = []
    curr_etf_snap = dict(prev_etf_snap)

    # 2) Post-market deep smart-money feeds (daily mode)
    if mode == "daily":
        holder_rows = client.fetch_holder_changes(page_size=60)
        for h in holder_rows:
            code = h["code"]
            is_watched = code in core_codes
            val = h["est_value_cny"]
            ratio = h["change_ratio_pct"]
            is_inc = h["direction"] == "增持"
            if not is_inc and h["direction"] != "减持":
                continue
            if not (is_watched or (val is not None and val >= (min_inc if is_inc else min_dec))
                    or (ratio is not None and ratio >= (1 if is_inc else 2))):
                continue
            ev_id = f"holder:{code}:{h['holder']}:{h['event_date']}:{h.get('market', '')}:{h['direction']}:{h.get('start_date', '')}"
            rev = _revision(ev_id, h)
            if rev in new_seen:
                continue
            direction = h["direction"]
            facts = [f"{h.get('market') or ''}{direction} {h['shares']:,.0f} 股"]
            facts.append("按披露均价估算 " + _fmt_cny(val) if val is not None else "未给出成交均价，金额待核实")
            if ratio is not None:
                facts.append(f"变动占总股本 {abs(ratio):.2f}%")
            if h["after_ratio_pct"] is not None:
                facts.append(f"变动后持股 {h['after_ratio_pct']:.2f}%")
            sig = SmartSignal(
                signal_type="OPPORTUNITY" if is_inc else "RISK", source="CN_HOLDER",
                ticker=code, company=h["name"], actor=h["holder"] or "重要股东",
                actor_tier="cn_holder_buy" if is_inc else "cn_holder_sell", summary="，".join(facts),
                period_start=h.get("start_date", ""), event_date=h["event_date"], filing_date=h["notice_date"],
                action_label="股东" + direction, source_label="股东增减持", value_usd=val or 0,
                delta_pct=(1 if is_inc else -1) * abs(ratio or 0), is_watchlist=is_watched,
                sec_url=h["url"], score=90 if is_watched else 80, source_id=ev_id,
                evidence={"stage": "reported_change", "direction": direction,
                          "shares": h["shares"], "est_value_cny": val},
            )
            if is_watched:
                bundle.watchlist_signals.append(sig)
            (bundle.opportunity_signals if is_inc else bundle.risk_signals).append(sig)
            new_seen.update((ev_id, rev))

        lhb_rows = client.fetch_lhb_institution_stats(page_size=80)
        for row in lhb_rows:
            code = row["code"]
            reason = row.get("reason", "")
            ev_id = f"lhb:{code}:{row['trade_date']}:{reason}"
            rev = _revision(ev_id, row)
            if rev in new_seen:
                continue
            net = row["net_buy_cny"]
            if net is None or net == 0:
                continue
            is_buy = net > 0
            is_watched = code in core_codes
            seats = row["buy_seats" if is_buy else "sell_seats"] or 0
            if abs(net) < (min_lhb_buy if is_buy else min_lhb_sell) or (seats < min_lhb_seats and not is_watched):
                continue
            signal_type = ("CONSENSUS" if seats >= min_lhb_seats else "OPPORTUNITY") if is_buy else "RISK"
            label = "机构席位净买入" if is_buy else "机构席位净卖出"
            seat_text = "、".join(f"{direction}方 {int(n)} 个机构席位" for direction, n in
                                 (("买", row["buy_seats"]), ("卖", row["sell_seats"])) if n is not None)
            price_text = f"。上榜日涨跌 {row['change_pct']:+.2f}%" if row.get("change_pct") is not None else ""
            sig = SmartSignal(
                signal_type=signal_type, source="CN_LHB", ticker=code, company=row["name"],
                actor=seat_text or "龙虎榜机构专用席位", actor_tier=("cn_lhb_period" if not reason or "连续" in reason or "累计" in reason else "cn_lhb_day"),
                action_label=label, source_label="龙虎榜",
                summary=(f"{label} {_fmt_cny(abs(net))}。买入 {_fmt_cny(row['buy_amt_cny'])}，"
                         f"卖出 {_fmt_cny(row['sell_amt_cny'])}{price_text}。上榜原因：{reason or '未披露'}。"),
                event_date=row["trade_date"], value_usd=abs(net), is_watchlist=is_watched, sec_url=row["url"],
                score=94 if seats >= 3 or abs(net) >= 150_000_000 else (86 if is_buy else 82),
                source_id=ev_id,
                evidence={"buy_amt_cny": row["buy_amt_cny"], "sell_amt_cny": row["sell_amt_cny"],
                          "net_buy_cny": net, "buy_seats": row["buy_seats"], "sell_seats": row["sell_seats"],
                          "period_kind": _lhb_period(reason), "reason": reason},
            )
            if is_watched:
                bundle.watchlist_signals.append(sig)
            elif signal_type == "CONSENSUS":
                bundle.non_watchlist_consensus.append(sig)
            (bundle.opportunity_signals if is_buy else bundle.risk_signals).append(sig)
            new_seen.update((ev_id, rev))

        filter_flat_cross = bool(th.get("filter_inst_flat_cross", False))
        flat_cross_band = float(th.get("inst_flat_cross_max_abs_pct", 0.5))
        block_rows = client.fetch_block_trades(page_size=80)
        for b in block_rows:
            code, amount, prem = b["code"], b["amount_cny"], b["premium_pct"]
            if amount is None or prem is None:
                bundle.stats["block_unverified"] = bundle.stats.get("block_unverified", 0) + 1
                continue
            if amount < min_block:
                continue
            buyer_inst = _institutional_seat(b["buyer"])
            seller_inst = _institutional_seat(b["seller"])
            if filter_flat_cross and buyer_inst and seller_inst and abs(prem) <= flat_cross_band:
                bundle.stats["block_inst_cross_filtered"] = bundle.stats.get("block_inst_cross_filtered", 0) + 1
                continue
            detail = b.get("daily_rank")
            if detail is None:
                detail = f"{amount}:{b['deal_price']}:{b['buyer']}:{b['seller']}"
            ev_id = f"block:{code}:{b['trade_date']}:{detail}"
            rev = _revision(ev_id, b)
            if rev in new_seen:
                continue
            is_watched = code in core_codes
            sig_type, tier, action_lbl, block_tag, one_liner = _classify_block_trade(
                b["buyer"], b["seller"], prem, min_disc
            )
            risk = sig_type == "RISK"
            if not risk and sig_type != "OPPORTUNITY" and not is_watched:
                continue
            sig = SmartSignal(
                signal_type=sig_type,
                source="CN_BLOCK", ticker=code, company=b["name"],
                actor=f"买方：{b['buyer'] or '未披露'} ／ 卖方：{b['seller'] or '未披露'}",
                actor_tier=tier,
                summary=f"成交金额 {_fmt_cny(amount)}，成交价 ¥{b['deal_price']:.2f}，折溢价 {prem:+.2f}%。解读：{one_liner}",
                event_date=b["trade_date"], action_label=action_lbl,
                source_label="大宗交易", value_usd=amount, delta_pct=prem, is_watchlist=is_watched,
                sec_url=b["url"], score=86 if risk else (82 if sig_type == "OPPORTUNITY" else 76), source_id=ev_id,
                evidence={"buyer": b["buyer"], "seller": b["seller"],
                          "buyer_is_institution": buyer_inst,
                          "seller_is_institution": seller_inst,
                          "block_tag": block_tag, "one_liner": one_liner,
                          "amount_cny": amount, "deal_price": b["deal_price"],
                          "close_price": b.get("close_price"), "premium_pct": prem},
            )
            if is_watched:
                bundle.watchlist_signals.append(sig)
            if risk:
                bundle.risk_signals.append(sig)
            elif sig_type == "OPPORTUNITY" and not is_watched:
                bundle.opportunity_signals.append(sig)
            new_seen.update((ev_id, rev))

        fetched_etfs = client.fetch_etf_snapshots(etf_cfgs)
        if fetched_etfs:
            bundle.etf_flows = diff_cn_etf_snapshots(prev_etf_snap, fetched_etfs, today_str)
            for code, snapshot in fetched_etfs.items():
                old = prev_etf_snap.get(code, {})
                old_source = old.get("provider", "东方财富")
                provider = snapshot.get("provider", "东方财富")
                by_source = dict(old.get("other_sources", {}))
                if old and old_source != provider:
                    by_source[old_source] = {k: v for k, v in old.items() if k != "other_sources"}
                    old = by_source.pop(provider, {})
                day = snapshot.get("quote_date", "")
                if snapshot.get("shares") and day and day >= old.get("quote_date", ""):
                    prior = old.get("prior", {}) if day == old.get("quote_date") else {
                        k: v for k, v in old.items() if k not in ("prior", "other_sources")}
                    curr_etf_snap[code] = dict(snapshot, prior=prior, other_sources=by_source)

    for lst in (
        bundle.watchlist_signals,
        bundle.non_watchlist_consensus,
        bundle.opportunity_signals,
        bundle.risk_signals,
    ):
        lst.sort(key=lambda s: (s.score, s.value_usd), reverse=True)

    if isinstance(client, CnMarketClient) and isinstance(getattr(client, "completed_dates", None), dict):
        new_seen.update(f"watermark:feed:{source}:{day}" for source, day in client.completed_dates.items())
    bundle.coverage = dict(getattr(client, "coverage", {}))
    bundle.stats = {
        **bundle.stats,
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
