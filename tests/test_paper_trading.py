import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from paper_trading import PaperTradingLedger  # noqa: E402


class PaperTradingLedgerTests(unittest.TestCase):
    def test_long_trade_updates_realized_and_unrealized_pnl(self):
        ledger = PaperTradingLedger(1000)
        ledger.open_trade("btcusdt", "BUY", 100, 2, 90, 120, "2026-01-01T00:00:00Z")
        ledger.mark_price("BTCUSDT", 110)

        self.assertEqual(ledger.unrealized_pnl, 20)
        self.assertEqual(ledger.equity, 1020)
        closed = ledger.close_trade("BTCUSDT", 115, "2026-01-01T01:00:00Z", "target")
        self.assertEqual(closed["pnl"], 30)
        self.assertEqual(ledger.realized_pnl, 30)
        self.assertEqual(ledger.balance, 1030)
        self.assertEqual(ledger.equity, 1030)
        self.assertEqual(ledger.open_trades, {})

    def test_short_trade_pnl_uses_inverse_price_movement(self):
        ledger = PaperTradingLedger()
        ledger.open_trade("ETHUSDT", "SELL", 50, 3, 60, 40)
        closed = ledger.close_trade("ETHUSDT", 45)

        self.assertEqual(closed["pnl"], 15)
        self.assertEqual(ledger.realized_pnl, 15)

        losing = PaperTradingLedger(100)
        losing.open_trade("ETHUSDT", "SELL", 50, 3, 60, 40)
        self.assertEqual(losing.close_trade("ETHUSDT", 55)["pnl"], -15)
        self.assertEqual(losing.balance, 85)
        self.assertEqual(PaperTradingLedger.from_dict(losing.to_dict()).realized_pnl, -15)

    def test_validates_trade_direction_and_prevents_duplicate_symbol(self):
        ledger = PaperTradingLedger()
        with self.assertRaisesRegex(ValueError, "BUY trades require"):
            ledger.open_trade("BTCUSDT", "BUY", 100, 1, 105, 120)
        ledger.open_trade("BTCUSDT", "BUY", 100, 1, 90, 120)
        with self.assertRaisesRegex(ValueError, "already has an open"):
            ledger.open_trade("btcusdt", "SELL", 100, 1, 110, 90)

    def test_rejects_non_finite_and_invalid_values(self):
        ledger = PaperTradingLedger()
        with self.assertRaisesRegex(ValueError, "entry_price"):
            ledger.open_trade("BTCUSDT", "BUY", float("nan"), 1, 90, 120)
        with self.assertRaisesRegex(ValueError, "side must"):
            ledger.open_trade("BTCUSDT", "LONG", 100, 1, 90, 120)
        with self.assertRaisesRegex(ValueError, "quantity"):
            ledger.open_trade("BTCUSDT", "BUY", 100, 0, 90, 120)

    def test_persistence_round_trips_open_and_closed_trades(self):
        ledger = PaperTradingLedger(2500)
        ledger.open_trade("BTCUSDT", "BUY", 100, 2, 90, 120, "2026-02-01T00:00:00Z")
        ledger.mark_price("BTCUSDT", 105)
        ledger.close_trade("BTCUSDT", 110, "2026-02-01T01:00:00Z", "manual")
        ledger.open_trade("ETHUSDT", "SELL", 50, 1, 60, 40, "2026-02-01T02:00:00Z")
        ledger.mark_price("ETHUSDT", 45)

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ledger.json")
            ledger.save(path)
            loaded = PaperTradingLedger.load(path)

        self.assertEqual(loaded.to_dict(), ledger.to_dict())
        self.assertEqual(loaded.realized_pnl, 20)
        self.assertEqual(loaded.unrealized_pnl, 5)
        self.assertEqual(loaded.equity, 2525)

    def test_loaded_state_rejects_tampered_pnl(self):
        ledger = PaperTradingLedger()
        ledger.open_trade("BTCUSDT", "BUY", 100, 1, 90, 120, "2026-01-01T00:00:00Z")
        closed = ledger.close_trade("BTCUSDT", 110, "2026-01-01T01:00:00Z")
        state = ledger.to_dict()
        state["closed_trades"][0]["pnl"] = closed["pnl"] + 1

        with self.assertRaisesRegex(ValueError, "P&L"):
            PaperTradingLedger.from_dict(state)

    def test_trade_views_are_defensive_copies(self):
        ledger = PaperTradingLedger()
        ledger.open_trade("BTCUSDT", "BUY", 100, 1, 90, 120)
        trades = ledger.open_trades
        trades["BTCUSDT"]["entry_price"] = 0

        self.assertEqual(ledger.open_trades["BTCUSDT"]["entry_price"], 100)

    def test_missing_open_trade_is_an_explicit_error(self):
        ledger = PaperTradingLedger()
        with self.assertRaisesRegex(KeyError, "no open trade"):
            ledger.mark_price("BTCUSDT", 100)
        with self.assertRaisesRegex(KeyError, "no open trade"):
            ledger.close_trade("BTCUSDT", 100)


if __name__ == "__main__":
    unittest.main()
