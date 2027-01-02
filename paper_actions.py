#!/usr/bin/env python3
"""CLI actions for a broker-free paper ledger."""
import argparse
import os
import time

from trading_operations import position_size

from paper_trading import PaperTradingLedger


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "record", "open", "adjust", "close", "partial", "cancel", "reconcile", "manual", "state-status"))
    parser.add_argument("--file", default=os.getenv("PAPER_LEDGER", "paper-ledger.json"))
    parser.add_argument("--state", help="canonical signal_once state.json for manual Actions")
    parser.add_argument("--signal-id")
    parser.add_argument("--symbol")
    parser.add_argument("--side", choices=("BUY", "SELL"))
    parser.add_argument("--entry", type=float)
    parser.add_argument("--stop", type=float)
    parser.add_argument("--target", type=float)
    parser.add_argument("--quantity", type=float)
    parser.add_argument("--price", type=float)
    parser.add_argument("--exit-fee", type=float, default=0)
    parser.add_argument("--entry-fee", type=float, default=0)
    parser.add_argument("--reason", default="manual")
    parser.add_argument("--at")
    parser.add_argument("--parent")
    args = parser.parse_args()

    if args.state:
        import json
        state_path = args.state
        try:
            with open(state_path) as f:
                state = json.load(f)
        except Exception:
            state = {}
        state.setdefault("open", {})
        state.setdefault("signals", {})
        state.setdefault("history", [])
        state.setdefault("stats", {"tp": 0, "sl": 0, "exp": 0, "pnl": 0.0, "grades": {}, "sides": {},
                                  "market_close": 0})
        state.setdefault("risk_accounting", {
            "starting_balance": 10000.0, "realized_pnl": 0.0, "peak_equity": 10000.0,
        })
        if args.action == "manual":
            if not all((args.symbol, args.side, args.entry, args.stop, args.target)):
                raise SystemExit("--symbol --side --entry --stop --target are required")
            symbol = args.symbol.upper()
            if symbol in state["open"]:
                raise SystemExit(f"{symbol} is already open")
            quantity = position_size(state["risk_accounting"]["starting_balance"], 1.0,
                                     args.entry, args.stop, max_exposure_pct=10.0)
            now = time.time()
            signal_id = f"{symbol}-{int(now)}"
            trade = {
                "sym": symbol, "side": args.side, "entry": args.entry, "sl": args.stop,
                "tp": args.target, "grade": "MANUAL", "time": now, "quantity": quantity,
                "risk_cash": quantity * abs(args.entry - args.stop), "sizing_source": "manual",
                "signal_id": signal_id, "parent_signal_id": None, "relation": "standalone",
                "feat": {"score": 100, "stop_pct": round(abs(args.stop - args.entry) / args.entry * 100, 3)},
            }
            state["open"][symbol] = trade
            state["signals"][symbol] = args.side
            state.setdefault("signal_instances", []).append({
                "signal_id": signal_id, "parent_signal_id": None, "relation": "standalone",
                "sym": symbol, "side": args.side, "entry": args.entry, "sl": args.stop,
                "tp": args.target, "time": int(now), "status": "open",
            })
        elif args.action == "close":
            if not args.symbol or args.price is None:
                raise SystemExit("--symbol and --price are required")
            symbol = args.symbol.upper()
            if symbol not in state["open"]:
                raise SystemExit(f"{symbol} is not open")
            trade = state["open"].pop(symbol)
            pnl = (args.price - trade["entry"]) / trade["entry"] * 100 if trade["side"] == "BUY" \
                else (trade["entry"] - args.price) / trade["entry"] * 100
            quantity = trade.get("quantity", 0.0)
            account_pnl = ((args.price - trade["entry"]) if trade["side"] == "BUY"
                           else (trade["entry"] - args.price)) * quantity
            state["risk_accounting"]["realized_pnl"] += account_pnl
            state["risk_accounting"]["peak_equity"] = max(
                state["risk_accounting"]["peak_equity"],
                state["risk_accounting"]["starting_balance"] + state["risk_accounting"]["realized_pnl"],
            )
            state["stats"]["pnl"] = round(state["stats"]["pnl"] + pnl, 4)
            kind = args.reason if args.reason in ("tp", "sl", "exp", "manual") else "manual"
            state["stats"][kind] = state["stats"].get(kind, 0) + 1
            now = int(time.time())
            state["history"].append({
                "sym": symbol, "side": trade["side"], "grade": trade.get("grade"), "result": kind,
                "pnl": round(pnl, 3), "account_pnl": round(account_pnl, 2),
                "mfe": 0.0, "opened": int(trade["time"]), "closed": now,
                "reason": args.reason, "price_source": "actual",
            })
            del state["history"][:-1000]
            state["signals"].pop(symbol, None)
            for instance in reversed(state.setdefault("signal_instances", [])):
                if instance.get("sym") == symbol and instance.get("status") == "open":
                    instance["status"] = "closed"
                    instance["closed"] = now
                    instance["result"] = kind
                    instance["exit"] = args.price
                    break
        elif args.action == "adjust":
            if not args.symbol:
                raise SystemExit("--symbol is required")
            symbol = args.symbol.upper()
            if symbol not in state["open"]:
                raise SystemExit(f"{symbol} is not open")
            trade = state["open"][symbol]
            if args.stop is not None:
                trade["sl"] = args.stop
            if args.target is not None:
                trade["tp"] = args.target
        elif args.action not in ("state-status", "reconcile"):
            raise SystemExit(f"{args.action} is not supported for --state")

        if args.action != "state-status":
            os.makedirs(os.path.dirname(os.path.abspath(state_path)), exist_ok=True)
            tmp = state_path + ".tmp"
            with open(tmp, "w") as f:
                import json
                json.dump(state, f, indent=1, sort_keys=True)
            os.replace(tmp, state_path)
        print(json.dumps(state, indent=1, sort_keys=True))
        return

    ledger = PaperTradingLedger.load(args.file) if os.path.exists(args.file) else PaperTradingLedger()
    if args.action == "status":
        print(ledger.to_dict())
    elif args.action == "record":
        print(ledger.record_signal(args.signal_id, args.symbol, args.side, args.entry,
                                   args.stop, args.target, args.at, args.parent))
    elif args.action == "open":
        print(ledger.open_signal(args.signal_id, args.quantity, args.at))
    elif args.action == "adjust":
        print(ledger.adjust_levels(args.symbol, stop_loss=args.stop, take_profit=args.target,
                                   at=args.at, reason=args.reason))
    elif args.action == "close":
        print(ledger.close_trade(args.symbol, args.price, args.at, args.reason,
                                 entry_fee=args.entry_fee, exit_fee=args.exit_fee,
                                 price_source="actual"))
    elif args.action == "partial":
        print(ledger.partial_close(args.symbol, args.quantity, args.price, args.at, args.reason,
                                   exit_fee=args.exit_fee, price_source="actual"))
    elif args.action == "cancel":
        print(ledger.cancel_signal(args.signal_id, args.at, args.reason))
    elif args.action == "reconcile":
        print(ledger.reconcile(args.at))
    else:
        raise SystemExit("unknown action")

    if args.action != "status":
        ledger.save(args.file)


if __name__ == "__main__":
    main()
