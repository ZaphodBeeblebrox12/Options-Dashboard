from datetime import datetime, timezone

import alert_db
from chart_alerts import (
    ChartAlertEngine,
    create_chart_alert_rule,
    delete_chart_alert_rule,
    init_chart_alerts_db,
    list_chart_alert_history,
    list_chart_alert_rules,
    update_chart_alert_rule,
)


def setup_alert_db(monkeypatch, tmp_path):
    monkeypatch.setattr(alert_db, "ALERT_DB_PATH", str(tmp_path / "chart-alerts.db"))
    init_chart_alert_db = init_chart_alerts_db
    init_chart_alert_db()


def candle(symbol="NIFTY", minute="2026-12-02 09:15:00", close=100.0, volume=None):
    return {
        "symbol": symbol,
        "ts_minute": minute,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
        "tick_count": 4,
    }


def test_rule_crud_and_validation(monkeypatch, tmp_path):
    setup_alert_db(monkeypatch, tmp_path)
    rule = create_chart_alert_rule({
        "name": "NIFTY over 100",
        "symbol": "nifty",
        "exchange": "NSE",
        "metric": "close",
        "operator": "above",
        "threshold": 100,
        "cooldown_seconds": 60,
    })
    assert rule["symbol"] == "NIFTY"
    assert rule["enabled"] is True
    assert len(list_chart_alert_rules("NIFTY")) == 1

    updated = update_chart_alert_rule(rule["id"], {"enabled": False, "threshold": 105})
    assert updated["enabled"] is False
    assert updated["threshold"] == 105

    assert delete_chart_alert_rule(rule["id"]) is True
    assert list_chart_alert_rules("NIFTY") == []

    try:
        create_chart_alert_rule({
            "name": "Bad market",
            "symbol": "EURUSD",
            "exchange": "BIQUOTE",
            "metric": "close",
            "operator": "above",
            "threshold": 1.0,
        })
    except ValueError as error:
        assert "NSE, BSE and MCX" in str(error)
    else:
        raise AssertionError("unsupported exchange should be refused")


def test_server_rule_fires_and_persists_history(monkeypatch, tmp_path):
    setup_alert_db(monkeypatch, tmp_path)
    create_chart_alert_rule({
        "name": "NIFTY price crosses above 100",
        "symbol": "NIFTY",
        "exchange": "NSE",
        "metric": "close",
        "operator": "crosses_above",
        "threshold": 100,
        "cooldown_seconds": 60,
    })
    engine = ChartAlertEngine(lambda symbol, limit=250: [
        candle(minute="2026-12-02 09:14:00", close=99.0),
    ])

    assert engine.on_candle(candle(minute="2026-12-02 09:15:00", close=99.5)) == []
    fired = engine.on_candle(candle(minute="2026-12-02 09:16:00", close=100.5))
    assert len(fired) == 1
    assert fired[0]["actual_value"] == 100.5
    assert fired[0]["symbol"] == "NIFTY"

    events = list_chart_alert_history("NIFTY", after_id=0)
    assert len(events) == 1
    assert events[0]["rule_name"] == "NIFTY price crosses above 100"
    assert events[0]["metric"] == "close"


def test_cooldown_prevents_repeated_above_alerts(monkeypatch, tmp_path):
    setup_alert_db(monkeypatch, tmp_path)
    create_chart_alert_rule({
        "name": "NIFTY above 100",
        "symbol": "NIFTY",
        "exchange": "NSE",
        "metric": "close",
        "operator": "above",
        "threshold": 100,
        "cooldown_seconds": 3600,
    })
    engine = ChartAlertEngine(lambda symbol, limit=250: [])
    assert len(engine.on_candle(candle(minute="2026-12-02 09:15:00", close=101))) == 1
    assert engine.on_candle(candle(minute="2026-12-02 09:16:00", close=102)) == []
    assert len(list_chart_alert_history("NIFTY")) == 1


def test_sma20_metric_uses_last_twenty_committed_closes(monkeypatch, tmp_path):
    setup_alert_db(monkeypatch, tmp_path)
    create_chart_alert_rule({
        "name": "SMA above 100",
        "symbol": "NIFTY",
        "exchange": "NSE",
        "metric": "sma20",
        "operator": "above",
        "threshold": 100,
        "cooldown_seconds": 60,
    })
    history = [
        candle(minute="2026-12-02 09:%02d:00" % (15 + index), close=101.0)
        for index in range(19)
    ]
    engine = ChartAlertEngine(lambda symbol, limit=250: history)
    fired = engine.on_candle(candle(minute="2026-12-02 10:00:00", close=101.0))
    assert len(fired) == 1
    assert fired[0]["metric"] == "sma20"
    assert fired[0]["actual_value"] == 101.0
