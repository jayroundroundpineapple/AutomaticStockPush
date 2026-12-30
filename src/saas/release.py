"""Temporary cloud pin during the schema rollout. Remove as one commit after cutover.

Only top-level cloud commands use this path. Tests, personal scanners and explicit
SQLite commands use the new code. No automatic failover between delivery ledgers.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import io
import os
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CLOUD_REVISION = "cd253cca781fddc6459864cfc975fca9bb744e9c"


def use_pinned_cloud(args, argv):
    return (argv is None and args.db is None
            and bool(os.getenv("SUPABASE_URL", "").strip())
            and bool(os.getenv("SUPABASE_SERVICE_KEY", "").strip()))


def run_cloud(module, args):
    if module == "runner" and args.mode == "trigger" and args.session:
        current = datetime.now(timezone(timedelta(hours=8)))
        # The pre-migration dispatcher infers its session from the Beijing clock.
        if args.session != ("us" if current.hour < 12 else "cn"):
            print("旧库兼容期任务已跨过市场时段，停止本轮定投分发。", file=sys.stderr)
            return 1

    print(f"AutoPush 云库兼容模式 · {CLOUD_REVISION[:7]}", file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(prefix="autopush-cloud-") as work:
        try:
            source = subprocess.check_output(["git", "archive", CLOUD_REVISION, "src"], cwd=ROOT)
        except (OSError, subprocess.CalledProcessError):
            print("缺少兼容版本，请确认本地 Git 历史包含上述提交。已停止云端操作。", file=sys.stderr)
            return 1
        with tarfile.open(fileobj=io.BytesIO(source)) as files:
            files.extractall(work, filter="data")
        for name in ("config", "state", "reports"):
            (Path(work)/name).symlink_to(ROOT/name, target_is_directory=True)
        # The caller already loaded .env. Do not copy it to the temporary directory.
        return subprocess.call([sys.executable, "-B", "-m", "src.saas."+module, *sys.argv[1:]],
                               cwd=work, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
