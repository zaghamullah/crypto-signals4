"""Broker-free paper-trading ledger with JSON persistence and gross P&L (no fees)."""
import copy
from datetime import datetime, timezone
import json
import math
import os
import tempfile


_VERSION = 1


def _number(value, name, allow_zero=False, allow_negative=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if value < 0 and not allow_negative:
        raise ValueError(f"{name} must be non-negative")
    if value == 0 and not allow_zero:
        raise ValueError(f"{name} must be positive")
    return value


def _timestamp(value=None):
    if value is None:
        parsed = datetime.now(timezone.utc)
    else:
        if not isinstance(value, str):
            raise ValueError("timestamp must be an ISO 8601 string")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("timestamp must be an ISO 8601 string") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
    return parsed.isoformat().replace("+00:00", "Z")


def _symbol(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("symbol must be a non-empty string")
    return value.strip().upper()


def _pnl(side, entry, exit_price, quantity):
    direction = 1 if side == "BUY" else -1
    return direction * (exit_price - entry) * quantity


class PaperTradingLedger:
    """Track hypothetical positions and P&L; this class never submits orders."""

    def __init__(self, starting_balance=10000.0):
        self.starting_balance = _number(starting_balance, "starting_balance", allow_zero=True)
        self._open_trades = {}
        self._closed_trades = []

    @property
    def open_trades(self):
        return copy.deepcopy(self._open_trades)

    @property
    def closed_trades(self):
        return copy.deepcopy(self._closed_trades)

    @property
    def realized_pnl(self):
        return sum(trade["pnl"] for trade in self._closed_trades)

    @property
    def unrealized_pnl(self):
        return sum(
            _pnl(t["side"], t["entry_price"], t["mark_price"], t["quantity"])
            for t in self._open_trades.values()
        )

    @property
    def balance(self):
        return self.starting_balance + self.realized_pnl

    @property
    def equity(self):
        return self.balance + self.unrealized_pnl

    def open_trade(self, symbol, side, entry_price, quantity, stop_loss, take_profit, opened_at=None):
        symbol = _symbol(symbol)
        if symbol in self._open_trades:
            raise ValueError(f"{symbol} already has an open trade")
        if side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")

        entry = _number(entry_price, "entry_price")
        qty = _number(quantity, "quantity")
        stop = _number(stop_loss, "stop_loss")
        target = _number(take_profit, "take_profit")
        if side == "BUY" and not stop < entry < target:
            raise ValueError("BUY trades require stop_loss < entry_price < take_profit")
        if side == "SELL" and not target < entry < stop:
            raise ValueError("SELL trades require take_profit < entry_price < stop_loss")

        opened_at = _timestamp(opened_at)
        trade = {
            "symbol": symbol,
            "side": side,
            "entry_price": entry,
            "quantity": qty,
            "stop_loss": stop,
            "take_profit": target,
            "opened_at": opened_at,
            "mark_price": entry,
        }
        self._open_trades[symbol] = trade
        return copy.deepcopy(trade)

    def mark_price(self, symbol, price):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        self._open_trades[symbol]["mark_price"] = _number(price, "price")
        return copy.deepcopy(self._open_trades[symbol])

    def close_trade(self, symbol, exit_price, closed_at=None, reason="manual"):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")

        trade = self._open_trades[symbol]
        closed_at = _timestamp(closed_at)
        if closed_at < trade["opened_at"]:
            raise ValueError("closed_at cannot be earlier than opened_at")
        exit_price = _number(exit_price, "exit_price")
        closed = {
            **trade,
            "exit_price": exit_price,
            "closed_at": closed_at,
            "reason": reason.strip(),
            "pnl": _pnl(trade["side"], trade["entry_price"], exit_price, trade["quantity"]),
        }
        del self._open_trades[symbol]
        self._closed_trades.append(closed)
        return copy.deepcopy(closed)

    def to_dict(self):
        return {
            "version": _VERSION,
            "starting_balance": self.starting_balance,
            "open_trades": self.open_trades,
            "closed_trades": self.closed_trades,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or type(data.get("version")) is not int or data.get("version") != _VERSION:
            raise ValueError("unsupported or invalid ledger version")
        ledger = cls(data.get("starting_balance"))
        open_trades = data.get("open_trades")
        closed_trades = data.get("closed_trades")
        if not isinstance(open_trades, dict) or not isinstance(closed_trades, list):
            raise ValueError("invalid ledger trade collections")

        for symbol, trade in open_trades.items():
            if not isinstance(trade, dict) or trade.get("symbol") != symbol:
                raise ValueError("invalid open trade record")
            ledger.open_trade(
                symbol, trade.get("side"), trade.get("entry_price"), trade.get("quantity"),
                trade.get("stop_loss"), trade.get("take_profit"), trade.get("opened_at"),
            )
            ledger.mark_price(symbol, trade.get("mark_price"))

        for trade in closed_trades:
            if not isinstance(trade, dict):
                raise ValueError("invalid closed trade record")
            symbol = _symbol(trade.get("symbol"))
            side = trade.get("side")
            if side not in ("BUY", "SELL"):
                raise ValueError("closed trade side must be BUY or SELL")
            entry = _number(trade.get("entry_price"), "entry_price")
            quantity = _number(trade.get("quantity"), "quantity")
            stop = _number(trade.get("stop_loss"), "stop_loss")
            target = _number(trade.get("take_profit"), "take_profit")
            exit_price = _number(trade.get("exit_price"), "exit_price")
            opened_at = _timestamp(trade.get("opened_at"))
            closed_at = _timestamp(trade.get("closed_at"))
            if closed_at < opened_at:
                raise ValueError("closed_at cannot be earlier than opened_at")
            if side == "BUY" and not stop < entry < target:
                raise ValueError("invalid BUY trade levels")
            if side == "SELL" and not target < entry < stop:
                raise ValueError("invalid SELL trade levels")
            reason = trade.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("closed trade reason must be a non-empty string")
            pnl = _pnl(side, entry, exit_price, quantity)
            saved_pnl = _number(trade.get("pnl"), "pnl", allow_zero=True, allow_negative=True)
            if not math.isclose(pnl, saved_pnl, rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError("closed trade P&L does not match its prices and quantity")
            ledger._closed_trades.append({
                "symbol": symbol,
                "side": side,
                "entry_price": entry,
                "quantity": quantity,
                "stop_loss": stop,
                "take_profit": target,
                "opened_at": opened_at,
                "mark_price": _number(trade.get("mark_price"), "mark_price"),
                "exit_price": exit_price,
                "closed_at": closed_at,
                "reason": reason.strip(),
                "pnl": pnl,
            })
        return ledger

    def save(self, path):
        path = os.path.abspath(os.fspath(path))
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".paper-trading-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(self.to_dict(), file, indent=2, allow_nan=False)
                file.write("\n")
            os.replace(temporary, path)
        except Exception:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as file:
            return cls.from_dict(json.load(file))
