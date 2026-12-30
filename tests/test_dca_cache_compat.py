"""Incremental price refreshes must preserve legacy history and source isolation."""
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from src import dca_monitor as dca

META = {"source": "腾讯", "adjustment": "原始日线", "close_type": "完成日线"}
CFG = {"ticker": "CN1", "market": "CN", "name": "fixture", "role": "fixture", "source": "tencent",
       "trigger_anchor": "3m", "levels": [{"level": 1, "drawdown_pct": 3, "multiplier": "1.5x", "label": "L1"}]}
NOW = datetime.fromisoformat("2026-12-24T16:10:00+08:00")


class CacheCompatibility(unittest.TestCase):
    @contextmanager
    def fixture(self, prices, responses):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = root / "cfg.json"
            raw = root / "dca_prices.json"
            cfg.write_text(json.dumps({"etfs": [CFG]}))
            raw.write_text(json.dumps(prices))
            with patch.dict(os.environ, {}, clear=True), patch.multiple(
                dca, DCA_CONFIG_PATH=str(cfg), PRICES_CACHE_PATH=str(raw), DCA_STATE_PATH=str(root / "state.json"),
                LOCAL_CONFIG_PATH=str(root / "absent")), patch.object(dca, "fetch_tencent_kline", side_effect=responses):
                yield raw, root / "dca_price_sources.json"

    def test_partial_refresh_preserves_legacy_history_and_survives_downgrade(self):
        days = [(NOW.date() - timedelta(days=i)).isoformat() for i in range(199, -1, -1)]
        old = [[d, 190 if i < 170 else 99] for i, d in enumerate(days)]
        short = [[d, 100, META] for d in days[-30:]]
        with self.fixture({"CN1": old, "untouched": old[:2]}, [short]) as (raw, proven):
            result = dca.evaluate_dca_report("trigger", now=NOW, market="cn")
            self.assertEqual(len(result["updated_cache"]["CN1"]), 200)
            self.assertEqual(result["updated_cache"]["CN1"][:170], old[:170])
            self.assertEqual(result["updated_cache"]["untouched"], old[:2])
            self.assertEqual(result["metrics_list"][0].sample_count, 30)
            self.assertFalse(result["should_push"])
            dca._save_price_caches(result)
            written = json.loads(raw.read_text())["CN1"]
            # The old reader unpacks exactly two values for every peak bar.
            day, peak = max(written, key=lambda row: row[1])
            self.assertEqual((day, peak), (days[0], 190))
            proof = json.loads(proven.read_text())["CN1"]
            self.assertEqual(len(dca.verified_price_series(written, proof)), 30)
            # Old-version writers may correct a price without updating source evidence.
            written[-1][1] += 2
            self.assertFalse(dca.verified_price_series(written, proof))
            self.assertEqual(dca.verified_price_series(old, []), [])

    def test_single_bar_accumulates_and_migrates_unselected_inline_history(self):
        other = [["2026-12-22", 80, META]]
        first = [["2026-12-23", 95, META]]
        second = [["2026-12-24", 90, META]]
        with self.fixture({"untouched": other}, [first, second]) as (raw, proven):
            partial = dca.evaluate_dca_report("weekly", force=True, now=NOW, market="cn")
            self.assertFalse(partial["should_push"])
            self.assertEqual(partial["missing_tickers"], ["CN1"])
            dca._save_price_caches(partial)
            written = json.loads(raw.read_text())["untouched"]
            self.assertEqual(written, [other[0][:2]])
            self.assertEqual(dca.verified_price_series(written, json.loads(proven.read_text())["untouched"]), other)
            complete = dca.evaluate_dca_report("trigger", now=NOW, market="cn")
            self.assertEqual(complete["metrics_list"][0].sample_count, 2)
            self.assertTrue(complete["metrics_list"][0].freshness)

    def test_unknown_or_changed_basis_breaks_indicator_window(self):
        tiingo = {"source": "Tiingo", "adjustment": "复权", "close_type": "完成日线"}
        unknown = dict(META, source="历史缓存（来源未记录）")
        good = [["2026-12-23", 90, META], ["2026-12-24", 92, META]]
        for boundary in (["2026-12-22", 600], ["2026-12-22", 600, unknown], ["2026-12-22", 600, tiingo]):
            rows = [["2026-12-21", 900, META], boundary, *good]
            self.assertEqual(dca.verified_price_series(rows, []), good)
        self.assertEqual(dca.verified_price_series([*good, ["2026-12-25", 80, unknown]], []), [])

    def test_legacy_only_cache_returns_missing_coverage_without_using_prices(self):
        old = {"CN1": [["2026-12-22", 100], ["2026-12-23", 40]]}
        state = {"CN1": {"alerted_level": 1}}
        with self.fixture(old, [[]]), patch.object(dca, "evaluate_etf_dca") as calculate:
            result = dca.evaluate_dca_report("weekly", force=True, now=NOW, market="cn", prior_state=state)
        calculate.assert_not_called()
        self.assertEqual(result["metrics_list"], [])
        self.assertEqual(result["missing_tickers"], ["CN1"])
        self.assertEqual(result["updated_cache"], old)
        self.assertEqual(result["updated_state"], state)
        self.assertFalse(result["should_push"])
        self.assertIn("暂停触发", result["markdown"])
        with self.fixture({"unselected": old["CN1"]}, [[]]):
            self.assertIsNone(dca.evaluate_dca_report("trigger", now=NOW, market="cn"))

    def test_unverified_live_or_future_row_never_marks_cached_close_fresh(self):
        bars = [[(NOW.date() - timedelta(days=i)).isoformat(), 100, META] for i in range(70, -1, -1)]
        bad = [bars[-1][0], 12, dict(META, source="unknown")]
        future = [(NOW.date() + timedelta(days=1)).isoformat(), 1, META]
        with self.fixture({"CN1": bars}, [[bad, future]]):
            result = dca.evaluate_dca_report("trigger", now=NOW, market="cn")
            self.assertFalse(result["should_push"])
            self.assertEqual(result["metrics_list"][0].latest_price, 100)
            self.assertIn("暂停触发", result["metrics_list"][0].freshness)
            self.assertEqual(result["updated_cache"]["CN1"], [r[:2] for r in bars])
