"""Tests for public BTC/USDT spot candle adapters."""
from datetime import datetime, timezone

import crypto_market_data as crypto


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, *, params, timeout):
        self.calls.append((url, params, timeout))
        return FakeResponse(self.payload)


def test_utc_day_bounds_are_a_full_utc_calendar_day():
    start, end = crypto._utc_day_bounds("2020-11-26")
    expected = int(datetime(2020, 11, 26, tzinfo=timezone.utc).timestamp() * 1000)
    assert start == expected
    assert end - start == 86_400_000


def test_binance_adapter_maps_spot_kline_and_uses_time_bounds():
    session = FakeSession([
        [1606348800000, "90000", "91000", "89500", "90500", "12.5",
         1606348859999, "1125000", 200, "6", "540000", "0"]
    ])
    start, end = crypto._utc_day_bounds("2020-11-26")

    bars = crypto._fetch_binance("1m", start, end, session=session)

    assert bars == [{
        "time": 1606348800000,
        "open": 90000.0,
        "high": 91000.0,
        "low": 89500.0,
        "close": 90500.0,
        "volume": 12.5,
    }]
    assert session.calls[0][1]["symbol"] == "BTCUSDT"
    assert session.calls[0][1]["startTime"] == start
    assert session.calls[0][1]["endTime"] == end - 1


def test_okx_adapter_maps_history_candles_and_keeps_utc_timestamp():
    ts = int(datetime(2020, 11, 26, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    session = FakeSession({
        "code": "0",
        "msg": "",
        "data": [[str(ts), "90000", "91000", "89500", "90500", "12.5",
                  "1125000", "1125000", "1"]],
    })
    start, end = crypto._utc_day_bounds("2020-11-26")

    bars = crypto._fetch_okx("1m", start, end, session=session)

    assert bars[0]["time"] == ts
    assert bars[0]["volume"] == 12.5
    assert session.calls[0][0] == crypto.OKX_HISTORY_CANDLES
    assert session.calls[0][1]["instId"] == "BTC-USDT"
    assert session.calls[0][1]["bar"] == "1m"
    assert session.calls[0][1]["limit"] == "100"


def test_exchange_and_interval_inputs_are_validated():
    try:
        crypto.fetch_crypto_candles("SOMEWHERE", "5m", "2020-11-26")
    except ValueError as exc:
        assert "BINANCE, OKX or KRAKEN" in str(exc)
    else:
        raise AssertionError("unsupported exchange should be rejected")

    start, end = crypto._utc_day_bounds("2020-11-26")
    try:
        crypto._fetch_binance("2m", start, end, session=FakeSession([]))
    except ValueError as exc:
        assert "Unsupported Binance interval" in str(exc)
    else:
        raise AssertionError("unsupported interval should be rejected")


def test_okx_hourly_intervals_use_documented_uppercase_bar_codes():
    ts = int(datetime(2020, 11, 26, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    session = FakeSession({"code": "0", "msg": "", "data": [
        [str(ts), "90000", "91000", "89500", "90500", "12.5", "1125000", "1125000", "1"],
    ]})
    start, end = crypto._utc_day_bounds("2020-11-26")

    bars = crypto._fetch_okx("2h", start, end, session=session)

    assert len(bars) == 1
    assert session.calls[0][1]["bar"] == "2H"

def test_kraken_adapter_maps_xbt_usd_ohlc_and_uses_supported_interval():
    session = FakeSession({
        "error": [],
        "result": {
            "XXBTZUSD": [[
                "1795651200", "90000", "91000", "89500", "90500",
                "90200", "12.5", 200
            ]],
            "last": "1795651200",
        },
    })
    start, end = crypto._utc_day_bounds("2026-11-26")

    bars = crypto._fetch_kraken("5m", start, end, session=session)

    assert bars == [{
        "time": 1795651200000,
        "open": 90000.0,
        "high": 91000.0,
        "low": 89500.0,
        "close": 90500.0,
        "volume": 12.5,
    }]
    assert session.calls[0][0] == crypto.KRAKEN_OHLC
    assert session.calls[0][1]["pair"] == "XBTUSD"
    assert session.calls[0][1]["interval"] == 5


def test_kraken_rejects_unsupported_intervals_and_exchange_errors():
    start, end = crypto._utc_day_bounds("2026-11-26")
    try:
        crypto._fetch_kraken("3m", start, end, session=FakeSession({}))
    except ValueError as exc:
        assert "Unsupported Kraken interval" in str(exc)
    else:
        raise AssertionError("unsupported Kraken interval should be rejected")

    session = FakeSession({"error": ["EQuery:Unknown asset pair"], "result": {}})
    try:
        crypto._fetch_kraken("1m", start, end, session=session)
    except RuntimeError as exc:
        assert "Unknown asset pair" in str(exc)
    else:
        raise AssertionError("Kraken API errors should be surfaced")

