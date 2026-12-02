"""Operator CLI for generating redeem codes and inspecting SaaS subscription stats."""

from __future__ import annotations

import argparse
import json
import sys

from src.saas.store import PLAN_LIMITS, load_local_env, open_saas_store


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    parser = argparse.ArgumentParser(description="AutoPush SaaS 运营管理工具（发卡 / 统计）")
    parser.add_argument("--db", default=None, help="本地 SQLite 路径（未配置 Supabase 时生效）")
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

    args = parser.parse_args(argv)
    store = open_saas_store(db_path=args.db)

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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
