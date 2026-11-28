"""Public spot candles from Binance, OKX and Kraken.

No credentials are used. These helpers fetch a UTC calendar day and return
venue-native OHLCV bars. Binance and OKX use BTC/USDT; Kraken uses XBT/USD
(BTC/USD). Kraken's public OHLC endpoint is limited to 720 candles per interval.
Live updates are handled by the browser's public WebSocket connection, not by
opening another backend broker session.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import requests

BINANCE_REST = "https://data-api.binance.vision/api/v3/klines"
OKX_CANDLES = "https://openapi.okx.com/api/v5/market/candles"
OKX_HISTORY_CANDLES = "https://openapi.okx.com/api/v5/market/history-candles"
KRAKEN_OHLC = "https://api.kraken.com/0/public/OHLC"

KRAKEN_INTERVALS = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "4h": 240, "1d": 1440,
}

BINANCE_INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}
OKX_INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}
INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000,
    "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
    "2h": 7_200_000, "4h": 14_400_000, "1d": 86_400_000,
}


def _utc_day_bounds(date_str: str) -> tuple[int, int]:
    try:
        day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError("date must use YYYY-MM-DD") from exc
    start_ms = int(day.timestamp() * 1000)
    return start_ms, start_ms + 86_400_000


def _bar(ts: Any, open_: Any, high: Any, low: Any, close: Any, volume: Any) -> dict:
    return {
        "time": int(ts),
        "open": float(open_),
        "high": float(high),
        "low": float(low),
        "close": float(close),
        "volume": float(volume),
    }


def _fetch_binance(interval: str, start_ms: int, end_ms: int,
                   session: Any = requests) -> list[dict]:
    if interval not in BINANCE_INTERVALS:
        raise ValueError(f"Unsupported Binance interval: {interval}")
    output: dict[int, dict] = {}
    cursor = start_ms
    step_ms = INTERVAL_MS[interval]
    # One UTC day contains at most 1,440 one-minute candles; two pages are
    # sufficient for the smallest supported interval.
    for _ in range(4):
        response = session.get(
            BINANCE_REST,
            params={
                "symbol": "BTCUSDT",
                "interval": interval,
                "startTime": cursor,
                "endTime": end_ms - 1,
                "limit": 1000,
            },
            timeout=15,
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise RuntimeError("Binance returned an unexpected kline response")
        if not rows:
            break
        for row in rows:
            ts = int(row[0])
            if start_ms <= ts < end_ms:
                output[ts] = _bar(ts, row[1], row[2], row[3], row[4], row[5])
        last_ts = int(rows[-1][0])
        next_cursor = last_ts + step_ms
        if len(rows) < 1000 or next_cursor <= cursor or next_cursor >= end_ms:
            break
        cursor = next_cursor
    return [output[key] for key in sorted(output)]


def _fetch_okx(interval: str, start_ms: int, end_ms: int,
               session: Any = requests) -> list[dict]:
    if interval not in OKX_INTERVALS:
        raise ValueError(f"Unsupported OKX interval: {interval}")
    # OKX names hourly intervals with an uppercase H; 1Dutc is the
    # UTC-midnight daily candle variant.
    bar_code = {"1h": "1H", "2h": "2H", "4h": "4H", "1d": "1Dutc"}.get(interval, interval)
    today_start = int(datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp() * 1000)
    # The regular candles endpoint serves the latest window; the history
    # endpoint pages older records. Both are public, unauthenticated endpoints.
    endpoint = OKX_CANDLES if start_ms >= today_start else OKX_HISTORY_CANDLES
    output: dict[int, dict] = {}
    cursor = end_ms
    # The latest-candles endpoint allows 300 rows per page; the historical
    # endpoint allows 100. A 1m UTC day needs 15 historical pages.
    page_limit = 300 if endpoint == OKX_CANDLES else 100
    max_pages = 8 if endpoint == OKX_CANDLES else 16
    for _ in range(max_pages):
        response = session.get(
            endpoint,
            params={"instId": "BTC-USDT", "bar": bar_code, "after": str(cursor), "limit": str(page_limit)},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"OKX error {payload.get('code')}: {payload.get('msg', 'unknown error')}")
        rows = payload.get("data") or []
        if not rows:
            break
        for row in rows:
            ts = int(row[0])
            if start_ms <= ts < end_ms:
                output[ts] = _bar(ts, row[1], row[2], row[3], row[4], row[5])
        oldest = min(int(row[0]) for row in rows)
        if oldest <= start_ms or len(rows) < page_limit or oldest >= cursor:
            break
        cursor = oldest
    return [output[key] for key in sorted(output)]


def _fetch_kraken(interval: str, start_ms: int, end_ms: int,
                  session: Any = requests) -> list[dict]:
    """Fetch public XBT/USD OHLC from Kraken.

    Kraken's public OHLC endpoint returns at most the latest 720 candles for
    the requested interval. It is suitable for recent chart history; deeper
    history should be imported from Kraken's downloadable OHLCVT archive.
    """
    if interval not in KRAKEN_INTERVALS:
        supported = ", ".join(KRAKEN_INTERVALS)
        raise ValueError(f"Unsupported Kraken interval: {interval}. Supported: {supported}")

    response = session.get(
        KRAKEN_OHLC,
        params={
            "pair": "XBTUSD",
            "interval": KRAKEN_INTERVALS[interval],
            "since": start_ms // 1000,
        },
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    errors = payload.get("error") or []
    if errors:
        raise RuntimeError("Kraken error: " + "; ".join(str(item) for item in errors))

    result = payload.get("result") or {}
    pair_keys = [key for key in result if key != "last"]
    if not pair_keys:
        return []

    rows = result[pair_keys[0]]
    output: dict[int, dict] = {}
    for row in rows:
        if len(row) < 8:
            continue
        timestamp_ms = int(float(row[0]) * 1000)
        if start_ms <= timestamp_ms < end_ms:
            output[timestamp_ms] = _bar(
                timestamp_ms, row[1], row[2], row[3], row[4], row[6]
            )
    return [output[key] for key in sorted(output)]


def fetch_crypto_candles(exchange: str, interval: str, date_str: str) -> list[dict]:
    """Load venue-specific BTC spot OHLCV for one UTC day."""
    selected = exchange.strip().upper()
    start_ms, end_ms = _utc_day_bounds(date_str)
    if selected == "BINANCE":
        return _fetch_binance(interval, start_ms, end_ms)
    if selected == "OKX":
        return _fetch_okx(interval, start_ms, end_ms)
    if selected == "KRAKEN":
        return _fetch_kraken(interval, start_ms, end_ms)
    raise ValueError("exchange must be BINANCE, OKX or KRAKEN")
