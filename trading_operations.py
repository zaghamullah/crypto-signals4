"""Controlled paper/risk operations and a disabled-by-default broker boundary."""
import copy
import hashlib
import hmac
import csv
import datetime
import io
import json
import math
import os
import time


def position_size(account_balance, risk_pct, entry, stop, max_exposure_pct=100.0, max_quantity=None):
    """Fixed-fractional ATR/stop-based quantity before fees and exchange constraints."""
    values = (account_balance, risk_pct, entry, stop, max_exposure_pct)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in values):
        raise ValueError("position sizing values must be numbers")
    account_balance, risk_pct, entry, stop, max_exposure_pct = map(float, values)
    if not all(math.isfinite(v) for v in values):
        raise ValueError("position sizing values must be finite")
    if account_balance <= 0 or entry <= 0 or risk_pct <= 0 or risk_pct > 100:
        raise ValueError("invalid account, entry or risk percentage")
    if max_exposure_pct <= 0 or max_exposure_pct > 100:
        raise ValueError("max_exposure_pct must be in (0, 100]")
    risk_cash = account_balance * risk_pct / 100
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        raise ValueError("stop must differ from entry")
    quantity = risk_cash / stop_distance
    quantity = min(quantity, account_balance * max_exposure_pct / 100 / entry)
    if max_quantity is not None:
        if isinstance(max_quantity, bool) or not isinstance(max_quantity, (int, float)):
            raise ValueError("max_quantity must be numeric")
        quantity = min(quantity, float(max_quantity))
    return max(0.0, quantity)


def partial_exit_plan(entry, stop, tp, side="BUY", splits=(0.33, 0.33, 0.34)):
    if side not in ("BUY", "SELL"):
        raise ValueError("side must be BUY or SELL")
    if len(splits) != 3 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in splits):
        raise ValueError("three numeric split values are required")
    splits = tuple(float(v) for v in splits)
    if any(v <= 0 for v in splits) or not math.isclose(sum(splits), 1.0, abs_tol=1e-9):
        raise ValueError("partial exits must be positive and sum to 1")
    if side == "BUY":
        if not stop < entry < tp:
            raise ValueError("BUY requires stop < entry < target")
        return [
            {"name": "TP1", "fraction": splits[0], "price": entry + (tp - entry) / 3},
            {"name": "TP2", "fraction": splits[1], "price": entry + 2 * (tp - entry) / 3},
            {"name": "TP3", "fraction": splits[2], "price": tp},
        ]
    if not tp < entry < stop:
        raise ValueError("SELL requires target < entry < stop")
    return [
        {"name": "TP1", "fraction": splits[0], "price": entry - (entry - tp) / 3},
        {"name": "TP2", "fraction": splits[1], "price": entry - 2 * (entry - tp) / 3},
        {"name": "TP3", "fraction": splits[2], "price": tp},
    ]


