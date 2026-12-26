#!/usr/bin/env python3
"""CLI actions for a broker-free paper ledger."""
import argparse
import os

from paper_trading import PaperTradingLedger


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "record", "open", "adjust", "close", "partial", "cancel", "reconcile"))
    parser.add_argument("--file", default=os.getenv("PAPER_LEDGER", "paper-ledger.json"))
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
