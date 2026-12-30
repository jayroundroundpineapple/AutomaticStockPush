"""Unit tests for QQQ & VOO drawdown DCA monitor."""

from __future__ import annotations

import os
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.dca_monitor import (  # noqa: E402
    compute_rsi,
    evaluate_etf_dca,
    merge_price_series,
    render_dca_markdown,
)


QQQ_CFG = {
    "ticker": "QQQ",
    "display_ticker": "QQQ",
    "name": "纳指100 ETF",
    "market": "US",
    "unit": "$",
    "role": "美股高波科技矛",
    "levels": [
        {"level": 1, "drawdown_pct": 3.0, "multiplier": "1.2x", "label": "轻度观察"},
        {"level": 2, "drawdown_pct": 5.0, "multiplier": "1.5x", "label": "常规回调"},
        {"level": 3, "drawdown_pct": 8.0, "multiplier": "2.0x", "label": "黄金加仓区"},
        {"level": 4, "drawdown_pct": 12.0, "multiplier": "3.0x", "label": "深幅回撤"},
        {"level": 5, "drawdown_pct": 15.0, "multiplier": "4.0x", "label": "极值黄金坑"},
    ],
}

VOO_CFG = {
    "ticker": "VOO",
    "display_ticker": "VOO",
    "name": "标普500 ETF",
    "market": "US",
    "unit": "$",
    "role": "美股稳健压舱石",
    "levels": [
        {"level": 1, "drawdown_pct": 3.0, "multiplier": "1.5x", "label": "小幅回调"},
        {"level": 2, "drawdown_pct": 5.0, "multiplier": "2.0x", "label": "中级调整"},
        {"level": 3, "drawdown_pct": 8.0, "multiplier": "3.0x", "label": "深幅回撤"},
        {"level": 4, "drawdown_pct": 12.0, "multiplier": "4.0x", "label": "极端黄金坑"},
    ],
}

STAR50_CFG = {
    "ticker": "sh000688",
    "display_ticker": "科创50",
    "name": "科创50指数",
    "market": "CN",
    "unit": "点",
    "role": "A股硬科技超高弹性",
    "levels": [
        {"level": 1, "drawdown_pct": 6.0, "multiplier": "1.2x", "label": "轻度回调"},
        {"level": 2, "drawdown_pct": 10.0, "multiplier": "1.5x", "label": "中级调整"},
    ],
}


def _make_series(prices: list[float]) -> list[list]:
    # Generate synthetic YYYY-MM-DD dates sequentially
    from datetime import date, timedelta

    base = date(2025, 1, 1)
    return [[(base + timedelta(days=i)).isoformat(), p] for i, p in enumerate(prices)]


