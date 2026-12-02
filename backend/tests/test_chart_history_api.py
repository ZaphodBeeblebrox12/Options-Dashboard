"""Chart API regressions for date-scoped candles and expiry-scoped strikes."""
import asyncio
import sqlite3

import database
import main
from candle_builder import CandleBuilder


def _insert_candle(conn, symbol, ts_minute, price):
    conn.execute(
        "INSERT INTO candles_1m "
        "(symbol, ts_minute, open, high, low, close, volume, tick_count) "
        "VALUES (?, ?, ?, ?, ?, ?, NULL, 1)",
        (symbol, ts_minute, price, price, price, price),
    )


def test_load_1m_honours_exclusive_end_timestamp(tmp_path):
    db_path = tmp_path / "candles.sqlite3"
    builder = CandleBuilder(db_path=str(db_path))
    builder._init_db()

    conn = sqlite3.connect(db_path)
    try:
        _insert_candle(conn, "NIFTY", "2026-11-26 09:15:00", 25800)
        _insert_candle(conn, "NIFTY", "2026-11-26 15:29:00", 25850)
        _insert_candle(conn, "NIFTY", "2026-11-27 09:15:00", 25900)
        conn.commit()
    finally:
        conn.close()

    rows = builder.load_1m(
        "NIFTY",
        since_ts_minute="2026-11-26 00:00:00",
        until_ts_minute="2026-11-27 00:00:00",
    )

    assert [row["ts_minute"] for row in rows] == [
        "2026-11-26 09:15:00",
        "2026-11-26 15:29:00",
    ]


def test_scanner_candles_passes_selected_day_as_half_open_range(monkeypatch):
    captured = {}

    def fake_load_1m(symbol, **kwargs):
        captured["symbol"] = symbol
        captured.update(kwargs)
        return []

    monkeypatch.setattr(main.candle_builder, "load_1m", fake_load_1m)
    monkeypatch.setattr(main.app_settings, "get_instrument_kind", lambda symbol: "INDEX")

    response = asyncio.run(main.scanner_candles(
        symbol="NIFTY",
        tf="15m",
        date="2026-11-26",
    ))

    assert captured == {
        "symbol": "NIFTY",
        "since_ts_minute": "2026-11-26 00:00:00",
        "until_ts_minute": "2026-11-27 00:00:00",
    }
    assert response["candles"] == []


def _insert_snapshot(conn, timestamp, expiry, strike, index="NIFTY"):
    cursor = conn.execute(
        "INSERT INTO snapshots (timestamp, index_name, expiry) VALUES (?, ?, ?)",
        (timestamp, index, expiry),
    )
    snapshot_id = cursor.lastrowid
    conn.execute(
        "INSERT INTO option_snapshots (snapshot_id, index_name, strike, option_type) "
        "VALUES (?, ?, ?, 'CE')",
        (snapshot_id, index, strike),
    )


def test_chart_strikes_are_filtered_by_expiry_and_legacy_unknown(tmp_path, monkeypatch):
    db_path = tmp_path / "chart-api.sqlite3"
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()

    with database.get_db() as conn:
        _insert_snapshot(conn, "2026-11-26 09:15:00", "26NOV2026", 26000)
        _insert_snapshot(conn, "2026-11-26 09:15:30", "03DEC2026", 26100)
        _insert_snapshot(conn, "2026-11-26 09:16:00", None, 26200)
        _insert_snapshot(conn, "2026-11-26 09:16:30", "26NOV2026", 26050)
        # Same expiry and strike on another date must not leak into this day.
        _insert_snapshot(conn, "2026-11-27 09:15:00", "26NOV2026", 26300)
        conn.commit()

    selected = asyncio.run(main.get_chart_option_strikes(
        index="NIFTY", expiry="26NOV2026", date_str="2026-11-26"
    ))
    legacy = asyncio.run(main.get_chart_option_strikes(
        index="NIFTY", expiry="UNKNOWN", date_str="2026-11-26"
    ))

    assert selected["strikes"] == [26000, 26050]
    assert selected["expiry_known"] is True
    assert legacy["strikes"] == [26200]
    assert legacy["expiry_known"] is False

def test_wall_history_includes_spot_for_every_snapshot_and_carries_forward_walls(
    tmp_path, monkeypatch
):
    """Spot stays aligned to every snapshot, even when no wall is eligible."""
    db_path = tmp_path / "wall-history.sqlite3"
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()

    eligible_volume = max(2, main.MIN_ELIGIBLE_VOLUME)
    with database.get_db() as conn:
        snapshots = [
            ("2026-12-02 09:15:00", 26000, [(26200, "CE", 120000), (25800, "PE", 115000)]),
            ("2026-12-02 09:15:30", 26050, []),
            ("2026-12-02 09:16:00", 26100, [(26300, "CE", 130000), (25750, "PE", 125000)]),
        ]
        for timestamp, spot, walls in snapshots:
            cursor = conn.execute(
                "INSERT INTO snapshots (timestamp, index_name, spot) VALUES (?, 'NIFTY', ?)",
                (timestamp, spot),
            )
            snapshot_id = cursor.lastrowid
            for strike, side, oi in walls:
                conn.execute(
                    """
                    INSERT INTO option_snapshots
                        (snapshot_id, index_name, strike, option_type, oi, volume)
                    VALUES (?, 'NIFTY', ?, ?, ?, ?)
                    """,
                    (snapshot_id, strike, side, oi, eligible_volume),
                )
        conn.commit()

    payload = main._load_wall_history_payload("2026-12-02", "NIFTY")

    assert [point["spot"] for point in payload["points"]] == [26000.0, 26050.0, 26100.0]
    # No eligible contracts at 09:15:30: retain the last known wall levels.
    assert payload["points"][1]["ce_wall"] == 26200
    assert payload["points"][1]["pe_wall"] == 25800
    assert payload["points"][2]["ce_wall"] == 26300
    assert payload["points"][2]["pe_wall"] == 25750
    assert {(event["side"], event["from_strike"], event["to_strike"]) for event in payload["events"]} == {
        ("CE", 26200, 26300),
        ("PE", 25800, 25750),
    }

