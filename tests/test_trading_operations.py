import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from trading_operations import (  # noqa: E402
    BrokerAdapter, CircuitBreaker, ConfigLifecycle, RiskEngine,
    append_hash_record, export_csv, export_json, partial_exit_plan,
    position_size, reconcile_state, signed_webhook_payload, verify_hash_chain,
    data_freshness, export_pdf_text, notify_discord, notify_email, strategy_health,
)


class TradingOperationsTests(unittest.TestCase):
    def test_fixed_fractional_position_sizing_respects_exposure(self):
        quantity = position_size(10000, 1, 100, 95, max_exposure_pct=10)
        self.assertEqual(quantity, 10)
        self.assertLessEqual(quantity * 100, 1000)

    def test_position_sizing_rejects_invalid_levels(self):
        with self.assertRaisesRegex(ValueError, "stop"):
            position_size(10000, 1, 100, 100)

    def test_partial_exit_plan_is_directionally_valid(self):
        buy = partial_exit_plan(100, 90, 130)
        sell = partial_exit_plan(100, 110, 70, side="SELL")
        self.assertEqual([x["name"] for x in buy], ["TP1", "TP2", "TP3"])
        self.assertEqual([round(x["fraction"], 2) for x in buy], [0.33, 0.33, 0.34])
        self.assertTrue(all(a["price"] < b["price"] for a, b in zip(buy, buy[1:])))
        self.assertTrue(all(a["price"] > b["price"] for a, b in zip(sell, sell[1:])))

    def test_risk_engine_blocks_drawdown_losses_and_correlation(self):
        engine = RiskEngine(max_drawdown_pct=10, consecutive_loss_limit=2,
                            cooldown_minutes=30, max_correlated_exposure_pct=20)
        status = engine.evaluate(
            8500, 10000,
            [{"pnl": -100, "closed_at": "2026-03-01"}, {"pnl": -100, "closed_at": "2026-03-02"}],
            [{"symbol": "BTCUSDT", "notional": 2500}],
            correlation_groups={"BTCUSDT": "crypto-large"},
        )
        self.assertTrue(status["blocked"])
        self.assertIn("drawdown limit", status["reasons"])
        self.assertIn("consecutive-loss limit", status["reasons"])
        self.assertIn("correlated exposure: crypto-large", status["reasons"])

    def test_config_lifecycle_requires_approval_before_activation_and_supports_rollback(self):
        lifecycle = ConfigLifecycle()
        lifecycle.create("v1", {"max_open": 6}, "analyst")
        with self.assertRaisesRegex(ValueError, "approved"):
            lifecycle.activate("v1", "operator")
        lifecycle.approve("v1", "risk-owner")
        lifecycle.activate("v1", "operator")
        self.assertEqual(lifecycle.get("v1")["status"], "active")
        rolled = lifecycle.rollback("v1", "operator")
        self.assertEqual(rolled["status"], "draft")

    def test_reconciliation_detects_missing_quantity_and_stale_state(self):
        result = reconcile_state(
            [{"symbol": "BTCUSDT", "quantity": 1, "opened_at_epoch": 100}],
            [{"symbol": "BTCUSDT", "quantity": 2}],
            stale_after_seconds=10,
            now=200,
        )
        kinds = {issue["kind"] for issue in result["issues"]}
        self.assertIn("quantity_mismatch", kinds)
        self.assertIn("stale_state", kinds)
        self.assertFalse(result["ok"])

    def test_broker_adapter_is_disabled_unless_testnet_and_is_idempotent(self):
        disabled = BrokerAdapter()
        with self.assertRaisesRegex(RuntimeError, "disabled"):
            disabled.place_order("key-1", symbol="BTCUSDT")
        testnet = BrokerAdapter("testnet", "key", "secret")
        first = testnet.place_order("key-1", symbol="BTCUSDT")
        second = testnet.place_order("key-1", symbol="ETHUSDT")
        self.assertEqual(first, second)
        self.assertEqual(testnet.cancel_order("key-1")["status"], "cancelled")

    def test_hash_chain_exports_and_signed_webhook(self):
        records = append_hash_record([], {"event": "created"})
        records = append_hash_record(records, {"event": "closed"})
        self.assertTrue(verify_hash_chain(records))
        tampered = [dict(records[0]), dict(records[1])]
        tampered[1]["event"] = "deleted"
        self.assertFalse(verify_hash_chain(tampered))
        self.assertIn("event", export_csv(records))
        self.assertIn('"event"', export_json(records))
        body, headers = signed_webhook_payload("secret", {"signal": "BTCUSDT"})
        self.assertIn("BTCUSDT", body.decode())
        self.assertRegex(headers["X-Signature-SHA256"], r"^[0-9a-f]{64}$")

    def test_circuit_breaker_opens_after_failures_and_cools_down(self):
        breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=60)
        breaker.failure(now=100)
        self.assertTrue(breaker.allow(now=101))
        breaker.failure(now=101)
        self.assertFalse(breaker.allow(now=102))
        self.assertTrue(breaker.allow(now=162))

    def test_strategy_health_requires_sample_and_positive_holdout(self):
        trades = [{"pnl": 1, "oos": False} for _ in range(100)]
        trades += [{"pnl": 1, "oos": True} for _ in range(30)]
        health = strategy_health(trades, minimum_trades=100, minimum_oos_trades=30)
        self.assertTrue(health["active"])
        weak = strategy_health([{"pnl": -1, "oos": True}] * 10)
        self.assertFalse(weak["active"])

    def test_data_freshness_and_external_notification_payloads(self):
        self.assertTrue(data_freshness(100, now=200, stale_after_seconds=150)["fresh"])
        self.assertFalse(data_freshness(100, now=300, stale_after_seconds=150)["fresh"])
        discord = notify_discord("https://example.com/hook", {"content": "Discord"})
        self.assertEqual(discord["url"], "https://example.com/hook")
        email = notify_email("risk@example.com", "Risk report", "blocked")
        self.assertEqual(email["recipient"], "risk@example.com")

    def test_pdf_export_is_created_without_dependencies(self):
        pdf = export_pdf_text("Risk Report", ["Daily gate: on", "Weekly gate: on"])
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"%%EOF", pdf)


if __name__ == "__main__":
    unittest.main()
