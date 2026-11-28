"""Special-session overrides must win over weekday/holiday closures."""
import json
from datetime import datetime


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 29, 18, 30, 0)


def test_configured_equity_special_session_opens_on_a_holiday_weekend(monkeypatch):
    import snapshot_engine

    monkeypatch.setattr(snapshot_engine, "datetime", FrozenDateTime)
    monkeypatch.setattr(snapshot_engine, "_is_trading_holiday", lambda: True)
    monkeypatch.setenv("NSE_SPECIAL_SESSIONS", json.dumps({
        "2026-11-29": {"open": "18:00", "close": "19:00"}
    }))

    assert snapshot_engine.market_open_for(((9, 15), (15, 30))) is True


def test_configured_special_session_is_closed_outside_its_short_window(monkeypatch):
    import snapshot_engine

    class BeforeSession(FrozenDateTime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 29, 17, 59, 0)

    monkeypatch.setattr(snapshot_engine, "datetime", BeforeSession)
    monkeypatch.setattr(snapshot_engine, "_is_trading_holiday", lambda: True)
    monkeypatch.setenv("NSE_SPECIAL_SESSIONS", json.dumps({
        "2026-11-29": {"open": "18:00", "close": "19:00"}
    }))

    assert snapshot_engine.market_open_for(((9, 15), (15, 30))) is False


def test_weekend_without_explicit_special_session_remains_closed(monkeypatch):
    import snapshot_engine

    monkeypatch.setattr(snapshot_engine, "datetime", FrozenDateTime)
    monkeypatch.setenv("NSE_SPECIAL_SESSIONS", "{}")

    assert snapshot_engine.market_open_for(((9, 15), (15, 30))) is False


def test_nse_equity_special_session_does_not_open_mcx(monkeypatch):
    import snapshot_engine

    monkeypatch.setattr(snapshot_engine, "datetime", FrozenDateTime)
    monkeypatch.setenv("NSE_SPECIAL_SESSIONS", json.dumps({
        "2026-11-29": {"open": "18:00", "close": "19:00"}
    }))

    assert snapshot_engine.market_open_for(((9, 0), (23, 30))) is False
