"""Persistent server-side chart alerts evaluated from committed 1-minute candles.

This is intentionally separate from the options-chain alert engine: chart alerts
operate on price/technical series for instruments written by CandleBuilder.
"""
from __future__ import annotations

import math
import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from alert_db import get_alert_db

_ALLOWED_EXCHANGES = {"NSE", "BSE", "MCX"}
_ALLOWED_METRICS = {"close", "volume", "sma20", "ema20", "rsi14"}
_ALLOWED_OPERATORS = {"above", "below", "crosses_above", "crosses_below"}
_SYMBOL_RE = re.compile(r"^[A-Z0-9._-]{1,40}$")


def init_chart_alerts_db() -> None:
    with get_alert_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chart_alert_rules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                metric TEXT NOT NULL,
                operator TEXT NOT NULL,
                threshold REAL NOT NULL,
                cooldown_seconds INTEGER NOT NULL DEFAULT 60,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_value REAL,
                last_fired_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_chart_alert_rules_symbol_enabled
            ON chart_alert_rules(symbol, enabled)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chart_alert_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id TEXT NOT NULL,
                rule_name TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                metric TEXT NOT NULL,
                operator TEXT NOT NULL,
                threshold REAL NOT NULL,
                actual_value REAL NOT NULL,
                candle_time TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_chart_alert_history_symbol_id
            ON chart_alert_history(symbol, id)
        """)
        conn.commit()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _number(value: Any, label: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(label + " must be a number")
    if not math.isfinite(result):
        raise ValueError(label + " must be finite")
    return result


def _normalise_rule(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()[:64]
    symbol = str(payload.get("symbol") or "").strip().upper()
    exchange = str(payload.get("exchange") or "").strip().upper()
    metric = str(payload.get("metric") or "").strip().lower()
    operator = str(payload.get("operator") or "").strip().lower()
    threshold = _number(payload.get("threshold"), "threshold")
    cooldown = int(payload.get("cooldown_seconds", 60))

    if not name:
        raise ValueError("Rule name is required")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise ValueError("Symbol contains unsupported characters")
    if exchange not in _ALLOWED_EXCHANGES:
        raise ValueError("Server chart alerts support NSE, BSE and MCX instruments only")
    if metric not in _ALLOWED_METRICS:
        raise ValueError("Unsupported metric")
    if operator not in _ALLOWED_OPERATORS:
        raise ValueError("Unsupported condition")
    if cooldown < 15 or cooldown > 86400:
        raise ValueError("Cooldown must be between 15 and 86400 seconds")

    return {
        "name": name,
        "symbol": symbol,
        "exchange": exchange,
        "metric": metric,
        "operator": operator,
        "threshold": threshold,
        "cooldown_seconds": cooldown,
    }


def _row(row) -> dict[str, Any]:
    result = dict(row)
    result["enabled"] = bool(result.get("enabled"))
    return result


def list_chart_alert_rules(symbol: str | None = None) -> list[dict[str, Any]]:
    query = "SELECT * FROM chart_alert_rules"
    params: tuple[Any, ...] = ()
    if symbol:
        query += " WHERE symbol = ?"
        params = (symbol.strip().upper(),)
    query += " ORDER BY created_at DESC"
    with get_alert_db() as conn:
        return [_row(item) for item in conn.execute(query, params).fetchall()]


def create_chart_alert_rule(payload: dict[str, Any]) -> dict[str, Any]:
    import uuid

    rule = _normalise_rule(payload)
    now = _utc_now()
    rule_id = uuid.uuid4().hex
    with get_alert_db() as conn:
        conn.execute("""
            INSERT INTO chart_alert_rules
            (id, name, symbol, exchange, metric, operator, threshold,
             cooldown_seconds, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        """, (
            rule_id, rule["name"], rule["symbol"], rule["exchange"],
            rule["metric"], rule["operator"], rule["threshold"],
            rule["cooldown_seconds"], now, now,
        ))
        conn.commit()
        row = conn.execute("SELECT * FROM chart_alert_rules WHERE id = ?", (rule_id,)).fetchone()
    return _row(row)


def update_chart_alert_rule(rule_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    allowed = {"enabled", "name", "threshold", "cooldown_seconds"}
    if not isinstance(payload, dict) or not payload or set(payload) - allowed:
        raise ValueError("Only enabled, name, threshold and cooldown_seconds can be updated")

    updates: dict[str, Any] = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise ValueError("enabled must be a boolean")
        updates["enabled"] = int(payload["enabled"])
    if "name" in payload:
        name = str(payload["name"]).strip()[:64]
        if not name:
            raise ValueError("Rule name is required")
        updates["name"] = name
    if "threshold" in payload:
        updates["threshold"] = _number(payload["threshold"], "threshold")
    if "cooldown_seconds" in payload:
        cooldown = int(payload["cooldown_seconds"])
        if cooldown < 15 or cooldown > 86400:
            raise ValueError("Cooldown must be between 15 and 86400 seconds")
        updates["cooldown_seconds"] = cooldown
    updates["updated_at"] = _utc_now()

    with get_alert_db() as conn:
        exists = conn.execute("SELECT id FROM chart_alert_rules WHERE id = ?", (rule_id,)).fetchone()
        if exists is None:
            return None
        assignments = ", ".join(key + " = ?" for key in updates)
        conn.execute("UPDATE chart_alert_rules SET " + assignments + " WHERE id = ?",
                     (*updates.values(), rule_id))
        conn.commit()
        row = conn.execute("SELECT * FROM chart_alert_rules WHERE id = ?", (rule_id,)).fetchone()
    return _row(row)


def delete_chart_alert_rule(rule_id: str) -> bool:
    with get_alert_db() as conn:
        cursor = conn.execute("DELETE FROM chart_alert_rules WHERE id = ?", (rule_id,))
        conn.execute("DELETE FROM chart_alert_history WHERE rule_id = ?", (rule_id,))
        conn.commit()
        return cursor.rowcount > 0


def list_chart_alert_history(
    symbol: str | None = None,
    after_id: int = 0,
    limit: int = 50,
) -> list[dict[str, Any]]:
    query = "SELECT * FROM chart_alert_history WHERE id > ?"
    params: list[Any] = [max(0, int(after_id))]
    if symbol:
        query += " AND symbol = ?"
        params.append(symbol.strip().upper())
    query += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(200, int(limit))))
    with get_alert_db() as conn:
        return [dict(row) for row in conn.execute(query, tuple(params)).fetchall()]


def _technical_values(bars: list[dict[str, Any]]) -> dict[str, float]:
    closes = [float(bar["close"]) for bar in bars if _finite(bar.get("close"))]
    latest = closes[-1] if closes else None
    result: dict[str, float] = {}
    if latest is not None:
        result["close"] = latest

    last = bars[-1] if bars else {}
    volume = last.get("volume")
    if _finite(volume):
        result["volume"] = float(volume)

    if len(closes) >= 20:
        result["sma20"] = sum(closes[-20:]) / 20
        alpha = 2 / 21
        ema = sum(closes[:20]) / 20
        for close in closes[20:]:
            ema = close * alpha + ema * (1 - alpha)
        result["ema20"] = ema

    if len(closes) >= 15:
        changes = [closes[index] - closes[index - 1] for index in range(1, len(closes))]
        avg_gain = sum(max(change, 0) for change in changes[:14]) / 14
        avg_loss = sum(max(-change, 0) for change in changes[:14]) / 14
        for change in changes[14:]:
            avg_gain = (avg_gain * 13 + max(change, 0)) / 14
            avg_loss = (avg_loss * 13 + max(-change, 0)) / 14
        result["rsi14"] = 100.0 if avg_loss == 0 and avg_gain else (
            50.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
        )
    return result


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


class ChartAlertEngine:
    """Evaluates enabled chart rules on each committed 1-minute candle."""

    def __init__(self, history_loader: Callable[..., list[dict[str, Any]]]):
        self._history_loader = history_loader
        self._lock = threading.RLock()
        self._bars: dict[str, list[dict[str, Any]]] = {}

    def _history(self, symbol: str) -> list[dict[str, Any]]:
        if symbol not in self._bars:
            loaded = self._history_loader(symbol, limit=250)
            self._bars[symbol] = list(loaded or [])[-250:]
        return self._bars[symbol]

    def on_candle(self, candle: dict[str, Any]) -> list[dict[str, Any]]:
        symbol = str(candle.get("symbol") or "").strip().upper()
        timestamp = str(candle.get("ts_minute") or "")
        if not symbol or not timestamp:
            return []

        with self._lock:
            bars = self._history(symbol)
            if bars and str(bars[-1].get("ts_minute")) == timestamp:
                bars[-1] = dict(candle)
            else:
                bars.append(dict(candle))
            if len(bars) > 250:
                del bars[:-250]
            values = _technical_values(bars)
            previous_values = _technical_values(bars[:-1]) if len(bars) > 1 else {}

        if not values:
            return []

        now = _utc_now()
        fired: list[dict[str, Any]] = []
        with get_alert_db() as conn:
            rules = conn.execute(
                "SELECT * FROM chart_alert_rules WHERE symbol = ? AND enabled = 1",
                (symbol,),
            ).fetchall()
            for rule in rules:
                metric = rule["metric"]
                current = values.get(metric)
                if current is None or not math.isfinite(current):
                    continue

                previous = rule["last_value"]
                if previous is None:
                    # A rule added after this symbol's candle cache was warm
                    # must still be able to detect the very next cross.
                    previous = previous_values.get(metric)
                threshold = float(rule["threshold"])
                operator = rule["operator"]
                if operator == "above":
                    matched = current >= threshold
                elif operator == "below":
                    matched = current <= threshold
                elif operator == "crosses_above":
                    matched = previous is not None and float(previous) <= threshold and current > threshold
                else:
                    matched = previous is not None and float(previous) >= threshold and current < threshold

                cooldown_ok = True
                last_fired = rule["last_fired_at"]
                if last_fired:
                    try:
                        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last_fired)).total_seconds()
                        cooldown_ok = elapsed >= int(rule["cooldown_seconds"])
                    except (TypeError, ValueError):
                        cooldown_ok = True

                conn.execute(
                    "UPDATE chart_alert_rules SET last_value = ?, updated_at = ? WHERE id = ?",
                    (current, now, rule["id"]),
                )
                if not matched or not cooldown_ok:
                    continue

                cursor = conn.execute("""
                    INSERT INTO chart_alert_history
                    (rule_id, rule_name, symbol, exchange, metric, operator,
                     threshold, actual_value, candle_time, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    rule["id"], rule["name"], symbol, rule["exchange"], metric,
                    operator, threshold, current, timestamp, now,
                ))
                conn.execute(
                    "UPDATE chart_alert_rules SET last_fired_at = ? WHERE id = ?",
                    (now, rule["id"]),
                )
                fired.append({
                    "id": cursor.lastrowid,
                    "rule_id": rule["id"],
                    "name": rule["name"],
                    "symbol": symbol,
                    "exchange": rule["exchange"],
                    "metric": metric,
                    "operator": operator,
                    "threshold": threshold,
                    "actual_value": current,
                    "candle_time": timestamp,
                    "created_at": now,
                })
            conn.commit()
        return fired
