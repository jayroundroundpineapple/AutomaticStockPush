"""Run both scheduled entry points with isolated state and fixture upstreams."""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src import cn_main, main as us
from src.analyzer import AnalysisBundle
from src.cn_analyzer import CnAnalysisBundle
from src.delivery import read_json, save_json


class CliTests(unittest.TestCase):
    def test_daily_prepare_and_manual_preview(self):
        for module, market in [(cn_main, "cn"), (us, "us")]:
            with self.subTest(market=market), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                state, reports = root / "state", root / "reports"
                cfg = {"watchlist": {"core_stocks": []} if market == "cn" else {"core_tickers": []}}
                cfg["sec_user_agent"] = "Offline fixture test@example.org"
                config = root / "cfg.json"
                save_json(config, cfg)
                replace = lambda name, value: stack.enter_context(patch.object(module, name, value))
                for name, value in {"ROOT_DIR": tmp, "STATE_DIR": str(state), "REPORTS_DIR": str(reports),
                                    "LOCAL_CONFIG_PATH": str(root / "local.json")}.items():
                    replace(name, value)
                replace("CN_CONFIG_PATH" if market == "cn" else "CONFIG_PATH", str(config))
                names = (["CN_SEEN_PATH", "CN_ETF_PREV_PATH"] if market == "cn" else
                         ["SEEN_PATH", "HIST_13DG_PATH", "CACHE_13F_PATH", "VIX_STATE_PATH", "ETF_PREV_PATH"])
                for name in names:
                    replace(name, str(state / f"{name}.json"))
                if market == "cn":
                    stack.enter_context(patch.object(module, "run_cn_analysis",
                                                     return_value=(CnAnalysisBundle("sample"), {"notice:e"}, {})))
                else:
                    returns = {
                        "run_sec_analysis": (AnalysisBundle("sample"), {"new-accession"}, {}),
                        "collect_8k_signals": ([], set()), "collect_vix_signals": ([], {}, {}),
                        "collect_calendar_signals": ([], []), "collect_options_sentiment": ([], {}),
                        "collect_spotlight_profiles": [],
                    }
                    for fn, value in returns.items():
                        stack.enter_context(patch.object(module, fn, return_value=value))
                send = stack.enter_context(patch("src.delivery.send_fragment"))
                stack.enter_context(redirect_stdout(StringIO()))
                self.assertEqual(module.main(["--mode", "daily", "--ignore-seen", "--no-llm"]), 0)
                self.assertFalse(state.exists())
                self.assertFalse(reports.exists())
                self.assertEqual(module.main(["--mode", "daily", "--prepare-only", "--no-llm"]), 0)
                self.assertTrue(read_json(state / f"watchlist-scan-{market}.json", {})["version"])
                self.assertEqual(len(list((state / "outbox" / market).glob("*.json"))), 1)
                self.assertEqual(len(list((reports / market).rglob("*.md"))), 1)
                send.assert_not_called()
