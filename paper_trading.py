"""Broker-free paper-trading ledger with JSON persistence, fees and net P&L."""
import copy
from datetime import datetime, timedelta, timezone
import json
import math
import os
import tempfile


_VERSION = 4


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


def _signal_id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("signal_id must be a non-empty string")
    return value.strip()


def _pnl(side, entry, exit_price, quantity):
    direction = 1 if side == "BUY" else -1
    return direction * (exit_price - entry) * quantity


class RiskLimitExceededError(RuntimeError):
    """Raised when a configured daily or weekly loss gate blocks a new paper trade."""

    def __init__(self, reasons):
        self.reasons = tuple(reasons)
        super().__init__("new paper trade blocked: " + ", ".join(self.reasons))


class PaperTradingLedger:
    """Track hypothetical trades and pending/open/terminal signals; never submits orders.

    Every accepted state change adds a sequenced event to the exposed audit log.
    """

    def __init__(self, starting_balance=10000.0, daily_loss_limit_pct=2.0, weekly_loss_limit_pct=5.0):
        self.starting_balance = _number(starting_balance, "starting_balance", allow_zero=True)
        self.daily_loss_limit_pct = _number(daily_loss_limit_pct, "daily_loss_limit_pct")
        self.weekly_loss_limit_pct = _number(weekly_loss_limit_pct, "weekly_loss_limit_pct")
        self._open_trades = {}
        self._closed_trades = []
        self._signals = {}
        self._audit_log = []

    @property
    def open_trades(self):
        return copy.deepcopy(self._open_trades)

    @property
    def closed_trades(self):
        return copy.deepcopy(self._closed_trades)

    @property
    def signals(self):
        return copy.deepcopy(self._signals)

    @property
    def audit_log(self):
        return copy.deepcopy(self._audit_log)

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

    @property
    def risk_limits(self):
        return {
            "daily_loss_limit_pct": self.daily_loss_limit_pct,
            "weekly_loss_limit_pct": self.weekly_loss_limit_pct,
        }

    @staticmethod
    def _datetime(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def _price_at(self, trade, boundary):
        candidates = [
            (event["at"], event["details"]["price"])
            for event in self._audit_log
            if event["event"] == "price_marked"
            and event["symbol"] == trade["symbol"]
            and event["signal_id"] == trade["signal_id"]
            and trade["opened_at"] <= event["at"] <= boundary
        ]
        return max(candidates, default=(None, trade["entry_price"]))[1]

    def _period_pnl(self, start, end):
        pnl = 0.0
        for trade in self._closed_trades:
            if start <= trade["closed_at"] <= end:
                baseline = (trade["entry_price"] if trade["opened_at"] >= start
                            else self._price_at(trade, start))
                pnl += _pnl(trade["side"], baseline, trade["exit_price"], trade["quantity"])
        for trade in self._open_trades.values():
            if trade["opened_at"] <= end:
                baseline = (trade["entry_price"] if trade["opened_at"] >= start
                            else self._price_at(trade, start))
                pnl += _pnl(trade["side"], baseline, trade["mark_price"], trade["quantity"])
        return pnl

    def risk_status(self, at=None):
        """Report period losses using UTC boundaries and current marks for open paper positions."""
        at = _timestamp(at)
        now = self._datetime(at)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = day_start - timedelta(days=day_start.weekday())
        day_pnl = self._period_pnl(_timestamp(day_start.isoformat()), at)
        week_pnl = self._period_pnl(_timestamp(week_start.isoformat()), at)
        daily_limit = self.starting_balance * self.daily_loss_limit_pct / 100
        weekly_limit = self.starting_balance * self.weekly_loss_limit_pct / 100
        reasons = []
        if day_pnl < 0 and day_pnl <= -daily_limit:
            reasons.append("daily loss limit")
        if week_pnl < 0 and week_pnl <= -weekly_limit:
            reasons.append("weekly loss limit")
        return {
            "as_of": at,
            "day_start": _timestamp(day_start.isoformat()),
            "week_start": _timestamp(week_start.isoformat()),
            "daily_pnl": day_pnl,
            "weekly_pnl": week_pnl,
            "daily_limit": daily_limit,
            "weekly_limit": weekly_limit,
            "blocked": bool(reasons),
            "reasons": reasons,
        }

    def _ensure_new_trade_allowed(self, symbol, signal_id=None):
        risk = self.risk_status()
        if risk["blocked"]:
            self._append_audit("trade_open_blocked", risk["as_of"], symbol, signal_id, {
                "reasons": risk["reasons"],
                "daily_pnl": risk["daily_pnl"],
                "weekly_pnl": risk["weekly_pnl"],
            })
            raise RiskLimitExceededError(risk["reasons"])

    @staticmethod
    def _validate_setup(symbol, side, entry_price, stop_loss, take_profit):
        symbol = _symbol(symbol)
        if side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        entry = _number(entry_price, "entry_price")
        stop = _number(stop_loss, "stop_loss")
        target = _number(take_profit, "take_profit")
        if side == "BUY" and not stop < entry < target:
            raise ValueError("BUY trades require stop_loss < entry_price < take_profit")
        if side == "SELL" and not target < entry < stop:
            raise ValueError("SELL trades require take_profit < entry_price < stop_loss")
        return symbol, side, entry, stop, target

    def _append_audit(self, event, at, symbol=None, signal_id=None, details=None):
        self._audit_log.append({
            "sequence": len(self._audit_log) + 1,
            "event": event,
            "at": _timestamp(at),
            "symbol": symbol,
            "signal_id": signal_id,
            "details": copy.deepcopy(details or {}),
        })

    def open_trade(self, symbol, side, entry_price, quantity, stop_loss, take_profit, opened_at=None, entry_fee=0.0):
        return self._open_trade(symbol, side, entry_price, quantity, stop_loss, take_profit,
                                opened_at, entry_fee=entry_fee)

    def _open_trade(self, symbol, side, entry_price, quantity, stop_loss, take_profit,
                    opened_at=None, signal_id=None, check_risk=True, entry_fee=0.0):
        symbol, side, entry, stop, target = self._validate_setup(symbol, side, entry_price, stop_loss, take_profit)
        if symbol in self._open_trades:
            raise ValueError(f"{symbol} already has an open trade")
        qty = _number(quantity, "quantity")
        opened_at = _timestamp(opened_at)
        entry_fee = _number(entry_fee, "entry_fee", allow_zero=True)
        if check_risk:
            self._ensure_new_trade_allowed(symbol, signal_id)
        trade = {
            "symbol": symbol,
            "side": side,
            "entry_price": entry,
            "quantity": qty,
            "stop_loss": stop,
            "take_profit": target,
            "opened_at": opened_at,
            "mark_price": entry,
            "signal_id": signal_id,
            "entry_fee": entry_fee,
        }
        self._open_trades[symbol] = trade
        self._append_audit("trade_opened", opened_at, symbol, signal_id, {
            "side": side, "entry_price": entry, "quantity": qty, "stop_loss": stop, "take_profit": target,
        })
        return copy.deepcopy(trade)

    def record_signal(self, signal_id, symbol, side, entry_price, stop_loss, take_profit, recorded_at=None,
                      parent_signal_id=None, relation="standalone"):
        signal_id = _signal_id(signal_id)
        if signal_id in self._signals:
            raise ValueError(f"signal {signal_id} already exists")
        if relation not in ("standalone", "reentry", "child", "duplicate"):
            raise ValueError("relation must be standalone, reentry, child or duplicate")
        if parent_signal_id is not None:
            parent_signal_id = _signal_id(parent_signal_id)
            if parent_signal_id not in self._signals:
                raise KeyError(f"unknown parent signal {parent_signal_id}")
            if relation == "standalone":
                raise ValueError("parent_signal_id requires a re-entry relation")
        symbol, side, entry, stop, target = self._validate_setup(
            symbol, side, entry_price, stop_loss, take_profit,
        )
        duplicate = any(
            s["status"] in ("pending", "open")
            and s["symbol"] == symbol
            and s["side"] == side
            and s["entry_price"] == entry
            and s["stop_loss"] == stop
            and s["take_profit"] == target
            for s in self._signals.values()
        )
        if duplicate and relation == "standalone":
            relation = "duplicate"
        recorded_at = _timestamp(recorded_at)
        signal = {
            "signal_id": signal_id,
            "symbol": symbol,
            "side": side,
            "entry_price": entry,
            "stop_loss": stop,
            "take_profit": target,
            "status": "pending",
            "recorded_at": recorded_at,
            "updated_at": recorded_at,
            "quantity": None,
            "opened_at": None,
            "closed_at": None,
            "reason": None,
            "parent_signal_id": parent_signal_id,
            "relation": relation,
        }
        self._signals[signal_id] = signal
        self._append_audit("signal_recorded", recorded_at, symbol, signal_id, {
            "side": side, "entry_price": entry, "stop_loss": stop, "take_profit": target,
            "parent_signal_id": parent_signal_id, "relation": relation,
        })
        return copy.deepcopy(signal)

    def get_signal(self, signal_id):
        signal_id = _signal_id(signal_id)
        if signal_id not in self._signals:
            raise KeyError(f"unknown signal {signal_id}")
        return copy.deepcopy(self._signals[signal_id])

    def open_signal(self, signal_id, quantity, opened_at=None):
        signal_id = _signal_id(signal_id)
        signal = self._signals.get(signal_id)
        if signal is None:
            raise KeyError(f"unknown signal {signal_id}")
        if signal["status"] != "pending":
            raise ValueError(f"signal {signal_id} is {signal['status']}, not pending")
        opened_at = _timestamp(opened_at)
        if opened_at < signal["recorded_at"]:
            raise ValueError("opened_at cannot be earlier than recorded_at")
        self._open_trade(
            signal["symbol"], signal["side"], signal["entry_price"], quantity,
            signal["stop_loss"], signal["take_profit"], opened_at, signal_id,
        )
        signal.update(status="open", quantity=_number(quantity, "quantity"),
                       opened_at=opened_at, updated_at=opened_at)
        self._append_audit("signal_opened", opened_at, signal["symbol"], signal_id, {
            "quantity": signal["quantity"],
        })
        return copy.deepcopy(signal)

    def _finish_pending_signal(self, signal_id, status, at=None, reason=None):
        signal_id = _signal_id(signal_id)
        signal = self._signals.get(signal_id)
        if signal is None:
            raise KeyError(f"unknown signal {signal_id}")
        if signal["status"] != "pending":
            raise ValueError(f"signal {signal_id} is {signal['status']}, not pending")
        at = _timestamp(at)
        if at < signal["recorded_at"]:
            raise ValueError("lifecycle timestamp cannot be earlier than recorded_at")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("reason must be a non-empty string")
        signal.update(status=status, updated_at=at, reason=reason.strip() if reason else status)
        self._append_audit(f"signal_{status}", at, signal["symbol"], signal_id, {
            "reason": signal["reason"],
        })
        return copy.deepcopy(signal)

    def cancel_signal(self, signal_id, at=None, reason="cancelled"):
        return self._finish_pending_signal(signal_id, "cancelled", at, reason)

    def expire_signal(self, signal_id, at=None, reason="expired"):
        return self._finish_pending_signal(signal_id, "expired", at, reason)

    def reconcile(self, now=None, stale_after_seconds=86400):
        """Detect stale open trades and duplicate pending signals; no live state is changed."""
        now = _timestamp(now)
        now_dt = self._datetime(now)
        stale_after = _number(stale_after_seconds, "stale_after_seconds", allow_zero=True)
        issues = []
        for symbol, trade in self._open_trades.items():
            opened = self._datetime(trade["opened_at"])
            if (now_dt - opened).total_seconds() > stale_after:
                issues.append({"kind": "stale_open_trade", "symbol": symbol,
                               "signal_id": trade["signal_id"], "opened_at": trade["opened_at"]})
        seen = set()
        for signal_id, signal in self._signals.items():
            key = (signal["symbol"], signal["side"], round(signal["entry_price"], 8),
                   round(signal["stop_loss"], 8), round(signal["take_profit"], 8))
            if signal["status"] == "pending":
                if key in seen:
                    issues.append({"kind": "duplicate_pending_signal", "symbol": signal["symbol"],
                                   "signal_id": signal_id})
                seen.add(key)
        self._append_audit("reconciliation", now, None, None, {"issues": issues})
        return {"as_of": now, "issues": issues, "stale_count": sum(i["kind"] == "stale_open_trade" for i in issues),
                "duplicate_count": sum(i["kind"] == "duplicate_pending_signal" for i in issues)}

    def mark_price(self, symbol, price, at=None):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        self._open_trades[symbol]["mark_price"] = _number(price, "price")
        trade = self._open_trades[symbol]
        self._append_audit("price_marked", at, symbol, trade["signal_id"], {
            "price": trade["mark_price"],
        })
        return copy.deepcopy(self._open_trades[symbol])

    def adjust_levels(self, symbol, stop_loss=None, take_profit=None, at=None, reason="manual"):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        trade = self._open_trades[symbol]
        stop = trade["stop_loss"] if stop_loss is None else _number(stop_loss, "stop_loss")
        target = trade["take_profit"] if take_profit is None else _number(take_profit, "take_profit")
        _, _, _, stop, target = self._validate_setup(
            symbol, trade["side"], trade["entry_price"], stop, target,
        )
        at = _timestamp(at)
        if at < trade["opened_at"]:
            raise ValueError("adjustment time cannot be earlier than opened_at")
        if trade["signal_id"] is not None and at < self._signals[trade["signal_id"]]["updated_at"]:
            raise ValueError("adjustment time cannot precede the previous signal update")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")

        before = {"stop_loss": trade["stop_loss"], "take_profit": trade["take_profit"]}
        trade.update(stop_loss=stop, take_profit=target)
        self._append_audit("levels_adjusted", at, symbol, trade["signal_id"], {
            "before": before, "after": {"stop_loss": stop, "take_profit": target},
            "reason": reason.strip(),
        })
        if trade["signal_id"] is not None:
            signal = self._signals[trade["signal_id"]]
            signal.update(stop_loss=stop, take_profit=target, updated_at=at)
        return copy.deepcopy(trade)

    def move_to_breakeven(self, symbol, at=None, reason="breakeven"):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        trade = self._open_trades[symbol]
        stop = trade["entry_price"]
        if trade["side"] == "BUY" and stop <= trade["stop_loss"]:
            return copy.deepcopy(trade)
        if trade["side"] == "SELL" and stop >= trade["stop_loss"]:
            return copy.deepcopy(trade)
        return self.adjust_levels(symbol, stop_loss=stop, at=at, reason=reason)

    def apply_trailing_stop(self, symbol, mark_price, atr=None, atr_multiplier=1.5, at=None, reason="trailing"):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        trade = self._open_trades[symbol]
        mark = _number(mark_price, "mark_price")
        if atr is not None:
            atr = _number(atr, "atr")
            atr_multiplier = _number(atr_multiplier, "atr_multiplier")
            candidate = mark - atr * atr_multiplier if trade["side"] == "BUY" else mark + atr * atr_multiplier
        else:
            candidate = mark
        if trade["side"] == "BUY":
            if candidate <= trade["stop_loss"]:
                return copy.deepcopy(trade)
        elif candidate >= trade["stop_loss"]:
            return copy.deepcopy(trade)
        return self.adjust_levels(symbol, stop_loss=candidate, at=at, reason=reason)

    def partial_close(self, symbol, quantity, exit_price, closed_at=None, reason="tp1",
                      exit_fee=0.0, price_source="actual"):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        trade = self._open_trades[symbol]
        quantity = _number(quantity, "quantity")
        if quantity >= trade["quantity"]:
            raise ValueError("partial close quantity must be less than remaining quantity")
        closed_at = _timestamp(closed_at)
        if closed_at < trade["opened_at"]:
            raise ValueError("partial close time cannot be earlier than opened_at")
        exit_price = _number(exit_price, "exit_price")
        exit_fee = _number(exit_fee, "exit_fee", allow_zero=True)
        if price_source not in ("actual", "estimated"):
            raise ValueError("price_source must be actual or estimated")

        gross_pnl = _pnl(trade["side"], trade["entry_price"], exit_price, quantity)
        allocated_entry_fee = trade["entry_fee"] * quantity / trade["quantity"]
        net_pnl = gross_pnl - allocated_entry_fee - exit_fee
        partial = {
            "symbol": symbol,
            "side": trade["side"],
            "quantity": quantity,
            "entry_price": trade["entry_price"],
            "exit_price": exit_price,
            "closed_at": closed_at,
            "reason": reason,
            "entry_fee": allocated_entry_fee,
            "exit_fee": exit_fee,
            "price_source": price_source,
            "gross_pnl": gross_pnl,
            "pnl": net_pnl,
            "signal_id": trade["signal_id"],
        }
        trade["quantity"] -= quantity
        trade["entry_fee"] *= trade["quantity"] / (trade["quantity"] + quantity)
        self._closed_trades.append({**trade, **partial,
                                    "result": "partial",
                                    "mark_price": trade["mark_price"],
                                    "stop_loss": trade["stop_loss"],
                                    "take_profit": trade["take_profit"],
                                    "opened_at": trade["opened_at"]})
        self._append_audit("partial_closed", closed_at, symbol, trade["signal_id"], {
            "quantity": quantity, "exit_price": exit_price, "gross_pnl": gross_pnl,
            "net_pnl": net_pnl, "reason": reason,
        })
        if trade["signal_id"] is not None:
            signal = self._signals[trade["signal_id"]]
            signal["quantity"] = trade["quantity"]
            signal["updated_at"] = closed_at
        return copy.deepcopy(partial)

    def close_trade(self, symbol, exit_price, closed_at=None, reason="manual",
                    entry_fee=None, exit_fee=0.0, price_source="estimated"):
        symbol = _symbol(symbol)
        if symbol not in self._open_trades:
            raise KeyError(f"no open trade for {symbol}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        if price_source not in ("actual", "estimated"):
            raise ValueError("price_source must be actual or estimated")
        trade = self._open_trades[symbol]
        entry_fee = trade["entry_fee"] if entry_fee is None else _number(entry_fee, "entry_fee", allow_zero=True)
        exit_fee = _number(exit_fee, "exit_fee", allow_zero=True)
        closed_at = _timestamp(closed_at)
        if closed_at < trade["opened_at"]:
            raise ValueError("closed_at cannot be earlier than opened_at")
        if trade["signal_id"] is not None and closed_at < self._signals[trade["signal_id"]]["updated_at"]:
            raise ValueError("closed_at cannot precede the previous signal update")
        exit_price = _number(exit_price, "exit_price")
        gross_pnl = _pnl(trade["side"], trade["entry_price"], exit_price, trade["quantity"])
        closed = {
            **trade,
            "exit_price": exit_price,
            "closed_at": closed_at,
            "reason": reason.strip(),
            "entry_fee": entry_fee,
            "exit_fee": exit_fee,
            "price_source": price_source,
            "gross_pnl": gross_pnl,
            "pnl": gross_pnl - entry_fee - exit_fee,
            "result": "closed",
        }
        del self._open_trades[symbol]
        self._closed_trades.append(closed)
        self._append_audit("trade_closed", closed_at, symbol, trade["signal_id"], {
            "exit_price": exit_price, "pnl": closed["pnl"], "reason": closed["reason"],
            "entry_fee": entry_fee, "exit_fee": exit_fee, "price_source": price_source,
        })
        if trade["signal_id"] is not None:
            signal = self._signals[trade["signal_id"]]
            terminal_status = "expired" if closed["reason"].lower() == "expired" else "closed"
            signal.update(status=terminal_status, updated_at=closed_at, closed_at=closed_at, reason=closed["reason"])
            self._append_audit(f"signal_{terminal_status}", closed_at, symbol, trade["signal_id"], {
                "exit_price": exit_price, "pnl": closed["pnl"], "reason": closed["reason"],
            })
        return copy.deepcopy(closed)

    def to_dict(self):
        return {
            "version": _VERSION,
            "starting_balance": self.starting_balance,
            "risk_limits": self.risk_limits,
            "open_trades": self.open_trades,
            "closed_trades": self.closed_trades,
            "signals": self.signals,
            "audit_log": self.audit_log,
        }

    @classmethod
    def _validate_signals(cls, signals):
        validated = {}
        for key, signal in signals.items():
            signal_id = _signal_id(key)
            if not isinstance(signal, dict) or signal.get("signal_id") != signal_id:
                raise ValueError("invalid signal record")
            symbol, side, entry, stop, target = cls._validate_setup(
                signal.get("symbol"), signal.get("side"), signal.get("entry_price"),
                signal.get("stop_loss"), signal.get("take_profit"),
            )
            status = signal.get("status")
            if status not in ("pending", "open", "closed", "cancelled", "expired"):
                raise ValueError("invalid signal status")
            recorded_at = _timestamp(signal.get("recorded_at"))
            updated_at = _timestamp(signal.get("updated_at"))
            if updated_at < recorded_at:
                raise ValueError("signal updated_at cannot precede recorded_at")

            quantity, opened_at, closed_at = signal.get("quantity"), signal.get("opened_at"), signal.get("closed_at")
            reason = signal.get("reason")
            if status in ("open", "closed") or (status == "expired" and quantity is not None):
                quantity = _number(quantity, "quantity")
                opened_at = _timestamp(opened_at)
                if opened_at < recorded_at:
                    raise ValueError("signal opened_at cannot precede recorded_at")
            elif any(value is not None for value in (quantity, opened_at)):
                raise ValueError("non-open signal cannot contain trade-open fields")

            if status == "closed" or (status == "expired" and quantity is not None):
                closed_at = _timestamp(closed_at)
                if closed_at < opened_at:
                    raise ValueError("signal closed_at cannot precede opened_at")
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("terminal signal reason must be non-empty")
            elif closed_at is not None:
                raise ValueError("signal without a closed trade cannot have closed_at")

            if status in ("cancelled", "expired") and quantity is None:
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("terminal signal reason must be non-empty")
            elif status in ("pending", "open") and reason is not None:
                raise ValueError("non-terminal signal cannot have a terminal reason")

            parent_signal_id = signal.get("parent_signal_id")
            relation = signal.get("relation", "standalone")
            if parent_signal_id is not None:
                parent_signal_id = _signal_id(parent_signal_id)
            if relation not in ("standalone", "reentry", "child", "duplicate"):
                raise ValueError("invalid signal relation")
            if parent_signal_id is not None and relation == "standalone":
                raise ValueError("parent signal requires a re-entry relation")

            validated[signal_id] = {
                "signal_id": signal_id,
                "symbol": symbol,
                "side": side,
                "entry_price": entry,
                "stop_loss": stop,
                "take_profit": target,
                "status": status,
                "recorded_at": recorded_at,
                "updated_at": updated_at,
                "quantity": quantity,
                "opened_at": opened_at,
                "closed_at": closed_at,
                "reason": reason.strip() if isinstance(reason, str) else reason,
                "parent_signal_id": parent_signal_id,
                "relation": relation,
            }
        return validated

    @staticmethod
    def _validate_signal_links(ledger):
        open_by_id = {
            trade["signal_id"]: trade for trade in ledger._open_trades.values()
            if trade["signal_id"] is not None
        }
        closed_by_id = {
            trade["signal_id"]: trade for trade in ledger._closed_trades
            if trade["signal_id"] is not None
        }
        if len(open_by_id) != sum(t["signal_id"] is not None for t in ledger._open_trades.values()):
            raise ValueError("multiple open trades linked to one signal")
        if len(closed_by_id) != sum(t["signal_id"] is not None for t in ledger._closed_trades):
            raise ValueError("multiple closed trades linked to one signal")
        for signal_id, signal in ledger._signals.items():
            parent_id = signal["parent_signal_id"]
            if parent_id is not None and parent_id not in ledger._signals:
                raise ValueError("signal references an unknown parent")
            trade = open_by_id.get(signal_id)
            closed = closed_by_id.get(signal_id)
            if signal["status"] == "open":
                if (trade is None or trade["symbol"] != signal["symbol"] or trade["side"] != signal["side"]
                        or trade["entry_price"] != signal["entry_price"] or trade["quantity"] != signal["quantity"]
                        or trade["stop_loss"] != signal["stop_loss"] or trade["take_profit"] != signal["take_profit"]
                        or trade["opened_at"] != signal["opened_at"]):
                    raise ValueError("open signal does not match its open trade")
            elif signal["status"] == "closed" or (signal["status"] == "expired" and signal["quantity"] is not None):
                if (closed is None or closed["symbol"] != signal["symbol"] or closed["side"] != signal["side"]
                        or closed["entry_price"] != signal["entry_price"] or closed["quantity"] != signal["quantity"]
                        or closed["stop_loss"] != signal["stop_loss"] or closed["take_profit"] != signal["take_profit"]
                        or closed["opened_at"] != signal["opened_at"] or closed["closed_at"] != signal["closed_at"]):
                    raise ValueError("closed signal does not match its closed trade")
            elif trade is not None or closed is not None:
                raise ValueError("pending or cancelled signal cannot have a trade")
        if set(open_by_id) - set(ledger._signals) or set(closed_by_id) - set(ledger._signals):
            raise ValueError("trade references an unknown signal")
        if any(event["signal_id"] is not None and event["signal_id"] not in ledger._signals for event in ledger._audit_log):
            raise ValueError("audit event references an unknown signal")

    @staticmethod
    def _validate_audit_log(audit_log):
        validated = []
        for index, event in enumerate(audit_log, 1):
            if not isinstance(event, dict) or type(event.get("sequence")) is not int or event["sequence"] != index:
                raise ValueError("invalid audit sequence")
            name, details = event.get("event"), event.get("details")
            if not isinstance(name, str) or not name.strip() or not isinstance(details, dict):
                raise ValueError("invalid audit event")
            if name == "price_marked":
                _number(details.get("price"), "audit price")
            signal_id = event.get("signal_id")
            symbol = event.get("symbol")
            validated.append({
                "sequence": index,
                "event": name,
                "at": _timestamp(event.get("at")),
                "symbol": _symbol(symbol) if symbol is not None else None,
                "signal_id": _signal_id(signal_id) if signal_id is not None else None,
                "details": copy.deepcopy(details),
            })
        return validated

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or type(data.get("version")) is not int or data.get("version") not in (1, 2, _VERSION):
            raise ValueError("unsupported or invalid ledger version")
        version = data["version"]
        limits = data.get("risk_limits", {})
        if not isinstance(limits, dict):
            raise ValueError("invalid risk limits")
        ledger = cls(
            data.get("starting_balance"),
            limits.get("daily_loss_limit_pct", 2.0),
            limits.get("weekly_loss_limit_pct", 5.0),
        )
        open_trades = data.get("open_trades")
        closed_trades = data.get("closed_trades")
        if not isinstance(open_trades, dict) or not isinstance(closed_trades, list):
            raise ValueError("invalid ledger trade collections")

        for symbol, trade in open_trades.items():
            if not isinstance(trade, dict) or trade.get("symbol") != symbol:
                raise ValueError("invalid open trade record")
            ledger._open_trade(
                symbol, trade.get("side"), trade.get("entry_price"), trade.get("quantity"),
                trade.get("stop_loss"), trade.get("take_profit"), trade.get("opened_at"),
                check_risk=False,
            )
            ledger.mark_price(symbol, trade.get("mark_price"))
            ledger._open_trades[symbol]["signal_id"] = (
                _signal_id(trade["signal_id"]) if trade.get("signal_id") is not None else None
            )
            ledger._open_trades[symbol]["entry_fee"] = _number(
                trade.get("entry_fee", 0), "entry_fee", allow_zero=True,
            )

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
            entry_fee = _number(trade.get("entry_fee", 0), "entry_fee", allow_zero=True)
            exit_fee = _number(trade.get("exit_fee", 0), "exit_fee", allow_zero=True)
            expected_pnl = pnl - entry_fee - exit_fee
            if not math.isclose(expected_pnl, saved_pnl, rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError("closed trade P&L does not match its prices and quantity")
            closed = {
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
                "pnl": expected_pnl,
                "signal_id": _signal_id(trade["signal_id"]) if trade.get("signal_id") is not None else None,
                "entry_fee": entry_fee,
                "exit_fee": exit_fee,
                "price_source": trade.get("price_source", "estimated"),
                "gross_pnl": _number(trade.get("gross_pnl", pnl), "gross_pnl", allow_zero=True, allow_negative=True),
                "result": trade.get("result", "closed"),
            }
            ledger._closed_trades.append(closed)

        if version == 1:
            ledger._audit_log = []
            return ledger

        signals = data.get("signals")
        audit_log = data.get("audit_log")
        if not isinstance(signals, dict) or not isinstance(audit_log, list):
            raise ValueError("invalid signal lifecycle or audit log")
        ledger._signals = cls._validate_signals(signals)
        ledger._audit_log = cls._validate_audit_log(audit_log)
        cls._validate_signal_links(ledger)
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
