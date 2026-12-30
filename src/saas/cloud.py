"""Run the work due *now* on a GitHub-hosted runner, including late wakeups."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import os

from src.saas import runner
from src.saas.cloud_schedule import Task, due_tasks
from src.saas.dispatch_journal import Journal
from src.saas.release import require_cloud_job
from src.saas.store import SupabaseSaasStore, _iso, _parse_iso, load_local_env, open_saas_store

SCOPE = "cloud-schedule"
LEASE = timedelta(minutes=12)


def identity(task: Task, now: datetime) -> tuple[str, str]:
    flags = dict(zip(task[::2], task[1::2]))
    # The day for each fixed slot is unambiguous throughout its Shanghai catch-up
    # window. The actual delivery batch ID inside the runner uses the exchange date.
    period = now.astimezone(runner.CST).date().isoformat()
    if flags["--mode"] in ("intraday", "policy"):
        period = str(int(now.timestamp()) // 300)
    return ":".join(flags[k] for k in ("--market", "--mode", "--session", "--slot", "--kind")
                    if k in flags), period


def run_task(store, task: Task, now: datetime) -> int:
    """One winner per time slot. Do not use an old machine's 'ok' as a receipt."""
    key, period = identity(task, now)
    journal = Journal(store)
    version, last = journal.previous(SCOPE, key)
    if last.get("period") == period and last.get("state") == "ok":
        print(f"[cloud] {key} already completed")
        return 0
    if last.get("state") == "running" and _parse_iso(last["until"]) > now:
        print(f"[cloud] {key} in progress")
        return 0
    ticket = dict(period=period, started=_iso(now), run=os.environ.get("GITHUB_RUN_ID", ""))
    if not journal.save_checkpoint(SCOPE, key, version, dict(ticket, state="running", until=_iso(now + LEASE))):
        print(f"[cloud] {key} claimed by another job")
        return 0
    status = "failed"
    try:
        result = runner.main([*task, "--role", "cloud"])
        status = "ok" if result == 0 else "failed"
        return result
    finally:
        if not journal.save_checkpoint(SCOPE, key, version + 1, dict(ticket, state=status)):
            raise RuntimeError("任务租期已变更，请核对本轮清单")


def tick(store, *, preview=False, clock=lambda: datetime.now(timezone.utc)) -> int:
    now = clock()
    tasks = due_tasks(now)
    print("[cloud] UTC", _iso(now), "due", [identity(t, now)[0] for t in tasks])
    if not preview:
        require_cloud_job(store)
    summary = store.stats_summary(now)
    active = int(summary["active_basic_9_9"]) + int(summary["active_pro_19_9"])
    # No addresses, subscriber codes or symbols go into the public job log.
    pending = bool(store._request("GET", "dispatch_manifests",
                                  query={"unfinished":"eq.1", "select":"unfinished", "limit":"1"}))
    print(f"[cloud] active={active} unfinished={pending} preview={preview}")
    if preview:
        return 0
    status = "idle"
    failed = False
    if active or pending:
        for task in tasks:
            start = clock()
            if task not in due_tasks(start):
                print(f"::warning::{identity(task, start)[0]} window elapsed before start")
                failed = True
                continue
            status = "ok"
            try:
                code = run_task(store, task, start)
            except Exception as exc:
                # Keep the remaining markets running even if a provider is down.
                print(f"::error::{identity(task, start)[0]} failed ({type(exc).__name__})")
                code = 1
            failed |= code != 0
    store.record_heartbeat("cloud", "scheduler", "actions:" + os.environ.get("GITHUB_RUN_ID", "manual"),
                           status="error" if failed else status)
    print(f"[cloud] scheduler={'error' if failed else status}")
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="仅检查计划与云库连接，不采集、不投递、不写入")
    args = parser.parse_args()
    load_local_env()
    if not all(os.getenv(k, "").strip() for k in ("SAAS_SECRET_KEY","SUPABASE_URL","SUPABASE_SERVICE_KEY")):
        parser.error("未配置完整的云端运行环境")
    store = open_saas_store()
    if not isinstance(store, SupabaseSaasStore):
        parser.error("云端调度不能使用本机数据库")
    return tick(store, preview=args.preview)


if __name__ == "__main__":
    raise SystemExit(main())
