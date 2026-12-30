"""Cloud delivery is enabled by the same transaction that fences legacy claims."""
from __future__ import annotations

import os
from src.saas.dispatch_journal import Journal


def cloud_enabled(store) -> bool:
    version, switch = Journal(store).previous("deployment", "cloud-v1")
    return version > 0 and switch.get("enabled") is True


def require_cloud_job(store) -> None:
    if (os.environ.get("GITHUB_ACTIONS") != "true" or
            os.environ.get("GITHUB_REF") != "refs/heads/main"):
        raise RuntimeError("云端实发仅允许在主分支 Actions 作业中运行")
    if not cloud_enabled(store):
        raise RuntimeError("数据库尚未切换到云端，已停止实发")


def authorize_runner(store, args) -> None:
    from src.saas.store import SupabaseSaasStore

    if args.dry_run:
        return
    if args.role == "cloud":
        if args.daemon or not isinstance(store, SupabaseSaasStore):
            raise RuntimeError("云端投递需要 Supabase 和单次任务")
        require_cloud_job(store)
    elif isinstance(store, SupabaseSaasStore) and cloud_enabled(store):
        raise RuntimeError("此库已由 GitHub Actions 接管，旧主备任务禁止实发")
