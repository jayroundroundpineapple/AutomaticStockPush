"""Operator CLI for generating redeem codes and inspecting SaaS subscription stats."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from src.analyzer import SmartSignal
from src.notifier import send_fragment
from src.saas.dispatcher import build_target_for_user, build_user_message
from src.saas.store import PLAN_LIMITS, SqliteSaasStore, SupabaseSaasStore, load_local_env, open_saas_store


def sample_intraday_signal(mkt: str, sym: str, change_pct: float = 5.6) -> SmartSignal:
    import math
    if not math.isfinite(change_pct) or change_pct <= -100:
        raise ValueError("模拟涨跌幅应大于 -100 且为有限数值")
    direction = "盘中急涨" if change_pct >= 0 else "盘中急跌"
    ccy = "$" if mkt == "us" else "¥"
    ref_price = 142.50 if mkt == "us" else 1520.00
    prev_price = round(ref_price / (1.0 + change_pct / 100.0), 2)
    url = (
        f"https://finance.yahoo.com/quote/{sym}"
        if mkt == "us"
        else f"https://quote.eastmoney.com/{'sh' if sym.startswith(('5', '6', '9')) else 'sz'}{sym}.html"
    )
    return SmartSignal(
        signal_type="OPPORTUNITY" if change_pct >= 0 else "RISK",
        source="PRICE_ANOMALY" if mkt == "us" else "CN_PRICE_ANOMALY",
        ticker=sym,
        company=f"{sym}（模拟测试标的）",
        actor="盘中行情雷达（模拟测试）",
        actor_tier="price_anomaly",
        summary=(
            f"[模拟测试] 最新价 **{ccy}{ref_price:.2f}**（模拟昨收 {ccy}{prev_price:.2f}，"
            f"涨跌幅 **`{change_pct:+.2f}%`**；用于验证盘中快讯排版与通道触达）"
        ),
        event_date="模拟测试",
        filing_date="模拟测试",
        action_label=f"[模拟]{direction} {change_pct:+.2f}%",
        source_label="盘中价格异动",
        delta_pct=change_pct,
        is_watchlist=True,
        sec_url=url,
        source_id=f"sim:{mkt}:{sym}:{change_pct:+.2f}",
        score=90,
    )


def _run_test_intraday(
    store,
    sub_code: str,
    market: str,
    ticker: str | None,
    change_pct: float,
    dry_run: bool,
) -> int:
    user = store.get_user_by_sub_code(sub_code.strip().upper())
    if not user:
        print("错误：未找到该订阅", file=sys.stderr)
        return 1
    target = build_target_for_user(user)
    if target is None:
        print("错误：该订阅尚未绑定接收通道，请先在控制台绑定。", file=sys.stderr)
        return 1

    mkt = market.strip().lower()
    urgent_syms = [
        str(w["symbol"]).strip().upper()
        for w in user.watchlists
        if w.get("market") == mkt and int(w.get("urgent") or 0) == 1
    ]
    sym = (ticker or (urgent_syms[0] if urgent_syms else ("NVDA" if mkt == "us" else "600519"))).strip().upper()
    if mkt == "us":
        sym = sym.replace(".", "-")
    sig = sample_intraday_signal(mkt, sym, change_pct)
    # Construct a temporary user copy with sym marked urgent=1 so test works even before user adds watchlists
    from dataclasses import replace

    test_watchlists = list(user.watchlists)
    if not any(w.get("market") == mkt and str(w.get("symbol") or "").strip().upper() == sym and int(w.get("urgent") or 0) == 1 for w in test_watchlists):
        test_watchlists.append({"market": mkt, "symbol": sym, "urgent": 1})
    sim_user = replace(user, plan="pro_19_9", watchlists=test_watchlists)
    built = build_user_message(
        user=sim_user,
        market=mkt,
        mode="intraday",
        base_title=f"⚡ [模拟测试] {sym} 盘中异动快讯",
        signals=[sig],
        public_body="",
    )
    assert built is not None
    title, body = built
    title = "[模拟测试] " + title
    if dry_run:
        print(f"=== DRY-RUN ({target.channel}) ===\n{title}\n\n{body}")
        return 0
    receipt = send_fragment(target, title, body, f"saas-sim-{mkt}")
    print(
        json.dumps(
            {
                "channel": target.channel,
                "market": mkt,
                "ticker": sym,
                "status": receipt.status,
                "code": receipt.code,
            },
            ensure_ascii=False,
        )
    )
    return 0 if receipt.status == "accepted" else 1


def _fallback_entries(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("兜底文件应为 JSON 对象")
    entries = []
    for group in ("users", "codes", "dca_targets", "us_dca", "vol_monitor", "policy_alert", "ai_analysis"):
        rows = data.get(group, {})
        if not isinstance(rows, dict):
            raise ValueError("兜底文件字段格式不正确")
        for key, value in rows.items():
            if group in {"users", "codes", "dca_targets"}:
                if not isinstance(value, str):
                    raise ValueError("兜底备注或标的格式不正确")
                value = value.strip()
            else:
                if str(value).lower() not in {"0", "1", "false", "true", ""}:
                    raise ValueError("兜底权益开关格式不正确")
                value = "1" if str(value).lower() in {"1", "true"} else ""
            if key and value:
                entries.append({"bucket": group, "key": key, "value": value})
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoPush SaaS 运营管理工具（发卡 / 统计 / 模拟盘中测试）")
    parser.add_argument("--db", default=None, help="显式指定本地 SQLite 路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("gen-codes", help="批量生成订阅卡密")
    p_gen.add_argument("--plan", choices=sorted(PLAN_LIMITS.keys()), required=True)
    p_gen.add_argument("--days", type=int, default=30)
    p_gen.add_argument("--count", type=int, default=10)

    p_redeem = sub.add_parser("redeem", help="使用卡密激活新用户或给已有订阅码续期")
    p_redeem.add_argument("--code", required=True)
    p_redeem.add_argument("--sub-code", default=None)

    p_codes = sub.add_parser("list-codes", help="查看卡密列表")
    p_codes.add_argument("--unused", action="store_true", help="仅显示未兑换卡密")
    p_codes.add_argument("--limit", type=int, default=50)

    p_users = sub.add_parser("list-users", help="查看订阅用户列表（凭证脱敏）")
    p_users.add_argument("--limit", type=int, default=50)

    sub.add_parser("stats", help="查看当前有效订阅与热门自选统计（支持 SQLite / Supabase）")

    p_sim = sub.add_parser("test-intraday", help="向指定订阅码发送一条模拟盘中异动快讯，验证卡片与通道")
    p_sim.add_argument("--sub-code", required=True, help="目标订阅码（如 AP-XXXX-XXXX）")
    p_sim.add_argument("--market", choices=["us", "cn"], default="us")
    p_sim.add_argument("--ticker", default=None, help="模拟标的（默认取该用户第一只实时自选）")
    p_sim.add_argument("--change-pct", type=float, default=5.6, help="模拟涨跌幅百分比（正涨负跌，默认 +5.6）")
    p_sim.add_argument("--dry-run", action="store_true", help="仅打印模拟卡片，不实际发网络请求")

    fallback = sub.add_parser("migrate-fallback", help="核对旧版 Supabase 本机兜底备注及权益")
    fallback.add_argument("--file", type=Path, required=True, help="原站长设备上的 saas_notes_fallback.json")
    choice = fallback.add_mutually_exclusive_group()
    choice.add_argument("--dry-run", action="store_true", help="离线汇总待核对字段（默认）")
    choice.add_argument("--apply", action="store_true", help="显式将兜底值合并到已迁移的云库")
    args = parser.parse_args(argv)
    if args.cmd == "migrate-fallback":
        if args.db:
            parser.error("本机兜底迁移仅用于 Supabase")
        try:
            entries = _fallback_entries(args.file)
        except (OSError, ValueError) as exc:
            parser.error(f"无法读取有效的兜底 JSON ({type(exc).__name__})")
        summary = {"fields": len(entries), "applied": 0, "preserved": 0, "missing": 0, "already_checked": 0}
        if args.apply and entries:
            load_local_env()
            if not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_SERVICE_KEY"):
                parser.error("需要配置目标 Supabase 服务并先执行 src/saas/schema.sql")
            cloud = open_saas_store()
            if not isinstance(cloud, SupabaseSaasStore):
                parser.error("未配置目标 Supabase 服务")
            for offset in range(0, len(entries), 100):
                outcome = cloud.import_fallback(entries[offset:offset+100])
                for count in ("applied", "preserved", "missing", "already_checked"):
                    summary[count] += int(outcome[count])
        print(json.dumps({"mode": "apply" if args.apply else "offline-dry-run", **summary}))
        return 0

    load_local_env()
    from src.saas.release import run_cloud, use_pinned_cloud
    if use_pinned_cloud(args, argv):
        return run_cloud("cli", args)

    store = SqliteSaasStore(args.db) if args.db else open_saas_store()

    if args.cmd == "gen-codes":
        codes = store.generate_codes(plan=args.plan, days=args.days, count=args.count)
        print("\n".join(codes))
        return 0
    if args.cmd == "redeem":
        user = store.redeem_code(args.code, sub_code=args.sub_code)
        print(json.dumps({"sub_code": user.sub_code, "plan": user.plan, "expires_at": user.expires_at}, ensure_ascii=False))
        return 0
    if args.cmd == "list-codes":
        rows = store.list_redeem_codes(limit=args.limit, unused_only=args.unused)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list-users":
        rows = store.list_users(limit=args.limit)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "stats":
        print(json.dumps(store.stats_summary(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "test-intraday":
        return _run_test_intraday(
            store=store,
            sub_code=args.sub_code,
            market=args.market,
            ticker=args.ticker,
            change_pct=args.change_pct,
            dry_run=args.dry_run,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
