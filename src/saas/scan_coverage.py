"""Store positive scan evidence by exchange session and scheduled checkpoint."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src.market_sessions import latest_close_day, is_trading_day, session_intervals
from src.saas.dispatch_journal import Journal

CST = ZoneInfo("Asia/Shanghai")
ET = ZoneInfo("America/New_York")


def windows(kind, now):
    policy = kind.startswith("policy")
    market = "us" if kind == "close_us" else "cn"
    local = now.astimezone(ET if market=="us" else CST)
    if policy:
        a,b = ((18,0),(21,30)) if kind=="policy_night" else ((9,30),(15,30))
        intervals = [(a,b)] if local.weekday()<5 else []
    else:
        day = latest_close_day(market.upper(), now)
        return session_intervals(market,date.fromisoformat(day)) if day else []
    return [(local.replace(hour=a[0],minute=a[1],second=0,microsecond=0),
             local.replace(hour=b[0],minute=b[1],second=0,microsecond=0)) for a,b in intervals]


def checkpoints(kind, spans):
    step = timedelta(minutes=30 if kind.startswith("policy") else 15)
    for start,end in spans:
        tick = start
        while tick < end:
            yield tick
            tick += step


def record_scan(store, market, now, sources, hits):
    """A successful source contributes only its own scope to this checkpoint."""
    local = now.astimezone(ET if market=="us" else CST)
    policy = market=="policy"
    if policy:
        if local.weekday()>=5:
            return
        kind="policy_night" if local.hour>=18 else "policy_day"
        spans=windows(kind,now)
    else:
        if not is_trading_day(market.upper(),now):
            return
        kind="close_"+market
        spans=windows(kind,local.replace(hour=23,minute=59))
    step=30 if policy else 15
    # Buckets represent time intervals. The closing sample belongs to the last
    # interval and must not create an extra required scan at the exact close.
    sample = next((end - timedelta(microseconds=1) for _, end in spans
                   if local.replace(second=0, microsecond=0) == end), local)
    eligible = [x for x in checkpoints(kind,spans) if x <= sample < x + timedelta(minutes=step)]
    if not eligible:
        return
    scope=f"coverage:{kind}:{local.date()}"
    slot=eligible[-1].isoformat()
    journal=Journal(store)
    for _ in range(100):
        version,previous=journal.previous(scope,slot)
        merged=dict(sources=set(previous.get("sources",[])) | set(sources), hits=set(previous.get("hits",[])) | set(hits))
        serial={key:sorted(values) for key,values in merged.items()}
        if serial==previous or journal.save_checkpoint(scope,slot,version,serial):
            return
    raise RuntimeError("scan checkpoint busy")


def read_evidence(store, kind, now):
    spans=windows(kind,now)
    if not spans:
        return [], []
    scope=f"coverage:{kind}:{spans[0][0].date()}"
    journal=Journal(store)
    import json
    records={r["slot"]:json.loads(r["document"]) for r in journal.rows("dispatch_checkpoints", {"scope":scope})}
    return spans, [records.get(t.isoformat(),{}) for t in checkpoints(kind,spans)]


def quality(kind,user,observations):
    if kind.startswith("policy"):
        needed={"eastmoney_724","sina_724"}
        watched={"policy"}
    else:
        market="us" if kind=="close_us" else "cn"
        entries=[w for w in user.watchlists if w.get("market")==market]
        watched={str(w["symbol"]).upper() for w in entries}
        if any(not w.get("verified") for w in entries):
            return "gap"
        needed={"filings"} | {"quote:"+s for s in watched}
    if any(watched.intersection(r.get("hits",[])) for r in observations):
        return "hit"
    if observations and all(needed.issubset(r.get("sources",[])) for r in observations):
        return "quiet"
    return "gap"
