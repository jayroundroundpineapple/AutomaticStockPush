"""Exercise scheduled writers against an isolated, local bare Git remote."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

CHECKPOINT = Path(__file__).resolve().parents[1] / "scripts" / "checkpoint.sh"


class CheckpointRaceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin = self.root / "remote.git"
        # No user identity installed, no credentials, file transport only.
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file", "GITHUB_REF_NAME": "main"}
        self.run_cmd(self.root, "git", "init", "--bare", "--initial-branch=main", str(self.origin))
        seed = self.clone("seed")
        self.run_cmd(seed, "git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.test",
                     "commit", "--allow-empty", "-m", "seed")
        self.run_cmd(seed, "git", "push", "origin", "main")

    def run_cmd(self, cwd, *args, check=True):
        result = subprocess.run(args, cwd=cwd, env=self.env, text=True, capture_output=True, timeout=25)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def clone(self, name):
        self.run_cmd(self.root, "git", "clone", "--quiet", str(self.origin), name)
        return self.root / name

    @staticmethod
    def write(repo, name, contents):
        path = repo / "state" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(contents, encoding="utf-8")

    def checkpoint(self, repo, market, check=True):
        return self.run_cmd(repo, "bash", str(CHECKPOINT), market, check=check)

    def test_stale_checkout_merges_other_market(self):
        us, cn = self.clone("us"), self.clone("cn")
        self.write(us, "us_events.json", '["US"]')
        self.write(cn, "cn_events.json", '["CN"]')
        self.checkpoint(us, "us")
        self.checkpoint(cn, "cn")
        landed = self.clone("both")
        self.assertEqual((landed / "state/us_events.json").read_text(), '["US"]')
        self.assertEqual((landed / "state/cn_events.json").read_text(), '["CN"]')

    def test_same_market_concurrent_distinct_files_stops_before_side_effect(self):
        first, stale = self.clone("first"), self.clone("stale")
        self.write(first, "us_events.json", '["accepted"]')
        self.write(stale, "us_cluster.json", '["derived-from-stale-snapshot"]')
        self.checkpoint(first, "us")
        outcome = self.checkpoint(stale, "us", check=False)
        self.assertNotEqual(outcome.returncode, 0)
        landed = self.clone("unchanged")
        self.assertEqual((landed / "state/us_events.json").read_text(), '["accepted"]')
        self.assertFalse((landed / "state/us_cluster.json").exists())
