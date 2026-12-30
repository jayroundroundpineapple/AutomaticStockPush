"""Run the production wrapper with fake Python and a local file-only Git remote."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


class SafePreview(unittest.TestCase):
    def test_dirty_checkout_is_preserved_when_upstream_advances(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "local"
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "GIT_ALLOW_PROTOCOL": "file",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GITHUB_ACTIONS": "true"}
            script = Path(__file__).resolve().parents[1] / "scripts/run-monitor.sh"
            fake = root / "python"
            fake.write_text('#!/bin/sh\necho "$@"\n')
            fake.chmod(0o700)

            def git(*args, cwd=work):
                return subprocess.check_output(["git", "-c", "user.name=fixture", "-c",
                                                "user.email=a@example.invalid", *args],
                                               env=env, cwd=cwd, text=True)

            git("init", "-qb", "main", "origin", cwd=root)
            origin = root / "origin"
            (origin / "tracked").write_text("baseline")
            git("add", ".", cwd=origin)
            git("commit", "-qm", "baseline", cwd=origin)
            git("clone", "-q", str(origin), "local", cwd=root)
            (origin / "new").write_text("remote")
            git("add", ".", cwd=origin)
            git("commit", "-qm", "new", cwd=origin)
            (work / "tracked").write_text("staged")
            git("add", "tracked")
            (work / "tracked").write_text("unstaged")

            def state():
                return (git("rev-parse", "HEAD"), git("write-tree"), (work / "tracked").read_bytes(),
                        (work / ".git/FETCH_HEAD").exists())

            before = state()
            for flag in ("", "--dry-run", "--no-save-state", "live"):
                proc = subprocess.run(["bash", str(script), "cn", "daily",
                                       *([flag] if flag.startswith("--") else [])],
                                      env={**env, "PREVIEW": "false" if flag else "true"},
                                      cwd=work, capture_output=True, text=True, timeout=10)
                self.assertEqual(before, state())
                if flag == "live":
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertNotIn("src.cn_main", proc.stdout)
                else:
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("--dry-run", proc.stdout)
                    self.assertNotIn("--send", proc.stdout)