class RiskEngine:
    def __init__(self, max_drawdown_pct=10.0, consecutive_loss_limit=3,
                 cooldown_minutes=60, max_correlated_exposure_pct=30.0):
        self.max_drawdown_pct = max_drawdown_pct
        self.consecutive_loss_limit = consecutive_loss_limit
        self.cooldown_minutes = cooldown_minutes
        self.max_correlated_exposure_pct = max_correlated_exposure_pct

    def evaluate(self, account_equity, starting_equity, closed_trades,
                 open_trades=None, now=None, correlation_groups=None):
        if account_equity <= 0 or starting_equity <= 0:
            raise ValueError("equity values must be positive")
        now = time.time() if now is None else now

        def closed_epoch(trade):
            value = trade.get("closed_at")
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                try:
                    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    return 0.0
            return 0.0

        drawdown = max(0.0, (starting_equity - account_equity) / starting_equity * 100)
        ordered = sorted(closed_trades, key=closed_epoch)
        consecutive = 0
        for trade in reversed(ordered):
            if trade.get("pnl", 0) < 0:
                consecutive += 1
            else:
                break

        reasons = []
        if drawdown >= self.max_drawdown_pct:
            reasons.append("drawdown limit")
        cooldown_until = None
        if consecutive >= self.consecutive_loss_limit:
            cooldown_until = closed_epoch(ordered[-1]) + self.cooldown_minutes * 60
            reasons.append("consecutive-loss limit")

        exposed = {}
        correlation_groups = correlation_groups or {}
        for trade in open_trades or []:
            symbol = trade["symbol"]
            group = correlation_groups.get(symbol, symbol)
            exposed[group] = exposed.get(group, 0.0) + trade.get("notional", 0.0)
        exposure_pct = {}
        for group, notional in exposed.items():
            exposure_pct[group] = notional / starting_equity * 100
            if exposure_pct[group] > self.max_correlated_exposure_pct:
                reasons.append(f"correlated exposure: {group}")

        blocked = bool(reasons)
        return {
            "blocked": blocked,
            "reasons": reasons,
            "drawdown_pct": drawdown,
            "consecutive_losses": consecutive,
            "cooldown_minutes": max(0, int((cooldown_until - now + 59) // 60))
            if "consecutive-loss limit" in reasons else 0,
            "cooldown_until": cooldown_until if "consecutive-loss limit" in reasons else None,
            "correlated_exposure_pct": exposure_pct,
        }


class ConfigLifecycle:
    def __init__(self):
        self._configs = {}

    def create(self, name, config, requested_by):
        if name in self._configs:
            raise ValueError(f"config {name} already exists")
        return self._put(name, config, "draft", requested_by)

    def update(self, name, config, requested_by):
        if name not in self._configs:
            raise KeyError(name)
        if self._configs[name]["status"] != "draft":
            raise ValueError("only draft configurations can be edited")
        return self._put(name, config, "draft", requested_by)

    def approve(self, name, approved_by):
        record = self._configs[name]
        if record["status"] != "draft":
            raise ValueError("only draft configurations can be approved")
        record["status"] = "approved"
        record["approved_by"] = approved_by
        record["history"].append({"status": "approved", "by": approved_by})
        return copy.deepcopy(record)

    def activate(self, name, activated_by):
        record = self._configs[name]
        if record["status"] != "approved":
            raise ValueError("only approved configurations can be activated")
        record["status"] = "active"
        record["activated_by"] = activated_by
        record["history"].append({"status": "active", "by": activated_by})
        return copy.deepcopy(record)

    def rollback(self, name, activated_by):
        record = self._configs[name]
        record["status"] = "draft"
        record["active_backup"] = copy.deepcopy(record["config"])
        record["history"].append({"status": "rolled_back", "by": activated_by})
        return copy.deepcopy(record)

    def get(self, name):
        return copy.deepcopy(self._configs[name])

    def _put(self, name, config, status, actor):
        record = {
            "name": name,
            "config": copy.deepcopy(config),
            "status": status,
            "history": [{"status": status, "by": actor}],
            "approved_by": None,
            "activated_by": None,
            "active_backup": None,
        }
        self._configs[name] = record
        return copy.deepcopy(record)


def reconcile_state(open_trades, observed_trades, stale_after_seconds=300, now=None):
    """Compare local open state to a broker/price-provider snapshot without mutating either."""
    now = time.time() if now is None else now
    local = {t["symbol"]: t for t in open_trades}
    observed = {t["symbol"]: t for t in observed_trades}
    issues = []
    for symbol in sorted(set(local) | set(observed)):
        if symbol not in observed:
            issues.append({"kind": "missing_at_broker", "symbol": symbol})
        elif symbol not in local:
            issues.append({"kind": "broker_only", "symbol": symbol})
        elif local[symbol].get("quantity") != observed[symbol].get("quantity"):
            issues.append({"kind": "quantity_mismatch", "symbol": symbol,
                           "local": local[symbol].get("quantity"),
                           "observed": observed[symbol].get("quantity")})
        age = now - local[symbol].get("opened_at_epoch", now)
        if age > stale_after_seconds:
            issues.append({"kind": "stale_state", "symbol": symbol, "age_seconds": age})
    return {"ok": not issues, "issues": issues}


class BrokerAdapter:
    """Safety boundary: no network or order methods are permitted unless explicitly configured."""

    def __init__(self, environment="disabled", api_key=None, api_secret=None):
        if environment not in ("disabled", "testnet"):
            raise ValueError("environment must be disabled or testnet")
        self.environment = environment
        self.api_key = api_key
        self.api_secret = api_secret
        self._orders = {}

    def place_order(self, client_order_id, **order):
        if self.environment != "testnet":
            raise RuntimeError("broker order submission is disabled")
        if not self.api_key or not self.api_secret:
            raise RuntimeError("testnet credentials are not configured")
        if client_order_id in self._orders:
            return copy.deepcopy(self._orders[client_order_id])
        signature = hmac.new(self.api_secret.encode(), str(order).encode(), hashlib.sha256).hexdigest()
        result = {
            "client_order_id": client_order_id,
            "status": "acknowledged",
            "environment": "testnet",
            "signature": signature,
            "order": copy.deepcopy(order),
        }
        self._orders[client_order_id] = result
        return copy.deepcopy(result)

    def cancel_order(self, client_order_id):
        if self.environment != "testnet":
            raise RuntimeError("broker order submission is disabled")
        if client_order_id not in self._orders:
            raise KeyError(client_order_id)
        self._orders[client_order_id]["status"] = "cancelled"
        return copy.deepcopy(self._orders[client_order_id])


def append_hash_record(records, record):
    """Append a SHA-256 chained audit record; no records in the input list are mutated."""
    out = copy.deepcopy(records)
    previous = out[-1]["record_hash"] if out else "0" * 64
    payload = copy.deepcopy(record)
    payload["previous_hash"] = previous
    payload["record_hash"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    out.append(payload)
    return out


def verify_hash_chain(records):
    previous = "0" * 64
    for record in records:
        payload = copy.deepcopy(record)
        digest = payload.pop("record_hash", None)
        if payload.get("previous_hash") != previous:
            return False
        calculated = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if not hmac.compare_digest(digest or "", calculated):
            return False
        previous = digest
    return True


def export_json(records):
    return json.dumps(records, indent=2, sort_keys=True, allow_nan=False)


def export_csv(records):
    records = list(records)
    if not records:
        return ""
    fieldnames = sorted({key for record in records for key in record})
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(records)
    return stream.getvalue()


def export_pdf_text(title, lines):
    """Create a minimal standards-compatible PDF with plain text, no third-party dependency."""
    text_lines = [title] + list(lines)
    escaped = [
        line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        for line in text_lines
    ]
    stream = "BT\n/F1 12 Tf\n72 740 Td\n"
    for index, line in enumerate(escaped):
        stream += ("T* " if index else "") + f"({line[:120]}) Tj\n"
    stream += "ET"
    objects = []
    objects.append("<< /Type /Catalog /Pages 2 0 R >>")
    objects.append("<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    objects.append("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>")
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objects.append(f"<< /Length {len(stream.encode('latin-1', 'replace'))} >>\nstream\n{stream}\nendstream")
    pdf = "%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf.encode("latin-1", "replace")))
        pdf += f"{index} 0 obj\n{obj}\nendobj\n"
    xref = len(pdf.encode("latin-1", "replace"))
    pdf += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    for offset in offsets[1:]:
        pdf += f"{offset:010d} 00000 n \n"
    pdf += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF"
    return pdf.encode("latin-1", "replace")


def signed_webhook_payload(secret, payload):
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return body, {"X-Signature-SHA256": signature}


def notify_discord(webhook_url, payload):
    """Build a Discord-compatible payload; network delivery is intentionally outside this module."""
    if not isinstance(webhook_url, str) or not webhook_url.startswith("https://"):
        raise ValueError("Discord webhook URL must use HTTPS")
    return {"url": webhook_url, "payload": copy.deepcopy(payload)}


def notify_email(recipient, subject, body):
    if not isinstance(recipient, str) or "@" not in recipient:
        raise ValueError("valid recipient email is required")
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("subject is required")
    return {"recipient": recipient, "subject": subject, "body": body}


def strategy_health(trades, minimum_trades=100, minimum_oos_trades=30, target_expectancy=0.0):
    trades = list(trades)
    wins = sum(1 for trade in trades if trade.get("pnl", trade.get("R", 0)) > 0)
    losses = sum(1 for trade in trades if trade.get("pnl", trade.get("R", 0)) <= 0)
    net = sum(trade.get("pnl", trade.get("R", 0)) for trade in trades)
    oos = [trade for trade in trades if trade.get("oos")]
    oos_net = sum(trade.get("pnl", trade.get("R", 0)) for trade in oos)
    active = len(trades) >= minimum_trades and len(oos) >= minimum_oos_trades and oos_net > target_expectancy
    return {
        "active": active,
        "total_trades": len(trades),
        "oos_trades": len(oos),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": wins / len(trades) * 100 if trades else 0.0,
        "net": net,
        "oos_net": oos_net,
        "reasons": [] if active else [
            reason for reason, failed in (
                ("minimum trade sample", len(trades) < minimum_trades),
                ("minimum holdout sample", len(oos) < minimum_oos_trades),
                ("positive holdout expectancy", oos_net <= target_expectancy),
            ) if failed
        ],
    }


def data_freshness(updated_at, now=None, stale_after_seconds=900):
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
        raise ValueError("updated_at must be a Unix timestamp")
    now = time.time() if now is None else now
    age = max(0.0, now - updated_at)
    return {"fresh": age <= stale_after_seconds, "age_seconds": age,
            "stale_after_seconds": stale_after_seconds}


class CircuitBreaker:
    def __init__(self, failure_threshold=3, cooldown_seconds=300):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.failures = 0
        self.open_until = 0.0

    def allow(self, now=None):
        now = time.time() if now is None else now
        if self.open_until and now < self.open_until:
            return False
        if self.open_until and now >= self.open_until:
            self.open_until = 0.0
            self.failures = 0
        return True

    def success(self):
        self.failures = 0
        self.open_until = 0.0

    def failure(self, now=None):
        now = time.time() if now is None else now
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.open_until = now + self.cooldown_seconds
