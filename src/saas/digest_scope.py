"""Separate the public market report from subscriber-selected signals and issuer profiles."""
from dataclasses import dataclass, replace
import re

from src.watchlist_config import normalize


def pool(cfg, market):
    watch = cfg.get("watchlist", {})
    if market == "cn":
        return {str(s["code"]) for s in watch.get("core_stocks", []) if s.get("code")}
    return {normalize(s) for key in ("core_tickers", "qqq_proxy_components") for s in watch.get(key, [])}


def public_bundle(bundle, market, base, merged, mode):
    public = pool(base, market)
    private = pool(merged, market) - public
    def allowed(signal):
        if mode == "intraday" and signal.source in {"PRICE_ANOMALY", "CN_PRICE_ANOMALY"}:
            # This poll only queried symbols marked urgent by subscribers.
            return False
        return normalize(signal.ticker) not in private

    groups = {
        name: [signal for signal in getattr(bundle, name) if allowed(signal)]
        for name in ("watchlist_signals", "opportunity_signals", "risk_signals", "non_watchlist_consensus")
    }
    # These events already meet market-wide criteria regardless of subscriber interest.
    # Restore their ordinary market classification without the watchlist label or ranking bonus.
    for bucket in ("opportunity_signals", "risk_signals"):
        for signal in getattr(bundle, bucket):
            if normalize(signal.ticker) not in private:
                continue
            if market == "us" and signal.source == "ETF_CONSENSUS":
                ordinary = replace(signal, is_watchlist=False)
                groups[bucket].append(ordinary)
                groups["non_watchlist_consensus"].append(ordinary)
            if market == "cn" and signal.source in {"CN_NOTICE", "CN_STAKE"} and signal.evidence.get("notice_title"):
                if signal.source == "CN_STAKE":
                    ordinary_score = signal.score
                elif signal.signal_type == "RISK":
                    high = ("立案调查", "立案告知书", "留置", "退市风险")
                    ordinary_score = 96 if any(word in signal.action_label for word in high) else 88
                else:
                    ordinary_score = 82
                groups[bucket].append(replace(signal, is_watchlist=False, score=ordinary_score))
    for group in groups.values():
        group.sort(key=lambda s: (s.score, s.value_usd), reverse=True)
    stats = {**bundle.stats,
             "watchlist_hits": len(groups["watchlist_signals"]),
             "opportunities": len(groups["opportunity_signals"]),
             "risks": len(groups["risk_signals"]),
             "non_watchlist_consensus": len(groups["non_watchlist_consensus"])}
    if market == "cn":
        news = [s for s in bundle.market_news if not s.is_watchlist or allowed(s)]
        return replace(bundle, **groups, stats=stats, market_news=news, core_stocks=list(base.get("watchlist", {}).get("core_stocks", [])))

    default_profiles = {normalize(s) for s in base.get("watchlist", {}).get("spotlight_tickers", ["NVDA","MU","SPCX"])}
    upcoming = [e for e in bundle.upcoming_events if e.get("kind") == "MACRO"
                or (e.get("symbol") and normalize(e["symbol"]) in public)]
    earnings = sum(e.get("kind") == "EARNINGS" for e in upcoming)
    notes = []
    for line in bundle.coverage_notes:
        targeted = re.match(r"(?:自选 |SEC 8-K 自选 |SEC 8-K · )([A-Za-z0-9.-]+) ", line)
        if targeted and normalize(targeted[1]) in private:
            continue
        if line.startswith("Finnhub 财报日历 ·"):
            line = re.sub(r"命中 \d+ 项", f"公共池命中 {earnings} 项", line)
        if private and line.startswith("SEC 原文未解析 "):
            line = "部分 SEC 原文未解析，下轮重试"
        notes.append(line)
    if private:
        # The merged scan's raw filing counts include issuer-targeted queries.
        stats = {k: v for k,v in stats.items() if k in {
            "watchlist_hits","opportunities","risks","non_watchlist_consensus","etf_deltas"}}
    return replace(bundle, **groups, stats=stats, coverage_notes=notes, upcoming_events=upcoming,
                   spotlight_profiles=[p for p in bundle.spotlight_profiles if normalize(p.get("ticker","")) in default_profiles],
                   elite_13f_alerts=[s for s in bundle.elite_13f_alerts if allowed(s)])


def _format_profile(profile):
    symbol = profile["ticker"]
    lines = [f"### {symbol} · {profile.get('company') or symbol}"]
    for field, label in (("form4_latest","Form 4"),("form144_latest","Form 144"),
                         ("sc13_latest","13D/13G"),("f13_latest","13F")):
        lines.extend(f"- {label} · {entry}" for entry in profile.get(field, []) if entry)
    if profile.get("etf_summary"):
        lines.append("- 主动 ETF · " + str(profile["etf_summary"]))
    if len(lines) == 1:
        lines.append("本次画像未取得可展示的披露记录。")
    return "\n".join(lines)


@dataclass(frozen=True)
class SubscriberDigestNote:
    market: str
    symbols: frozenset
    analysis: str
    requires_ai: bool
    profiles: dict

    def current_for(self, user):
        watched = {normalize(w["symbol"]) for w in user.watchlists if w.get("market") == self.market}
        sections = []
        if self.symbols <= watched and (not self.requires_ai or user.ai_analysis_enabled) and self.analysis:
            sections.append(self.analysis)
        if self.market == "us" and user.plan == "pro_19_9":
            spot = {normalize(w["symbol"]) for w in user.watchlists if w.get("market") == "us" and w.get("spotlight")}
            blocks = [text for symbol, text in self.profiles.items() if symbol in spot]
            if blocks:
                sections.append("## 我的美股重点画像\n\n" + "\n\n".join(blocks))
        return "\n\n".join(sections)


def subscriber_notes(market, users, signals, analyses, spotlight_profiles, enable_llm):
    profiles = {normalize(p["ticker"]): _format_profile(p) for p in spotlight_profiles if p.get("ticker")}
    hit_symbols = {normalize(s.ticker) for s in signals}
    notes = {}
    for user in users:
        watched = {normalize(w["symbol"]) for w in user.watchlists if w.get("market") == market}
        spot = {normalize(w["symbol"]) for w in user.watchlists if w.get("market") == "us" and w.get("spotlight")}
        owned = {s: profiles[s] for s in sorted(spot.intersection(profiles))}
        text = analyses.get(user.id, "")
        if text or owned:
            notes[user.id] = SubscriberDigestNote(market, frozenset(watched & hit_symbols), text,
                                                  bool(enable_llm and user.ai_analysis_enabled), owned)
    return notes


def filings_complete(coverage_notes, efts_notes, eastern_day):
    """Require both broad filing searches and a current, untruncated Atom response."""
    def complete_efts(form):
        rows = [n for n in efts_notes if n.startswith("EFTS " + form + " ·")]
        return bool(rows) and all("已读完返回结果" in n for n in rows)
    atom = any(n.startswith("SEC 8-K Atom ·") and eastern_day in n and "本次返回记录已扫描" in n
               for n in coverage_notes)
    failures = ("覆盖不完整","未取到","缺发行人映射","请求或解析失败","下轮重试","来源已停用")
    return (complete_efts("SCHEDULE 13D") and complete_efts("4") and atom
            and not any(any(word in n for word in failures) for n in coverage_notes))