class DcaMonitorTests(unittest.TestCase):
    def test_merge_price_series_dedup(self):
        a = [["2026-11-20", 500.0], ["2026-11-21", 505.0]]
        b = [["2026-11-21", 506.0], ["2026-11-24", 510.0]]
        merged = merge_price_series(a, b)
        self.assertEqual(merged, [["2026-11-20", 500.0], ["2026-11-21", 506.0], ["2026-11-24", 510.0]])

    def test_rsi_bounds(self):
        up = [100.0 + i for i in range(30)]
        down = [100.0 - i for i in range(30)]
        self.assertGreater(compute_rsi(up), 95.0)
        self.assertLess(compute_rsi(down), 5.0)

    def test_hysteresis_cooldown_and_multi_horizon_drawdown(self):
        # 250 bars: 200 bars at 80.0, then 50 bars at 100.0 -> MA200 stays around ~85.0
        base = [80.0] * 200 + [100.0] * 50
        # Drop -3.5% -> 96.5 (should trigger L1)
        s1 = _make_series(base + [96.5])
        m1, st1 = evaluate_etf_dca(QQQ_CFG, s1, {}, reset_drawdown_pct=2.0)
        self.assertEqual(m1.current_level, 1)
        self.assertEqual(m1.multiplier, "1.2x")
        self.assertTrue(m1.triggered_new_level)
        self.assertAlmostEqual(m1.windows["ath"].drawdown_pct, -3.5, places=2)
        self.assertAlmostEqual(m1.windows["1m"].drawdown_pct, -3.5, places=2)

        # Drift to -4.2% -> 95.8 (still L1, should NOT re-trigger!)
        s2 = _make_series(base + [96.5, 95.8])
        m2, st2 = evaluate_etf_dca(QQQ_CFG, s2, st1, reset_drawdown_pct=2.0)
        self.assertEqual(m2.current_level, 1)
        self.assertFalse(m2.triggered_new_level)

        # Deeper drop to -8.5% -> 91.5 (breaches L3, MUST trigger!)
        s3 = _make_series(base + [96.5, 95.8, 91.5])
        m3, st3 = evaluate_etf_dca(QQQ_CFG, s3, st2, reset_drawdown_pct=2.0)
        self.assertEqual(m3.current_level, 3)
        self.assertEqual(m3.multiplier, "2.0x")
        self.assertTrue(m3.triggered_new_level)

        # Recover to -1.5% -> 98.5 (still above MA200=85, resets cooldown lock back to 0)
        s4 = _make_series(base + [96.5, 95.8, 91.5, 98.5])
        m4, st4 = evaluate_etf_dca(QQQ_CFG, s4, st3, reset_drawdown_pct=2.0)
        self.assertFalse(m4.triggered_new_level)
        self.assertEqual(st4["alerted_level"], 0)

        # Drop again to -3.2% -> 96.8 (should trigger L1 again after reset!)
        s5 = _make_series(base + [96.5, 95.8, 91.5, 98.5, 96.8])
        m5, _ = evaluate_etf_dca(QQQ_CFG, s5, st4, reset_drawdown_pct=2.0)
        self.assertTrue(m5.triggered_new_level)

    def test_ma200_cross_trigger(self):
        base = [100.0] * 210
        m_below, st_b = evaluate_etf_dca(VOO_CFG, _make_series(base + [99.0]), {})
        self.assertEqual(m_below.ma200_cross, "CROSSED_BELOW")
        self.assertFalse(m_below.triggered_new_level)
        self.assertTrue(m_below.trend_changed)
        self.assertIn("跌破 MA200", " ".join(m_below.trigger_reasons))

        m_above, _ = evaluate_etf_dca(VOO_CFG, _make_series(base + [99.0, 100.5]), st_b)
        self.assertEqual(m_above.ma200_cross, "CROSSED_ABOVE")
        self.assertFalse(m_above.triggered_new_level)
        self.assertTrue(m_above.trend_changed)

    def test_trigger_anchor_3m_for_ashare(self):
        # Simulate A-share index peaked 150 bars ago at 200.0, now consolidating around 100.0 -> 96.0 (-4% off 3m high, -52% off ATH)
        old_peak = [200.0] * 10 + [100.0] * 195
        cn_cfg = {**STAR50_CFG, "trigger_anchor": "3m", "levels": [{"level": 1, "drawdown_pct": 3.0, "multiplier": "1.5x", "label": "小回调"}]}
        m, st = evaluate_etf_dca(cn_cfg, _make_series(old_peak + [96.0]), {})
        self.assertEqual(m.current_level, 1)  # Uses 3m (-4%), NOT ATH (-52%)
        self.assertTrue(m.triggered_new_level)
        # Rebound to 99.0 (-1% off 3m high) -> resets cooldown even though still -50% below ATH!
        _, st2 = evaluate_etf_dca(cn_cfg, _make_series(old_peak + [96.0, 99.0]), st, reset_drawdown_pct=2.0)
        self.assertEqual(st2["alerted_level"], 0)

    def test_voo_differentiated_ladder_and_markdown(self):
        base = [100.0] * 210
        # Drop -5.2% -> VOO L2 (2.0x), QQQ L2 (1.5x), STAR50 L0 (1.0x since L1 is -6%)
        voo_m, _ = evaluate_etf_dca(VOO_CFG, _make_series(base + [94.8]), {})
        qqq_m, _ = evaluate_etf_dca(QQQ_CFG, _make_series(base + [94.8]), {})
        star_m, _ = evaluate_etf_dca(STAR50_CFG, _make_series(base + [94.8]), {})
        self.assertEqual(voo_m.multiplier, "2.0x")
        self.assertEqual(qqq_m.multiplier, "1.5x")
        self.assertEqual(star_m.multiplier, "1.0x")

        md = render_dca_markdown([qqq_m, voo_m, star_m], mode="weekly")
        self.assertNotIn("|---", md)
        self.assertIn("美股核心指数", md)
        self.assertIn("A股核心指数", md)
        self.assertIn("科创50", md)
        self.assertIn("1个月高点", md)
        self.assertIn("3个月高点", md)
        self.assertIn("半年高点", md)
        self.assertIn("MA200", md)
        self.assertIn("RSI(14)", md)
        self.assertIn("引擎：规则", md)
        self.assertIn("## 🧭 买方行动总结", md)
        self.assertIn("本简报基于公开数据自动整理", md)
        self.assertIn("[█", md)


if __name__ == "__main__":
    unittest.main()
