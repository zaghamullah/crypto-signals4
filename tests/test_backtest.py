import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DATA_DIR"] = tempfile.mkdtemp()

import backtest as B  # noqa: E402


class BacktestEvidenceTests(unittest.TestCase):
    def test_simulation_enters_at_next_candle_open(self):
        size = 303
        data = {
            "t": [i * 3600000 for i in range(size)],
            "o": [100.0] * size,
            "h": [106.0] * size,
            "l": [104.0] * size,
            "c": [100.0] * size,
            "v": [1.0] * size,
            "tb": [0.5] * size,
        }
        data["o"][301] = 105.0
        with patch.object(B.S, "analyze_full", return_value={"score": 10, "atr": 1, "parts": {}}), \
                patch.object(B.S, "trade_levels", side_effect=lambda d, side, entry, atr: (entry - 10, entry + 20, 10)), \
                patch.object(B.S, "smc_levels", side_effect=lambda d, side, entry, atr: (entry - 10, entry + 20, 10)), \
                patch.object(B.S, "PRE_SCORE", 5), patch.object(B.S, "MAX_SL_PCT", 100), \
                patch.object(B, "trend_flags", return_value={}):
            trades = B.simulate("BTCUSDT", data)

        self.assertEqual(len(trades["atr"]), 1)
        self.assertEqual(trades["atr"][0]["entry"], 105)
        self.assertEqual(trades["atr"][0]["opened"], data["t"][301])
        self.assertTrue(trades["atr"][0]["oos"])

    def test_stop_gap_fills_at_open_and_ambiguous_bar_assumes_stop(self):
        gap = {"o": [100, 87], "h": [100, 95], "l": [100, 85], "c": [100, 90]}
        result, index = B.resolve(gap, 1, 2, True, 100, 90, 120, 10)
        self.assertEqual((result, index), (-1.3, 1))

        ambiguous = {"o": [100, 100], "h": [100, 121], "l": [100, 89], "c": [100, 105]}
        result, index = B.resolve(ambiguous, 1, 2, True, 100, 90, 120, 10)
        self.assertEqual((result, index), (-1.0, 1))

    def test_sample_reliability_uses_explicit_thresholds(self):
        self.assertEqual(B.reliability(29), "insufficient sample (<30)")
        self.assertEqual(B.reliability(30), "preliminary sample")
        self.assertEqual(B.reliability(100), "larger sample (still not predictive)")

    def test_drawdown_orders_combined_trades_by_close_time(self):
        trades = [
            {"closed": 3, "sym": "ETHUSDT", "R": -3, "pct": -3},
            {"closed": 1, "sym": "BTCUSDT", "R": 2, "pct": 2},
            {"closed": 2, "sym": "BTCUSDT", "R": -1, "pct": -1},
        ]
        self.assertEqual(B.max_drawdown_r(trades), 4)
        self.assertEqual(B.st(trades)["dd"], 4)

    def test_bootstrap_is_reproducible_and_reports_net_risk_metrics(self):
        trades = [{"Rn": value} for value in (2, -1, 0.5, -0.5)]
        first = B.monte_carlo(trades, simulations=250, seed=7)
        second = B.monte_carlo(trades, simulations=250, seed=7)

        self.assertEqual(first, second)
        self.assertEqual(set(first), {"p05_final_r", "p95_drawdown_r", "sampled_n"})
        self.assertEqual(first["sampled_n"], 4)
        self.assertGreaterEqual(first["p95_drawdown_r"], 0)
        self.assertIsNone(B.monte_carlo([]))


if __name__ == "__main__":
    unittest.main()
