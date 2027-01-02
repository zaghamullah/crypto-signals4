# Three-Phase Completion Criteria

## Phase 1 — Trading Operations Platform
- Complete: signal lifecycle and audit, fee-aware P&L, manual close/partial close/level adjustments, UTC loss gates, reconciliation primitives, chart entry/SL/TP/current-price overlays, public data-only dashboard, disabled live trading, CLI and GitHub Actions paper actions, and sequenced/hash audit helpers.
- Remaining gate: production dashboard mutation requires a private authenticated action service; GitHub Pages deliberately cannot hold or execute secrets.

## Phase 2 — Research and Risk Engine
- Complete: next-candle open backtest entries, fee/slippage assumptions, 60/40 holdout, drawdown, bootstrap sensitivity, sample gates, fixed-fractional sizing, TP1/TP2/TP3 plans, trailing/breakeven helpers, drawdown/consecutive/correlation risk blocks, and draft/approved/active/rollback configuration lifecycle.
- Remaining gate: spread/variable slippage/portfolio exposure data and live historical sample sufficiency remain inputs to a real validation run. No strategy can be marked active without sufficient out-of-sample evidence.

## Phase 3 — Broker Execution and Intelligence
- Complete: testnet-only broker boundary, idempotent order key handling, acknowledged/cancelled testnet records, circuit breaker, signed webhook payload, data freshness, external notification payloads, CSV/JSON/PDF exports and reconciliation workflow.
- Explicitly disabled: real network order submission, live credentials and live activation. The repository cannot place live orders because `BrokerAdapter` only permits `testnet`, and testnet credentials are not implemented with a real exchange transport.
- Completion gate: real testnet account transport, broker acknowledgement/reconciliation, production secret protection, outage tests and explicit human approval are required before live activation.

## Repository Safety Rules
- `trading_enabled` is forced to `false`.
- `mode` is forced to `paper`.
- Live and testnet keys must never be committed or stored in dashboard JSON.
- Existing open paper trades remain monitored after signal or loss gates are activated.
