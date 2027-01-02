import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from paper_trading import PaperTradingLedger, RiskLimitExceededError  # noqa: E402


class PaperTradingLedgerTests(unittest.TestCase):
    def test_daily_and_weekly_caps_use_utc_periods(self):
        daily = PaperTradingLedger(10000)
        daily.open_trade("BTCUSDT", "BUY", 100, 100, 90, 120, "2026-03-10T12:00:00Z")
        daily.close_trade("BTCUSDT", 98, "2026-03-10T12:05:00Z")
        day_status = daily.risk_status("2026-03-10T12:10:00Z")
        self.assertEqual(day_status["daily_pnl"], -200)
        self.assertTrue(day_status["blocked"])
        self.assertIn("daily loss limit", day_status["reasons"])

        weekly = PaperTradingLedger(10000)
        weekly.open_trade("ETHUSDT", "BUY", 100, 100, 90, 120, "2026-03-02T09:00:00Z")
        weekly.close_trade("ETHUSDT", 94, "2026-03-02T09:05:00Z")
        week_status = weekly.risk_status("2026-03-03T12:00:00Z")
        self.assertEqual(week_status["daily_pnl"], 0)
        self.assertEqual(week_status["weekly_pnl"], -600)
        self.assertEqual(week_status["reasons"], ["weekly loss limit"])

    def test_daily_unrealized_pnl_uses_last_mark_at_utc_day_boundary(self):
        ledger = PaperTradingLedger(10000)
        ledger.open_trade("BTCUSDT", "BUY", 100, 1, 90, 120, "2026-03-09T23:00:00Z")
        ledger.mark_price("BTCUSDT", 110, "2026-03-09T23:59:00Z")
        ledger.mark_price("BTCUSDT", 109, "2026-03-10T00:01:00Z")

        status = ledger.risk_status("2026-03-10T00:02:00Z")
        self.assertEqual(status["daily_pnl"], -1)
        self.assertEqual(status["weekly_pnl"], 9)

    def test_loss_gate_blocks_new_open_but_keeps_existing_trade(self):
        ledger = PaperTradingLedger(10000)
        ledger.open_trade("BTCUSDT", "BUY", 100, 100, 90, 120)
        blocked = {
            "as_of": "2026-03-10T12:10:00Z",
            "daily_pnl": -200,
            "weekly_pnl": -200,
            "blocked": True,
            "reasons": ["daily loss limit"],
        }
        with patch.object(ledger, "risk_status", return_value=blocked):
            with self.assertRaisesRegex(RiskLimitExceededError, "daily loss limit"):
                ledger.open_trade("ETHUSDT", "BUY", 100, 1, 90, 120)

        self.assertEqual(set(ledger.open_trades), {"BTCUSDT"})
        self.assertEqual(ledger.audit_log[-1]["event"], "trade_open_blocked")

    def test_v2_state_migrates_without_losing_signal_audit_or_open_trade(self):
        ledger = PaperTradingLedger(5000, daily_loss_limit_pct=1.5, weekly_loss_limit_pct=4)
        ledger.record_signal("legacy-v2", "BTCUSDT", "BUY", 100, 90, 120, "2026-03-01T00:00:00Z")
        ledger.open_signal("legacy-v2", 1, "2026-03-01T00:01:00Z")
        legacy = ledger.to_dict()
        legacy["version"] = 2
        legacy.pop("risk_limits")

        restored = PaperTradingLedger.from_dict(legacy)
        self.assertEqual(restored.get_signal("legacy-v2")["status"], "open")
        self.assertEqual(restored.open_trades["BTCUSDT"]["signal_id"], "legacy-v2")
        self.assertEqual(restored.audit_log, legacy["audit_log"])
        self.assertEqual(restored.risk_limits, {"daily_loss_limit_pct": 2, "weekly_loss_limit_pct": 5})

    def test_signal_moves_through_open_and_closed_lifecycle_with_audit_events(self):
        ledger = PaperTradingLedger(1000)
        ledger.record_signal("sig-1", "BTCUSDT", "BUY", 100, 90, 120, "2026-03-01T00:00:00Z")
        self.assertEqual(ledger.get_signal("sig-1")["status"], "pending")
        ledger.open_signal("sig-1", 2, "2026-03-01T00:05:00Z")
        ledger.mark_price("BTCUSDT", 105, "2026-03-01T00:10:00Z")
        ledger.close_trade("BTCUSDT", 110, "2026-03-01T01:00:00Z", "target")

        self.assertEqual(ledger.get_signal("sig-1")["status"], "closed")
        self.assertEqual(ledger.get_signal("sig-1")["reason"], "target")
        self.assertEqual(
            [entry["event"] for entry in ledger.audit_log],
            ["signal_recorded", "trade_opened", "signal_opened", "price_marked", "trade_closed", "signal_closed"],
        )
        self.assertEqual([entry["sequence"] for entry in ledger.audit_log], list(range(1, 7)))

    def test_pending_signal_can_be_cancelled_or_expired_once(self):
        ledger = PaperTradingLedger()
        ledger.record_signal("cancel-me", "BTCUSDT", "BUY", 100, 90, 120, "2026-03-01T00:00:00Z")
        ledger.cancel_signal("cancel-me", "2026-03-01T00:01:00Z", "superseded")
        ledger.record_signal("expire-me", "ETHUSDT", "SELL", 50, 60, 40, "2026-03-01T00:00:00Z")
        ledger.expire_signal("expire-me", "2026-03-01T00:02:00Z")

        self.assertEqual(ledger.get_signal("cancel-me")["status"], "cancelled")
        self.assertEqual(ledger.get_signal("expire-me")["status"], "expired")
        with self.assertRaisesRegex(ValueError, "not pending"):
            ledger.open_signal("cancel-me", 1, "2026-03-01T00:03:00Z")

    def test_expiring_an_open_signal_closes_its_position_and_persists(self):
        ledger = PaperTradingLedger()
        ledger.record_signal("sig-exp", "BTCUSDT", "BUY", 100, 90, 120, "2026-03-01T00:00:00Z")
        ledger.open_signal("sig-exp", 1, "2026-03-01T00:01:00Z")
        ledger.close_trade("BTCUSDT", 102, "2026-03-01T02:00:00Z", "expired")
        loaded = PaperTradingLedger.from_dict(ledger.to_dict())

        self.assertEqual(loaded.get_signal("sig-exp")["status"], "expired")
        self.assertEqual(loaded.closed_trades[0]["signal_id"], "sig-exp")

    def test_adjust_levels_updates_signal_and_records_before_after_audit(self):
        ledger = PaperTradingLedger()
        ledger.record_signal("sig-adjust", "BTCUSDT", "BUY", 100, 90, 120, "2026-03-01T00:00:00Z")
        ledger.open_signal("sig-adjust", 1, "2026-03-01T00:01:00Z")

        updated = ledger.adjust_levels("BTCUSDT", stop_loss=95, at="2026-03-01T00:02:00Z")

        self.assertEqual((updated["stop_loss"], updated["take_profit"]), (95, 120))
        self.assertEqual(ledger.get_signal("sig-adjust")["stop_loss"], 95)
        event = ledger.audit_log[-1]
        self.assertEqual(event["event"], "levels_adjusted")
        self.assertEqual(event["details"]["before"], {"stop_loss": 90, "take_profit": 120})
        self.assertEqual(event["details"]["after"], {"stop_loss": 95, "take_profit": 120})
        self.assertEqual(PaperTradingLedger.from_dict(ledger.to_dict()).open_trades["BTCUSDT"]["stop_loss"], 95)
        with self.assertRaisesRegex(ValueError, "previous signal update"):
            ledger.adjust_levels("BTCUSDT", take_profit=125, at="2026-03-01T00:01:00Z")

    def test_partial_close_and_manual_close_record_fees_and_net_pnl(self):
        ledger = PaperTradingLedger(1000)
        ledger.open_trade("BTCUSDT", "BUY", 100, 3, 90, 120, "2026-03-01T00:00:00Z", entry_fee=3)
        partial = ledger.partial_close("BTCUSDT", 1, 110, "2026-03-01T00:10:00Z",
                                       reason="TP1", exit_fee=1, price_source="actual")
        self.assertEqual(partial["gross_pnl"], 10)
        self.assertEqual(partial["pnl"], 8)
        closed = ledger.close_trade("BTCUSDT", 120, "2026-03-01T00:20:00Z",
                                    reason="TP3", exit_fee=2, price_source="actual")
        self.assertEqual(closed["pnl"], 36)
        loaded = PaperTradingLedger.from_dict(ledger.to_dict())
        self.assertEqual(loaded.realized_pnl, 44)
        self.assertEqual(loaded.closed_trades[0]["result"], "partial")

    def test_invalid_level_adjustment_leaves_position_unchanged(self):
        ledger = PaperTradingLedger()
        ledger.open_trade("BTCUSDT", "BUY", 100, 1, 90, 120, "2026-03-01T00:00:00Z")
        prior_audit = ledger.audit_log

        with self.assertRaisesRegex(ValueError, "BUY trades require"):
            ledger.adjust_levels("BTCUSDT", stop_loss=121, at="2026-03-01T00:01:00Z")

        self.assertEqual(ledger.open_trades["BTCUSDT"]["stop_loss"], 90)
        self.assertEqual(ledger.audit_log, prior_audit)

    def test_lifecycle_and_audit_log_survive_file_round_trip(self):
        ledger = PaperTradingLedger()
        ledger.record_signal("sig-1", "BTCUSDT", "BUY", 100, 90, 120, "2026-03-01T00:00:00Z")
        ledger.open_signal("sig-1", 1, "2026-03-01T00:01:00Z")
        audit = ledger.audit_log
        audit.clear()

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ledger.json")
            ledger.save(path)
            loaded = PaperTradingLedger.load(path)

        self.assertEqual(loaded.signals, ledger.signals)
        self.assertEqual(loaded.audit_log, ledger.audit_log)
        self.assertEqual(loaded.audit_log[-1]["sequence"], 3)

    def test_version_one_ledger_state_migrates(self):
        ledger = PaperTradingLedger()
        ledger.open_trade("BTCUSDT", "BUY", 100, 1, 90, 120, "2026-03-01T00:00:00Z")
        legacy = ledger.to_dict()
        legacy["version"] = 1
        legacy.pop("signals")
        legacy.pop("audit_log")
        legacy["open_trades"]["BTCUSDT"].pop("signal_id")

        loaded = PaperTradingLedger.from_dict(legacy)
        self.assertEqual(loaded.open_trades["BTCUSDT"]["signal_id"], None)
        self.assertEqual(loaded.audit_log, [])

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
