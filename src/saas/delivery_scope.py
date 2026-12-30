"""Authorization and freshness of a previously rendered, subscriber-specific fragment."""
from datetime import datetime, timedelta

LIFETIME = {
    "intraday": timedelta(minutes=15),
    "brief": timedelta(minutes=60),
    "policy": timedelta(hours=6),
    "receipt": timedelta(hours=2),
    "trigger": timedelta(days=1),
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
    "13f": timedelta(days=30),
}


def symbol_set(user, market, urgent=False):
    return {str(w["symbol"]).strip().upper() for w in user.watchlists
            if w.get("market") == market and (not urgent or w.get("urgent"))}


def captured_scope(user, market, mode, target_id, now, *, symbols=(), urgent=False,
                   policy=False, ai=False, volatility=False, dca=False, spotlight=False):
    return {
        "v": 1,
        "user_id": user.id,
        "target": target_id,
        "market": market,
        "plan": user.plan,
        "expires": user.expires_at,
        "deadline": (now + LIFETIME[mode]).isoformat(),
        "symbols": sorted(set(symbols)),
        "urgent": bool(urgent),
        "policy": bool(policy),
        "ai": bool(ai),
        "volatility": bool(volatility),
        "indices": sorted(user.dca_selected()) if dca else [],
        "spotlight": sorted(str(w["symbol"]).strip().upper() for w in user.watchlists
                            if spotlight and w.get("market") == market and w.get("spotlight")),
    }


def cancellation_reason(scope, user, current_target_id, now):
    if not scope or scope.get("v") != 1:
        return "legacy-scope-unverified"
    if not user or scope["user_id"] != user.id or not user.is_active(now=now):
        return "subscriber-inactive"
    if not current_target_id or scope["target"] != current_target_id:
        return "destination-changed"
    if scope["plan"] == "pro_19_9" and user.plan != scope["plan"]:
        return "plan-downgraded"
    if scope["policy"] and not user.policy_alert_enabled:
        return "policy-disabled"
    if scope["ai"] and not user.ai_analysis_enabled:
        return "ai-disabled"
    if scope["volatility"] and not user.vol_monitor_enabled:
        return "volatility-disabled"
    if not set(scope["indices"]).issubset(user.dca_selected()):
        return "index-removed"
    if not set(scope["symbols"]).issubset(symbol_set(user, scope["market"], scope["urgent"])):
        return "watch-removed"
    spotlight = {str(w["symbol"]).strip().upper() for w in user.watchlists
                 if w.get("market") == scope["market"] and w.get("spotlight")}
    if not set(scope.get("spotlight", ())).issubset(spotlight):
        return "spotlight-disabled"
    if now >= datetime.fromisoformat(scope["expires"]):
        return "original-entitlement-expired"
    if now >= datetime.fromisoformat(scope["deadline"]):
        return "message-expired"
    return ""
