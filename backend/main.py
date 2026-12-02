"""FastAPI backend for NIFTY/SENSEX + Tier-2 stocks Option Chain Replay Dashboard + Alert System v2.2.

v3.1 startup patch (see README.md in this package):
- Phased startup: Tier-1 (NIFTY/SENSEX) snapshot timers + broadcasts start as
  soon as the critical adapter path returns; stock initialization continues on
  a background thread. Idempotent, lock-guarded timer registry + catch-up pass
  closes the race between background seeding and hook wiring.
- Startup banner now reads the settings DB instrument list (the old banner
  showed the stale .env TIER2_STOCKS value).
- New GET /api/readiness — per-instrument lifecycle observability.
- v3.13: startup banner + /api/market-status now report "NSE holiday today"
  on trading-calendar holidays (via snapshot_engine._is_trading_holiday).
"""
import os

# ── Load .env BEFORE any project imports ─────────────────────
# streamer_integration parses TIER2_STOCKS at import time; if dotenv
# runs after the imports, the stocks list is silently empty.
from dotenv import load_dotenv

env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(env_path):
    load_dotenv(env_path, override=True)
    print(f"[ENV] Loaded: {env_path}")
else:
    print(f"[ENV] Warning: {env_path} not found. Create it from .env.example")
    print("[ENV] The server will start with historical replay only (live streaming unavailable).")

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, date, timedelta, time as dt_time, timezone
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from database import init_db, get_db
from models import CurrentState, TimestampList
from snapshot_engine import SnapshotEngine, is_market_open, market_open_for, _special_session_hours, market_time_ist
from streamer_integration import streamer_adapter, ANGEL_ONE_AVAILABLE, STREAMING_INDICES, TIER1_INDICES, TIER2_STOCKS
from candle_builder import candle_builder
from chart_alerts import (
    ChartAlertEngine, init_chart_alerts_db, list_chart_alert_rules,
    create_chart_alert_rule, update_chart_alert_rule, delete_chart_alert_rule,
    list_chart_alert_history,
)
from wall_scanner import wall_scanner
import app_settings
import app_perf
from calculations import set_risk_free_rate
from volume_policy import MIN_ELIGIBLE_VOLUME
from websocket_manager import manager
import faulthandler

# ── Alert System Imports ──────────────────────────────────────
from alert_db import init_alert_db
from alert_engine import alert_engine
from wall_watch import wall_watch_manager, calculate_wall_strikes
from alert_models import (
    AlertSettings, AlertHistoryResponse, BacktestRequest, BacktestResponse,
    AlertStatus, AlertTriggerPayload, NotificationChannel,
)
from telegram_notifier import send_telegram_alert, test_telegram_connection, resolve_telegram_destination
from sound_manager import (
    get_all_sounds, get_sound_base64, save_uploaded_sound, remove_custom_sound,
    BUILT_IN_SOUNDS,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)

# Console-noise reduction: the uvicorn ACCESS logger only emits per-request
# "GET /api/... 200 OK" lines (the frontend polling flood). Silencing it does
# NOT affect application logging — Greeks feed, alerts, WebSocket, startup/
# shutdown, warnings and errors all flow through other loggers and stay at
# INFO. (Belt-and-braces for launches that bypass the __main__ block below.)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

snapshot_engine = SnapshotEngine()
chart_alert_engine = ChartAlertEngine(candle_builder.load_1m)
alert_broadcast_queue: asyncio.Queue = asyncio.Queue()
_main_loop: asyncio.AbstractEventLoop | None = None

# In-memory queue for alert firings to broadcast via WebSocket
alert_broadcast_queue: asyncio.Queue = asyncio.Queue()

# Reference to the main event loop for thread-safe scheduling from DB writer thread
_main_loop: asyncio.AbstractEventLoop | None = None


def log_startup_status():
    now = datetime.now()
    market_open = is_market_open()
    day_name = now.strftime("%A")
    time_str = now.strftime("%H:%M:%S IST")

    print("=" * 60)
    print(f"  Multi-Instrument Option Chain Replay Dashboard")
    print(f"  Alert System v2.2 + Tier-2 Stocks (Subscription Manager v3.0)")
    print("=" * 60)
    print(f"  Local Time: {day_name}, {time_str}")
    print(f"  Market Status: {'OPEN' if market_open else 'CLOSED'}")
    if not market_open:
        if now.weekday() > 4:
            print("  Reason: Weekend (markets closed Sat-Sun)")
        else:
            from snapshot_engine import _is_trading_holiday
            if _is_trading_holiday():
                print("  Reason: NSE holiday today (per trading calendar)")
            else:
                print("  Reason: Outside trading hours (09:15-15:30 IST)")
    print(f"  SmartApi: {'✓ INSTALLED' if ANGEL_ONE_AVAILABLE else '✗ NOT INSTALLED'}")
    print(f"  Tier 1: {', '.join(TIER1_INDICES)}")
    # v3.1 FIX: the old banner read streamer_adapter.configured_stocks (still
    # the env-parsed value at this point) and labelled it "Tier 2 stocks",
    # which contradicted the settings DB. The authoritative instrument list
    # and its per-instrument tiers come from app_settings.
    _all = app_settings.get_stocks()
    _tiers = app_settings.get_all().get("instrument_tiers", {})
    print(f"  Configured instruments ({len(_all)}): "
          f"{', '.join(_all) if _all else '(none — add via Settings > Instruments)'}")
    if _tiers:
        _by_tier: dict = {}
        for _s in _all:
            _by_tier.setdefault(_tiers.get(_s, 3), []).append(_s)
        for _t in sorted(_by_tier):
            print(f"    tier {_t}: {len(_by_tier[_t])} instrument(s)")
    print("=" * 60)


# ─────────────────────────────────────────────────────────────
# FREEZE FORENSICS (v3.12)
# ─────────────────────────────────────────────────────────────
# 2026-09-22 production incident (RECURRING, machine awake, user active):
# ALL pipeline output stopped mid-print (every instrument + DB writer)
# and self-recovered ~8 minutes later. Sleep ruled out via Event Viewer;
# console blockage ruled out (occurs while user is active). This recorder
# writes a LIVENESS LINE to backend/backend_liveness.log every 30s
# (file, not console - immune to whatever stalls the console), sampling:
#   - NIFTY/SENSEX WS message counts   (are ticks still flowing?)
#   - snapshot queue depth + analytics in-flight   (is capture alive?)
#   - broadcast-loop age               (is the event loop alive?)
#   - NIFTY snapshot age               (the trigger)
# If NIFTY snapshots go stale >90s during market hours it dumps EVERY
# thread's stack to backend/freeze_dump.txt - and keeps logging liveness
# THROUGH the freeze, so afterwards we can see exactly which subsystem
# died and which kept running. Rotated at 5 MB.
_watchdog_stop = threading.Event()
_LIVENESS_PATH = os.path.join(os.path.dirname(__file__), "backend_liveness.log")


def _liveness_sample():
    """Collect one liveness sample. Never raises."""
    now = time.time()
    parts = []
    for idx in ("NIFTY", "SENSEX"):
        try:
            s = streamer_adapter.streamers.get(idx)
            mc = getattr(s.data_store, "msg_count", None) if s else None
            parts.append(f"{idx.lower()}_msgs={mc if mc is not None else '?'}")
        except Exception:
            parts.append(f"{idx.lower()}_msgs=?")
    try:
        parts.append(f"snapq={snapshot_engine.snapshot_queue.qsize()}")
    except Exception:
        parts.append("snapq=?")
    try:
        parts.append(f"inflight={getattr(snapshot_engine, '_analytics_inflight', '?')}"
                     f"/dropped={getattr(snapshot_engine, '_analytics_dropped', '?')}")
    except Exception:
        parts.append("inflight=?")
    try:
        b_age = now - _BROADCAST_LAST if _BROADCAST_LAST else -1
        parts.append(f"bcast_age={b_age:.0f}s")
    except Exception:
        parts.append("bcast_age=?")
    ts = snapshot_engine.latest_timestamps.get("NIFTY")
    snap_age = -1
    if ts:
        try:
            snap_age = (datetime.now() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except Exception:
            snap_age = -1
    parts.append(f"nify_snap_age={snap_age:.0f}s")
    return snap_age, " ".join(parts)


def _liveness_write(line):
    try:
        if os.path.exists(_LIVENESS_PATH) and os.path.getsize(_LIVENESS_PATH) > 5 * 1024 * 1024:
            os.replace(_LIVENESS_PATH, _LIVENESS_PATH + ".old")
        with open(_LIVENESS_PATH, "a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _freeze_watchdog():
    _dumped = False
    while not _watchdog_stop.is_set():
        _watchdog_stop.wait(30)
        try:
            snap_age, sample = _liveness_sample()
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _liveness_write(f"{stamp} {sample}")
            if not is_market_open():
                _dumped = False
                continue
            if snap_age > 90:
                _liveness_write(f"{stamp} *** STALL DETECTED (nify_snap_age={snap_age:.0f}s) "
                                f"- dumping all thread stacks to freeze_dump.txt ***")
                try:
                    with open(os.path.join(os.path.dirname(__file__), "freeze_dump.txt"), "a") as fh:
                        fh.write(f"\n===== FREEZE {datetime.now().isoformat()} "
                                 f"(NIFTY snapshot age {snap_age:.0f}s) =====\n")
                        faulthandler.dump_traceback(file=fh)
                except Exception as e:
                    logging.error(f"[FreezeWatchdog] dump failed: {e}")
                if not _dumped:
                    logging.error(f"[FreezeWatchdog] NIFTY snapshot stale {snap_age:.0f}s — "
                                  f"stack dump written to freeze_dump.txt")
                    _dumped = True
            else:
                _dumped = False
        except Exception as e:
            logging.error(f"[FreezeWatchdog] error: {e}")



def _broadcast_chart_candle(candle: dict) -> None:
    """Publish persisted one-minute cash candles to chart clients.

    CandleBuilder calls subscribers on its dedicated writer thread only after
    the DB batch has been committed. Hand off to FastAPI's event loop; never
    perform websocket I/O on the broker tick or SQLite writer thread.
    """
    loop = _main_loop
    if loop is None or not loop.is_running():
        return
    payload = {"type": "chart_candle", "data": dict(candle)}
    try:
        asyncio.run_coroutine_threadsafe(manager.broadcast(payload), loop)
    except RuntimeError:
        logging.debug("[Charts] event loop unavailable; skipped candle broadcast")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    init_db()   # tables/schema only — never builds indexes (v3.11)
    # Startup-safe perf-index bookkeeping: existence check only (microseconds).
    # A MISSING index never blocks startup; run backend/build_perf_index.py
    # before market hours to build it once. The endpoint is correct either way.
    try:
        from database import perf_index_exists
        _pi = "present" if perf_index_exists() else "MISSING — run build_perf_index.py before market hours (endpoint remains correct, just slower)"
        print(f"[DB] perf index idx_option_snapshots_strike_snap: {_pi}")
    except Exception as _e:
        print(f"[DB] perf index check skipped: {_e}")
    init_alert_db()
    init_chart_alerts_db()
    app_settings.init_settings()
    set_risk_free_rate(app_settings.get_risk_free_rate())
    candle_builder.start()   # 1m CASH candles: own sweeper+writer threads
    log_startup_status()
    _watchdog_thread = threading.Thread(target=_freeze_watchdog, daemon=True,
                                        name="freeze-watchdog")
    _watchdog_thread.start()

    def _streamer_name(s) -> str:
        # InstrumentStreamer uses .symbol; AngelOneIndexStreamer uses .index_name
        return getattr(s, "symbol", None) or getattr(s, "index_name", "UNKNOWN")

    # v3.1: idempotent, thread-safe timer registry. _start_timer may be called
    # from (a) the lifespan catch-up pass, (b) the adapter's on_stock_added
    # hook (fires on the background init thread), and (c) on_tier_changed.
    # The lock + set guarantee exactly-once timer startup regardless of which
    # thread wins the race between background seeding and hook wiring.
    _timers_started: set = set()
    _timers_lock = threading.Lock()

    def _start_timer(s):
        """Tier 1/2(/4) get 30s analytics snapshots; Tier 3 scanners skip the
        snapshot pipeline entirely (their own lightweight loop + triggers).
        Idempotent per instrument — safe to call from any thread."""
        name = _streamer_name(s)
        with _timers_lock:
            if name in _timers_started:
                return
            _timers_started.add(name)
        if getattr(s, "tier", 2) == 3:
            print(f"[Startup] {name}: Tier 3 scanner — no snapshot timer")
            return
        snapshot_engine.start_snapshot_timer(
            s.data_store, s.spot_poller, index_name=name,
            contract_multiplier=lambda: s.contract_multiplier,
            expiry_datetime=lambda: s.expiry_datetime,
            expiry_key=lambda: getattr(s, "expiry_str", None),
            market_hours=lambda: getattr(s, "market_hours", None),
            analytics_fn=getattr(s, "compute_snapshot_analytics", None),
            # T1/T2(/T4) snapshot → alert engine integration: evaluate the
            # completed snapshot through the existing engine + dispatch path.
            on_snapshot=lambda snap, inst=name: _evaluate_snapshot_alerts(snap, inst),
        )

    def _register_scanner_streamer(sym, s):
        """Wall-scanner provider per streamer (spec sections 16/18/30)."""
        kind = getattr(s, "kind", "INDEX")
        tier = getattr(s, "tier", 1)
        def get_data():
            return s.data_store.get_data()
        if hasattr(s, "index_name"):      # AngelOneIndexStreamer
            def get_strikes():
                return sorted({int(v["strike"]) for v in s.token_map.values()})
        else:                              # InstrumentStreamer
            def get_strikes():
                return list(s.strikes)
        def get_spot():
            return s.spot_poller.get_spot()
        def get_neggex():
            a = getattr(s, "_analytics_cache", None)
            if not a:
                return None
            best = None; bestv = 0.0
            for stk, d in (a.get("strikes_data") or {}).items():
                g = (d.get("CE", {}).get("gex") or 0) + (d.get("PE", {}).get("gex") or 0)
                if g < bestv:
                    bestv, best = g, stk
            return best
        wall_scanner.register(sym, kind, tier, get_data, get_strikes,
                              get_spot, get_neggex)

    def _dispatch_scanner_alert(meta):
        """Route scanner alerts through the EXISTING channel infrastructure.
        meta["channels_fired"] was set by wall_scanner from the shared rule
        config (registered as AlertRuleType.WALL_REVERSAL). Sound and Telegram
        reuse the exact same paths as Rule 1 / Rule 2 alerts."""
        if _main_loop is None or not _main_loop.is_running():
            return
        channels = meta.get("channels_fired", ["toast"])

        # Sound — existing SoundManager path
        if "sound" in channels:
            try:
                from sound_manager import get_sound_base64
                cfg = alert_engine.get_settings()
                rule_cfg = next((r for r in cfg.get("rules", [])
                                 if r.get("rule_type") == "wall_reversal"), {})
                sound_id = rule_cfg.get("custom_sound_id") or rule_cfg.get("sound_choice", "alert")
                data = get_sound_base64(sound_id)
                if data:
                    asyncio.run_coroutine_threadsafe(
                        manager.broadcast({"type": "alert_sound", "base64": data}),
                        _main_loop)
            except Exception as e:
                logging.error(f"[Scanner] sound dispatch: {e}")

        # Telegram — existing notifier (shared + Tier-4 destination resolution)
        if "telegram" in channels:
            try:
                tg = resolve_telegram_destination(alert_engine.get_settings(),
                                                  meta.get("instrument_tier"))
                if tg.get("enabled"):
                    asyncio.run_coroutine_threadsafe(
                        asyncio.to_thread(send_telegram_alert,
                                          tg.get("bot_token", ""), tg.get("chat_id", ""), meta),
                        _main_loop)
                else:
                    # Silent-failure guard: the channel was requested but every
                    # destination is disabled/unconfigured.
                    logging.warning(
                        "[Scanner] telegram channel requested but destination disabled "
                        "or unconfigured (symbol=%s tier=%s)",
                        meta.get("index_name"), meta.get("instrument_tier"))
            except Exception as e:
                logging.error(f"[Scanner] telegram dispatch: {e}")

        # Toast — existing alert broadcast queue
        asyncio.run_coroutine_threadsafe(
            alert_broadcast_queue.put(meta), _main_loop)

    # ── CRITICAL PHASE: Tier 1 only (returns in seconds, not minutes) ──
    try:
        streamer_adapter.start()
        wall_scanner.on_alert = _dispatch_scanner_alert
        candle_builder.subscribe_1m(wall_scanner.on_1m_close)
        candle_builder.subscribe_1m(_broadcast_chart_candle)
        candle_builder.subscribe_1m(_evaluate_chart_alerts_on_candle)
        wall_scanner.start()
        for index_name in list(streamer_adapter.streamers.keys()):
            streamer = streamer_adapter.get_streamer(index_name)
            if streamer:
                try:
                    _start_timer(streamer)
                    _register_scanner_streamer(index_name, streamer)
                except Exception as e:
                    # one streamer's timer failure must never suppress the hooks
                    print(f"[Startup] Snapshot timer failed for {index_name}: {e}")

        # Live add/remove/tier hooks (Settings > Instruments, no restart)
        def _on_stock_added(s):
            _start_timer(s)
            try:
                _register_scanner_streamer(_streamer_name(s), s)
            except Exception as e:
                print(f"[Startup] Scanner registration failed: {e}")

        def _on_stock_removed(symbol):
            with _timers_lock:
                _timers_started.discard(symbol)
            snapshot_engine.stop_snapshot_timer(symbol)

        def _on_tier_changed(s):
            if getattr(s, "tier", 2) == 3:
                with _timers_lock:
                    _timers_started.discard(_streamer_name(s))
                snapshot_engine.stop_snapshot_timer(_streamer_name(s))
            else:
                _start_timer(s)

        streamer_adapter.on_stock_added = _on_stock_added
        streamer_adapter.on_stock_removed = _on_stock_removed
        streamer_adapter.on_scanner_alerts = lambda fired: _dispatch_fired_alerts(fired)
        streamer_adapter.on_tier_changed = _on_tier_changed

        # RACE CLOSURE (verified): the adapter's background thread may have
        # seeded some or all stocks BEFORE the hooks above were assigned, and
        # seeded stocks do not fire on_stock_added. Run the same idempotent
        # path over whatever exists — _timers_started makes this exactly-once
        # no matter which side won the race.
        with streamer_adapter._stocks_lock:
            _seeded = list(streamer_adapter.stock_streamers.values())
        for s in _seeded:
            _on_stock_added(s)
        # Fix 2: release the adapter's background thread so it can reconcile
        # any stock seeded after the catch-up snapshot above (bounded wait).
        streamer_adapter._hooks_ready.set()
    except Exception as e:
        print(f"[Startup] Streamer error: {e}")

    # Tier 4 Angel Greeks feed + Part 1 validation sampler (isolated; sampler
    # off unless VALIDATION_ENABLE=1). Both stop with the lifespan below.
    from greeks_feed import greeks_feed_manager
    if streamer_adapter.mode == "real" and getattr(streamer_adapter, "auth_manager", None):
        greeks_feed_manager.configure(streamer_adapter.auth_manager)
        greeks_feed_manager.start()
    from greeks_validation import validation_sampler
    validation_sampler.configure(streamer_adapter)
    if validation_sampler.enabled:
        validation_sampler.start()

    broadcast_task = asyncio.create_task(broadcast_loop())
    alert_broadcast_task = asyncio.create_task(alert_broadcast_loop())
    wall_watch_task = asyncio.create_task(wall_watch_loop())
    print(f"[FastAPI] Server ready at http://localhost:8000")
    print(f"[FastAPI] Mode: {streamer_adapter.mode.upper()}")
    if streamer_adapter.mode == "unavailable":
        print("[FastAPI] WARNING: Live streaming unavailable.")
        print("[FastAPI] Historical replay from DB is still available.")
    yield

    # Orderly shutdown: async broadcast tasks -> snapshot workers -> WS
    # reconnect loops & sockets (manager.stop) -> streamer threads -> logout.
    print("[FastAPI] Shutdown initiated — stopping broadcast tasks...")
    broadcast_task.cancel()
    alert_broadcast_task.cancel()
    wall_watch_task.cancel()
    try:
        await asyncio.gather(
            broadcast_task, alert_broadcast_task, wall_watch_task,
            return_exceptions=True,
        )
    except Exception:
        pass
    print("[FastAPI] Stopping snapshot engine (timers + DB writer)...")
    snapshot_engine.stop()
    print("[FastAPI] Stopping wall scanner + candle builder (flush + drain)...")
    wall_scanner.stop()
    candle_builder.stop()
    print("[FastAPI] Stopping Tier 4 feed + validation sampler...")
    for _m in ("greeks_feed", "greeks_validation"):
        try:
            _mod = __import__(_m)
            getattr(_mod, "greeks_feed_manager" if _m == "greeks_feed" else "validation_sampler").stop()
        except Exception:
            pass
    print("[FastAPI] Stopping streamer adapter (sockets, threads, logout)...")
    streamer_adapter.stop()
    _watchdog_stop.set()
    print("[FastAPI] Server shutting down")


app = FastAPI(
    title="Multi-Index Option Chain Replay Dashboard",
    description="Live intraday options forensic dashboard with replay capability + Alert System v2.2 + Tier-2 stocks",
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────────────────────
# Alert Evaluation Hook (called by snapshot engine)
# ─────────────────────────────────────────────────────────────

def _dispatch_fired_alerts(fired) -> None:
    """Shared dispatch for fired alerts — the snapshot pipeline AND Tier 3
    scanner triggers both land here.

    Routing is tier-aware: Tier-4 alerts use their dedicated Telegram
    destination when configured (falling back to the shared one). Toast/sound
    delivery is decided frontend-side from channels_fired, which the engine
    computes per tier — a Telegram-only Tier-4 alert arrives with toast/sound
    already filtered out, so it can never produce a normal notification."""
    for alert in fired:
        settings = alert_engine.get_settings()

        if NotificationChannel.TELEGRAM.value in [c.value for c in alert.channels_fired]:
            telegram_cfg = resolve_telegram_destination(settings, alert.instrument_tier)
            if telegram_cfg.get("enabled", False) and _main_loop is not None and _main_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    asyncio.to_thread(
                        send_telegram_alert,
                        telegram_cfg.get("bot_token", ""),
                        telegram_cfg.get("chat_id", ""),
                        alert.model_dump(),
                    ),
                    _main_loop,
                )

        if _main_loop is not None and _main_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                alert_broadcast_queue.put(alert.model_dump()),
                _main_loop,
            )


def _evaluate_chart_alerts_on_candle(candle: dict) -> None:
    """Evaluate persistent server chart rules after a 1m candle commits."""
    try:
        for alert in chart_alert_engine.on_candle(candle):
            logging.info(
                "[ChartAlerts] %s %s %s %s %.4f",
                alert.get("symbol"), alert.get("metric"),
                alert.get("operator"), alert.get("name"),
                alert.get("actual_value", 0),
            )
    except Exception as exc:
        logging.exception("[ChartAlerts] Candle evaluation failed: %s", exc)


def _evaluate_snapshot_alerts(snapshot: dict, index_name: str) -> None:
    """THE live alert-evaluation entry point for snapshot-driven instruments
    (Tier 1/2, and Tier 4 subject to its existing profile gate).

    One pass per successfully captured snapshot: the existing engine evaluates
    with live rule state (armed/disarmed, cooldown, rearm debounce, tier
    resolution from the app-settings registry — all unchanged), and any fired
    alerts go through the SAME _dispatch_fired_alerts path the Tier-3 scanner
    uses (Telegram tier-aware routing + alert broadcast queue). No second
    engine, dispatcher, or state machine. Tier-3 scanners evaluate from their
    own trigger path and never come through here."""
    try:
        fired = alert_engine.evaluate_rules(snapshot, index_name)
    except Exception as e:
        logging.error(f"[Alerts] Snapshot evaluation failed for {index_name}: {e}")
        fired = []

    if fired:
        _dispatch_fired_alerts(fired)


async def alert_broadcast_loop():
    while True:
        try:
            alert = await alert_broadcast_queue.get()
            await manager.broadcast({
                "type": "alert",
                "data": alert,
            })
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"[AlertBroadcast] Error: {e}")


async def wall_watch_loop():
    """Evaluate explicitly armed wall watches against the live broker state.

    The normal analytics snapshot path runs every 30s and excludes Tier 3.
    Manual watches need a faster, tier-independent path so a visible OI-wall
    migration is not missed between snapshots and every eligible instrument
    can actually fire its user-armed watch.
    """
    while True:
        try:
            await asyncio.sleep(5)
            if streamer_adapter.mode != "real":
                continue

            armed_symbols = await asyncio.to_thread(wall_watch_manager.get_armed_symbols)
            if not armed_symbols:
                continue

            with streamer_adapter._stocks_lock:
                available = set(streamer_adapter.streamers.keys())

            for symbol in armed_symbols:
                if symbol not in available:
                    continue
                try:
                    state = await asyncio.to_thread(
                        streamer_adapter.get_current_state,
                        symbol,
                    )
                    data = (state or {}).get("data") or {}
                    if not isinstance(data, dict) or data.get("error"):
                        continue
                    if data.get("market_open") is False or not data.get("options"):
                        continue

                    fired = await asyncio.to_thread(
                        wall_watch_manager.evaluate_snapshot,
                        data,
                        symbol,
                    )
                    if fired:
                        _dispatch_fired_alerts(fired)
                except Exception as e:
                    logging.error(f"[WallWatch] Live evaluation failed for {symbol}: {e}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"[WallWatch] Live loop error: {e}")


# ─────────────────────────────────────────────────────────────
# Broadcast Loop
# ─────────────────────────────────────────────────────────────

# Per-instrument last-broadcast times for the non-Tier-1 throttle. This MUST be
# per instrument: a single shared timestamp lets the FIRST non-Tier-1 instrument
# consume the 30s slot and starves every other one (with N stocks, each would
# broadcast only once per N×30s). Tier 1 is exempt from the throttle entirely
# and keeps its 5s cadence.
_last_throttled_broadcast = {}
# v3.12 FORENSICS: last time the broadcast loop completed a pass.
# Written by broadcast_loop, read by the freeze watchdog. Lets the
# liveness log distinguish "snapshots froze but WS/broadcast lived"
# from a full process freeze.
_BROADCAST_LAST = 0.0
TIER2_BROADCAST_INTERVAL = 30.0   # non-Tier-1 instruments refresh at 30s cadence; Tier 1 stays at 5s


async def broadcast_loop():
    """Broadcast live data to all connected clients.
    Tier 1 (indices): every 5 seconds.
    Tier 2/3/4:       every 30 seconds PER INSTRUMENT — their analytics run on
    the 30s cadence, so faster broadcasting would only re-send cached state."""
    while True:
        try:
            await asyncio.sleep(5)
            global _BROADCAST_LAST
            _BROADCAST_LAST = time.time()
            if streamer_adapter.mode != "real":
                continue
            if manager.active_connections:
                now = time.time()
                # Snapshot the key view once — the background init thread may
                # mutate adapter.streamers concurrently.
                with streamer_adapter._stocks_lock:
                    names = list(streamer_adapter.streamers.keys())
                for index_name in names:
                    streamer = streamer_adapter.streamers.get(index_name)
                    if not streamer:
                        continue
                    # Tier classification. InstrumentStreamer carries .tier; the Tier-1
                    # index streamers don't define it, and NIFTY/SENSEX are always
                    # Tier 1 — so the getattr default must be 1. (A default of 2
                    # silently throttled the indices into the Tier-2 bucket and
                    # broke the intended 5s Tier-1 cadence.)
                    is_tier1 = getattr(streamer, "tier", 1) == 1
                    if not is_tier1:
                        last = _last_throttled_broadcast.get(index_name, 0.0)
                        if now - last < TIER2_BROADCAST_INTERVAL:
                            continue
                    _bt0 = time.perf_counter()
                    state = await asyncio.to_thread(
                        streamer_adapter.get_current_state,
                        index_name
                    )
                    app_perf.record_broadcast(index_name, time.perf_counter() - _bt0)
                    if state.get("data", {}).get("error"):
                        continue
                    await manager.broadcast(state)
                    if not is_tier1:
                        _last_throttled_broadcast[index_name] = now
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"[Broadcast] Error: {e}")


# ─────────────────────────────────────────────────────────────
# REST API Endpoints (existing + alert)
# ─────────────────────────────────────────────────────────────

@app.get("/api/current")
async def get_current_state(index: str = Query(default="NIFTY", description="Instrument name: NIFTY, SENSEX, or a Tier-2 stock symbol")):
    latest = snapshot_engine.get_latest_snapshot(index)
    if latest:
        return CurrentState(**latest, is_live=True)

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM snapshots WHERE index_name = ? ORDER BY timestamp DESC LIMIT 1",
            (index,)
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail=f"No snapshots available for {index}")

        options = conn.execute(
            """SELECT strike, option_type, oi, oi_change, oi_change_pct, volume,
                      volume_valid, source_age_sec, ltp,
                      iv, delta, gamma, theta, vega, gex
               FROM option_snapshots WHERE snapshot_id = ?
               ORDER BY strike, option_type""",
            (row["id"],)
        ).fetchall()

        snapshot = dict(row)
        snapshot["options"] = [dict(opt) for opt in options]
        return CurrentState(**snapshot, is_live=False)


@app.get("/api/instruments")
async def get_instruments():
    """Searchable dropdown source: fixed Tier-1 indices + all configured
    instruments (any kind, any tier)."""
    with streamer_adapter._stocks_lock:
        configured = list(streamer_adapter.configured_stocks or TIER2_STOCKS)
    stocks_running = [s for s in configured if s in streamer_adapter.streamers]
    instruments = [{
        "name": s,
        "kind": app_settings.get_instrument_kind(s).lower(),
        "tier": app_settings.get_instrument_tier(s),
    } for s in configured]
    return {
        "tier1": [{"name": n, "tier": 1, "kind": "index"} for n in TIER1_INDICES],
        "stocks": [{"name": n, "tier": 2, "kind": "stock"} for n in configured],
        "instruments": instruments,
        "stocks_running": stocks_running,
        "ws": streamer_adapter.manager.stats() if streamer_adapter.manager else None,
    }


@app.get("/api/readiness")
async def api_readiness():
    """Per-instrument lifecycle observability (v3.1).

    Answers 'when did each instrument become usable': active_at (subscription
    registered), msg_count (ticks flowing), last_snapshot_at (first/last
    snapshot captured), plus WS slot stats. Read-only, cheap, no locks held
    across awaits (dict snapshot taken under the adapter lock)."""
    with streamer_adapter._stocks_lock:
        names = list(streamer_adapter.streamers.keys())
    instruments: dict = {}
    for name in names:
        s = streamer_adapter.streamers.get(name)
        if not s:
            continue
        try:
            instruments[name] = {
                **streamer_adapter.readiness.get(name, {}),
                "msg_count": getattr(s.data_store, "msg_count", 0),
                "last_snapshot_at": snapshot_engine.latest_timestamps.get(name),
                "tier": getattr(s, "tier", 1),
            }
        except Exception:
            pass
    return {
        "market_open": is_market_open(),
        "mode": streamer_adapter.mode,
        "ws": streamer_adapter.manager.stats() if streamer_adapter.manager else None,
        "instruments": instruments,
    }


# ─────────────────────────────────────────────────────────────
# SETTINGS API (v3.1)
# ─────────────────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    """App settings: stocks, risk-free rate, window half-width, alerts arm."""
    return app_settings.get_all()


@app.put("/api/settings")
async def put_settings(body: dict):
    allowed = {}
    for k in ("risk_free_rate", "window_half_width", "alerts_armed",
              "alert_scope", "snapshot_interval_seconds", "alert_rearm_seconds",
              "tier4_greeks_enabled"):
        if k in body:
            allowed[k] = body[k]
    if "tier3_window_half_width" in body:
        # clamp: scanner window must stay a sane, narrow band
        try:
            allowed["tier3_window_half_width"] = max(2, min(20, int(body["tier3_window_half_width"])))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="tier3_window_half_width must be an integer")
    updated = app_settings.update(allowed)
    if "risk_free_rate" in allowed:
        set_risk_free_rate(float(updated["risk_free_rate"]))
    if "window_half_width" in allowed or "tier3_window_half_width" in allowed:
        # rebuild_window picks the per-tier width at build time (tier 3 uses
        # the scanner width, tier 2 the full-analytics width)
        streamer_adapter.rebuild_all_windows()
    return updated


@app.get("/api/stocks")
async def list_stocks():
    """Per-stock live status for Settings > Stocks."""
    return {"stocks": streamer_adapter.stocks_status()}


@app.post("/api/stocks")
async def add_stock(body: dict):
    symbol = (body.get("symbol") or "").strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    kind = (body.get("kind") or "").strip().upper() or None
    result = await asyncio.to_thread(streamer_adapter.add_stock, symbol, kind=kind)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "failed to add stock"))
    return result


@app.delete("/api/stocks/{symbol}")
async def remove_stock(symbol: str):
    result = await asyncio.to_thread(streamer_adapter.remove_stock, symbol)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "not found"))
    return result


@app.post("/api/stocks/{symbol}/pause")
async def pause_stock(symbol: str):
    result = await asyncio.to_thread(streamer_adapter.pause_stock, symbol)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "not found"))
    return result


@app.post("/api/stocks/{symbol}/resume")
async def resume_stock(symbol: str):
    result = await asyncio.to_thread(streamer_adapter.resume_stock, symbol)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "not found"))
    return result


@app.get("/api/stocks/search")
async def search_stocks(q: str = Query(default="")):
    """Typeahead source for the Add-stock bar (searches scrip master OPTSTK names)."""
    from scrip_master import scrip_master
    try:
        matches = scrip_master.search_stock_names(q)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"matches": matches}


@app.get("/api/instruments/search")
async def search_instruments(q: str = Query(default="")):
    """Kind-aware typeahead: [{symbol, kind}] across INDEX / STOCK / COMMODITY."""
    from scrip_master import scrip_master
    try:
        matches = scrip_master.search_instruments(q)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"matches": matches}


@app.post("/api/instruments")
async def add_instrument(body: dict):
    """Add an instrument of any kind. Kind auto-detected when omitted.
    New instruments default to Tier 2 — promote via /api/instruments/{sym}/tier."""
    symbol = (body.get("symbol") or "").strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    kind = (body.get("kind") or "").strip().upper() or None
    tier = body.get("tier", 2)
    result = await asyncio.to_thread(streamer_adapter.add_instrument, symbol, kind=kind, tier=tier)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "failed to add instrument"))
    return result


@app.post("/api/instruments/{symbol}/tier")
async def set_instrument_tier(symbol: str, body: dict):
    """Promote (tier=1) or demote (tier=2) a tracked instrument."""
    tier = body.get("tier", 2)
    result = await asyncio.to_thread(streamer_adapter.set_instrument_tier, symbol, tier)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "not found"))
    return result


@app.get("/api/ws/usage")
async def ws_usage():
    """WebSocket slot stats + per-instrument token usage (Settings > Connections)."""
    if not streamer_adapter.manager:
        return {"ws": None, "usage_by_instrument": {}}
    return {
        "ws": streamer_adapter.manager.stats(),
        "usage_by_instrument": streamer_adapter.manager.usage_by_instrument(),
    }


@app.get("/api/app-health")
async def app_health():
    """Application-specific performance — Settings > Connections > App health.

    Answers 'can I add more Tier-2 stocks?' with real pipeline timings:
    analytics / broadcast / snapshot cycle durations (avg + p95), freshness,
    and DB write queue depth. Status: Healthy / Warning / Degraded / Idle.
    """
    from snapshot_engine import is_market_open as _market_open

    perf = app_perf.snapshot()
    interval = app_settings.get_snapshot_interval()
    stocks_tracked = len(streamer_adapter.stock_streamers)
    queue_depth = snapshot_engine.snapshot_queue.qsize()
    market_open = _market_open()

    def grade(p95_ms, ok_ms, warn_ms):
        if p95_ms is None:
            return "idle"
        return "ok" if p95_ms < ok_ms else ("warning" if p95_ms < warn_ms else "degraded")

    # Underlying feed staleness (worst across all streamers) — catches a
    # stalled index/underlying token while option ticks keep flowing.
    ages = []
    with streamer_adapter._stocks_lock:
        streamer_items = list(streamer_adapter.streamers.items())
    for name, s in streamer_items:
        try:
            a = s.spot_poller.spot_age_sec()
            if a is not None:
                ages.append((a, name))
        except Exception:
            pass
    max_age = max(ages)[0] if ages else None
    if not market_open or max_age is None:
        g_underlying = "idle"
    else:
        g_underlying = "ok" if max_age <= 120 else ("warning" if max_age <= 300 else "degraded")

    g_analytics = grade(perf["analytics_tier2"]["p95_ms"], 500, 2000)
    g_broadcast = grade(perf["broadcast_tier2"]["p95_ms"], 1000, 3000)
    g_queue = "ok" if queue_depth == 0 else ("warning" if queue_depth <= 3 else "degraded")

    # Freshness: newest snapshot among instruments that actually produce
    # snapshots (Tier 3 scanners skip the snapshot pipeline). The old filter
    # matched tier==2 only, so a fleet of Tier-4 instruments — or even just
    # the Tier-1 indices with no Tier-2 stocks — reported a false "Degraded".
    SNAPSHOT_TIERS = (1, 2, 4)
    last_snap = max(
        (ts for name, ts in perf["last"]["snapshot"].items()
         if app_settings.get_instrument_tier(name) in SNAPSHOT_TIERS),
        default=None,
    )
    age = (time.time() - last_snap) if last_snap else None
    if not market_open:
        g_fresh = "idle"
    elif age is None:
        g_fresh = "idle"   # no snapshot-producing instruments configured — not an error
    else:
        g_fresh = "ok" if age <= 2 * interval else ("warning" if age <= 4 * interval else "degraded")

    if stocks_tracked == 0:
        overall = "idle"
    else:
        order = {"idle": 0, "ok": 1, "warning": 2, "degraded": 3}
        overall = max([g_analytics, g_broadcast, g_queue, g_fresh], key=lambda g: order[g])

    try:
        from greeks_feed import greeks_feed_manager
        greeks_health = greeks_feed_manager.health()
    except Exception:
        greeks_health = None

    return {
        "overall": overall,
        "grades": {"analytics": g_analytics, "broadcast": g_broadcast,
                   "queue": g_queue, "freshness": g_fresh, "underlying": g_underlying},
        "greeks": greeks_health,
        "max_spot_age_sec": max_age,
        "oldest_feed": (max(ages)[1] if ages else None),
        "stocks_tracked": stocks_tracked,
        "queue_depth": queue_depth,
        "snapshot_interval": interval,
        "market_open": market_open,
        "last_snapshot_at": last_snap,
        "last_snapshot_age_sec": round(age) if age is not None else None,
        # legacy aliases — the existing ConnectionsTab reads these names
        "last_tier2_snapshot_at": last_snap,
        "last_tier2_snapshot_age_sec": round(age) if age is not None else None,
        **perf,
    }


# ── Intraday CE / PE OI-wall movement history ─────────────────────────
# Wall changes are derived from persisted option-chain snapshots. The
# timestamp is the first saved snapshot in which a new dominant OI strike
# appears; it is not an exchange tick timestamp between snapshot writes.
_WALL_HISTORY_CACHE: dict = {}
_WALL_HISTORY_CACHE_TTL = 10.0


def _load_wall_history_payload(date_str: str, index_name: str) -> dict:
    """Return intraday spot prices alongside actionable CE and PE OI walls.

    Spot is sourced from the same persisted snapshot as the option-chain OI,
    so every plotted price is time-aligned with the corresponding wall scan.
    Snapshots are retained even when one side has no volume-eligible contract;
    the last known wall is carried forward until a new eligible wall appears.
    """
    with get_db() as conn:
        rows = conn.execute(
            """
            WITH session_snapshots AS (
                SELECT id, timestamp, spot
                FROM snapshots
                WHERE index_name = ?
                  AND date(timestamp) = ?
            ),
            ranked_walls AS (
                SELECT
                    s.id AS snapshot_id,
                    o.option_type AS side,
                    o.strike AS strike,
                    COALESCE(o.oi, 0) AS oi,
                    ROW_NUMBER() OVER (
                        PARTITION BY s.id, o.option_type
                        ORDER BY COALESCE(o.oi, 0) DESC, o.strike ASC
                    ) AS wall_rank
                FROM session_snapshots AS s
                JOIN option_snapshots AS o
                  ON o.snapshot_id = s.id
                 AND o.index_name = ?
                WHERE o.option_type IN ('CE', 'PE')
                  AND COALESCE(o.volume, 0) >= ?
            )
            SELECT
                s.timestamp,
                s.spot,
                rw.side,
                rw.strike,
                rw.oi
            FROM session_snapshots AS s
            LEFT JOIN ranked_walls AS rw
              ON rw.snapshot_id = s.id
             AND rw.wall_rank = 1
            ORDER BY s.timestamp ASC, rw.side ASC
            """,
            (index_name, date_str, index_name, MIN_ELIGIBLE_VOLUME),
        ).fetchall()

    by_timestamp: dict = {}
    for row in rows:
        timestamp = str(row["timestamp"])
        point = by_timestamp.setdefault(timestamp, {
            "timestamp": timestamp,
            "spot": None,
            "ce_wall": None,
            "ce_oi": None,
            "pe_wall": None,
            "pe_oi": None,
        })
        if row["spot"] is not None:
            point["spot"] = float(row["spot"])
        if row["side"] not in ("CE", "PE") or row["strike"] is None:
            continue
        prefix = "ce" if row["side"] == "CE" else "pe"
        strike = float(row["strike"])
        point[f"{prefix}_wall"] = int(strike) if strike.is_integer() else strike
        point[f"{prefix}_oi"] = int(row["oi"] or 0)

    points = [by_timestamp[key] for key in sorted(by_timestamp)]
    events = []
    previous = {"CE": None, "PE": None}

    # Carry the latest known wall through snapshots where that side temporarily
    # has no eligible contract. This keeps the level continuous and lets the
    # replay summary use the latest underlying spot without losing wall context.
    for point in points:
        for side, prefix in (("CE", "ce"), ("PE", "pe")):
            strike = point[f"{prefix}_wall"]
            oi = point[f"{prefix}_oi"]
            prior = previous[side]
            if strike is None:
                if prior is not None:
                    point[f"{prefix}_wall"] = prior["strike"]
                    point[f"{prefix}_oi"] = prior["oi"]
                continue
            if prior is not None and prior["strike"] != strike:
                events.append({
                    "side": side,
                    "timestamp": point["timestamp"],
                    "from_strike": prior["strike"],
                    "to_strike": strike,
                    "from_oi": prior["oi"],
                    "to_oi": oi,
                })
            previous[side] = {"strike": strike, "oi": oi}

    return {
        "date": date_str,
        "index_name": index_name,
        "points": points,
        "events": events,
    }

@app.get("/api/wall-history")
async def get_wall_history(
    date_str: str = Query(..., alias="date"),
    index: str = Query(default="NIFTY", description="Instrument name"),
):
    """Intraday wall levels and their first-recorded transition timestamps."""
    index_name = index.strip().upper()
    key = (date_str, index_name)
    now = time.monotonic()
    cached = _WALL_HISTORY_CACHE.get(key)
    if cached and now - cached[0] < _WALL_HISTORY_CACHE_TTL:
        return cached[1]

    payload = await asyncio.to_thread(_load_wall_history_payload, date_str, index_name)
    if len(_WALL_HISTORY_CACHE) > 64:
        _WALL_HISTORY_CACHE.clear()
    _WALL_HISTORY_CACHE[key] = (time.monotonic(), payload)
    return payload


@app.get("/api/snapshots")
async def get_snapshots(
    date_str: str = Query(..., alias="date"),
    index: str = Query(default="NIFTY", description="Instrument name")
):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT timestamp FROM snapshots WHERE date(timestamp) = ? AND index_name = ? ORDER BY timestamp",
            (date_str, index)
        ).fetchall()

    timestamps = [row["timestamp"] for row in rows]
    return TimestampList(date=date_str, index_name=index, timestamps=timestamps)


@app.get("/api/snapshot/{timestamp}")
async def get_snapshot_by_timestamp(
    timestamp: str,
    index: str = Query(default="NIFTY", description="Instrument name")
):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM snapshots WHERE timestamp = ? AND index_name = ?",
            (timestamp, index)
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Snapshot not found")

        options = conn.execute(
            """SELECT strike, option_type, oi, oi_change, oi_change_pct, volume,
                      volume_valid, source_age_sec, ltp,
                      iv, delta, gamma, theta, vega, gex
               FROM option_snapshots WHERE snapshot_id = ?
               ORDER BY strike, option_type""",
            (row["id"],)
        ).fetchall()

        snapshot = dict(row)
        snapshot["options"] = [dict(opt) for opt in options]
        return snapshot


# ── v3.11 PERF: strike-history hot cache ──────────────────────────────
# During market hours the desktop StrikeChart and mobile strike sheet poll
# GET /api/history/{strike} every 30s for the SELECTED strike. A 5s TTL
# cache collapses those repeats (and re-clicks on the same strike) without
# ever serving data older than one poll tick. Keyed by (index, strike, date);
# bounded; cleared wholesale past 500 entries (strike picks churn fast).
_STRIKE_HISTORY_CACHE: dict = {}
_STRIKE_HISTORY_CACHE_TTL = 5.0


@app.get("/api/history/{strike}")
async def get_strike_history(
    strike: int,
    date_str: str = Query(default=None, alias="date"),
    index: str = Query(default="NIFTY", description="Instrument name")
):
    """Per-strike intraday timeseries (OI / LTP / Gamma charts).

    v3.11 PERF REWRITE — the previous plan drove the join from snapshot_id
    and therefore index-scanned EVERY option row of EVERY snapshot for the
    day (~380 snapshots x 300-800 rows = 150k-300k rows) to keep 2 rows per
    snapshot. During market hours that fought the per-instrument snapshot
    writers (commits every 30s x 38 instruments) and, because the handler is
    async, the whole FastAPI event loop stalled with it — which is why the
    charts crawled at 10:00 and were merely slow at 18:00.

    Replacement (two-step, index-driven):
      1) snapshot ids for (index, day) via idx_snapshots_index — ~380 rows.
      2) ONE lookup: strike = ? AND snapshot_id IN (ids) against the new
         composite idx_option_snapshots_strike_snap (strike, snapshot_id) —
         one B-tree seek per snapshot -> ~2 rows per snapshot (~760 total),
         regardless of how large the DB or the day has grown.
    Also moved to asyncio.to_thread so a slow read can never block the loop.
    Ordering: snapshot ids are AUTOINCREMENT and inserted in timestamp
    order, so ORDER BY snapshot_id == ORDER BY timestamp for one instrument.
    """
    if not date_str:
        date_str = date.today().isoformat()

    cache_key = (index, strike, date_str)
    now_mono = time.monotonic()
    hit = _STRIKE_HISTORY_CACHE.get(cache_key)
    if hit is not None and now_mono - hit[0] < _STRIKE_HISTORY_CACHE_TTL:
        return {"strike": strike, "index_name": index, "timeseries": hit[1]}

    def _query():
        with get_db() as conn:
            next_day = (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            # Step 1: the day's snapshot ids for this instrument.
            snap_rows = conn.execute(
                "SELECT id, timestamp FROM snapshots "
                "WHERE index_name = ? AND timestamp >= ? AND timestamp < ? "
                "ORDER BY id",
                (index, f"{date_str} 00:00:00", f"{next_day} 00:00:00"),
            ).fetchall()
            if not snap_rows:
                return []
            ids = [r["id"] for r in snap_rows]
            ts_by_id = {r["id"]: r["timestamp"] for r in snap_rows}
            # Step 2: only this strike's rows, one index seek per snapshot.
            marks = ",".join("?" * len(ids))
            rows = conn.execute(
                f"SELECT o.snapshot_id, o.option_type, o.oi, o.oi_change, "
                f"o.oi_change_pct, o.volume, o.volume_valid, o.source_age_sec, "
                f"o.ltp, o.iv, o.delta, o.gamma, "
                f"o.theta, o.vega, o.gex "
                f"FROM option_snapshots o "
                f"WHERE o.strike = ? AND o.snapshot_id IN ({marks}) "
                f"ORDER BY o.snapshot_id, o.option_type",
                (strike, *ids),
            ).fetchall()
            return [
                {
                    "timestamp": ts_by_id[r["snapshot_id"]],
                    "option_type": r["option_type"],
                    "oi": r["oi"], "oi_change": r["oi_change"],
                    "oi_change_pct": r["oi_change_pct"], "volume": r["volume"],
                    "volume_valid": bool(r["volume_valid"]),
                    "source_age_sec": r["source_age_sec"],
                    "ltp": r["ltp"], "iv": r["iv"], "delta": r["delta"],
                    "gamma": r["gamma"], "theta": r["theta"], "vega": r["vega"],
                    "gex": r["gex"],
                }
                for r in rows
            ]

    timeseries = await asyncio.to_thread(_query)
    if len(_STRIKE_HISTORY_CACHE) >= 500:
        _STRIKE_HISTORY_CACHE.clear()
    _STRIKE_HISTORY_CACHE[cache_key] = (now_mono, timeseries)
    return {"strike": strike, "index_name": index, "timeseries": timeseries}


@app.get("/api/chart/crypto/candles")
async def get_chart_crypto_candles(
    exchange: str = Query(..., description="BINANCE or OKX"),
    interval: str = Query(default="5m"),
    date_str: str = Query(default=None, alias="date"),
):
    """Public BTC/USDT spot OHLCV for a UTC calendar day.

    Historical candles are fetched from the selected exchange REST API.
    Live candles are subscribed to separately by the chart's browser feed.
    Neither provider requires credentials for these public market-data calls.
    """
    from crypto_market_data import fetch_crypto_candles

    selected_exchange = exchange.strip().upper()
    if selected_exchange not in ("BINANCE", "OKX"):
        raise HTTPException(status_code=422, detail="exchange must be BINANCE or OKX")
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        selected_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="date must use YYYY-MM-DD")
    if selected_date > datetime.now(timezone.utc).date():
        raise HTTPException(status_code=422, detail="date cannot be in the future")
    try:
        candles = await asyncio.to_thread(
            fetch_crypto_candles, selected_exchange, interval, date_str
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        logging.warning("[CryptoData] %s %s %s failed: %s",
                        selected_exchange, interval, date_str, exc)
        raise HTTPException(status_code=502, detail="Exchange market-data request failed")
    return {
        "exchange": selected_exchange,
        "symbol": "BTC/USDT",
        "interval": interval,
        "date": date_str,
        "timezone": "UTC",
        "candles": candles,
    }


@app.get("/api/chart/options/expiries")
async def get_chart_option_expiries(
    index: str = Query(default="NIFTY", description="Instrument name"),
    date_str: str = Query(default=None, alias="date"),
):
    """Expiries actually persisted for one index/session.

    Legacy snapshots written before the expiry migration remain NULL and are
    returned separately as unknown. No expiry is inferred from today's master.
    """
    index_name = index.strip().upper()
    if index_name not in ("NIFTY", "SENSEX"):
        raise HTTPException(status_code=422, detail="index must be NIFTY or SENSEX")
    if not date_str:
        date_str = date.today().isoformat()
    try:
        day_start = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="date must use YYYY-MM-DD")
    next_day = (day_start + timedelta(days=1)).strftime("%Y-%m-%d")

    def _query():
        with get_db() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
            if "expiry" not in columns:
                return [], 0, True
            rows = conn.execute(
                "SELECT expiry, COUNT(*) AS snapshot_count FROM snapshots "
                "WHERE index_name = ? AND timestamp >= ? AND timestamp < ? "
                "GROUP BY expiry ORDER BY expiry",
                (index_name, date_str + " 00:00:00", next_day + " 00:00:00"),
            ).fetchall()
        expiries = [row["expiry"] for row in rows if row["expiry"]]
        unknown_count = sum(row["snapshot_count"] for row in rows if row["expiry"] is None)
        return expiries, unknown_count, False

    expiries, unknown_count, migration_missing = await asyncio.to_thread(_query)
    return {
        "index_name": index_name,
        "date": date_str,
        "expiries": expiries,
        "unknown_snapshot_count": unknown_count,
        "migration_missing": migration_missing,
    }


@app.get("/api/chart/options/strikes")
async def get_chart_option_strikes(
    index: str = Query(default="NIFTY", description="Underlying index"),
    expiry: str = Query(..., description="Exact expiry key, or UNKNOWN for legacy rows"),
    date_str: str = Query(default=None, alias="date"),
):
    """Return strikes observed for one index, date and exact persisted expiry.

    Unlike /api/strikes, this does not choose one latest snapshot that may
    belong to a different expiry after a rollover.
    """
    index_name = index.strip().upper()
    selected_expiry = expiry.strip().upper()
    if index_name not in ("NIFTY", "SENSEX"):
        raise HTTPException(status_code=422, detail="index must be NIFTY or SENSEX")
    if not selected_expiry:
        raise HTTPException(status_code=422, detail="expiry is required")
    if not date_str:
        date_str = date.today().isoformat()
    try:
        day_start = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="date must use YYYY-MM-DD")
    next_day = (day_start + timedelta(days=1)).strftime("%Y-%m-%d")
    expiry_is_unknown = selected_expiry in ("UNKNOWN", "LEGACY")

    def _query():
        with get_db() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
            if "expiry" not in columns:
                return [], True
            expiry_predicate = "s.expiry IS NULL" if expiry_is_unknown else "s.expiry = ?"
            params = [
                index_name, index_name,
                date_str + " 00:00:00", next_day + " 00:00:00",
            ]
            if not expiry_is_unknown:
                params.append(selected_expiry)
            rows = conn.execute(
                "SELECT DISTINCT o.strike FROM option_snapshots AS o "
                "JOIN snapshots AS s ON s.id = o.snapshot_id "
                "WHERE s.index_name = ? AND o.index_name = ? "
                "AND s.timestamp >= ? AND s.timestamp < ? AND "
                + expiry_predicate + " ORDER BY o.strike",
                tuple(params),
            ).fetchall()
        return [int(row["strike"]) for row in rows], False

    strikes, migration_missing = await asyncio.to_thread(_query)
    return {
        "index_name": index_name,
        "date": date_str,
        "expiry": None if expiry_is_unknown else selected_expiry,
        "expiry_known": not expiry_is_unknown and not migration_missing,
        "migration_missing": migration_missing,
        "strikes": strikes,
    }


@app.get("/api/chart/options/chain")
async def get_chart_option_chain(
    index: str = Query(default="NIFTY"),
    expiry: str = Query(...),
    date_str: str = Query(default=None, alias="date"),
):
    """Latest saved option-chain analytics for one selected date and expiry.

    Returns only the selected session's most recent parent snapshot and its
    child option rows. It is read-only and does not recalculate broker Greeks.
    """
    index_name = index.strip().upper()
    selected_expiry = expiry.strip().upper()
    if index_name not in ("NIFTY", "SENSEX"):
        raise HTTPException(status_code=422, detail="index must be NIFTY or SENSEX")
    if not selected_expiry:
        raise HTTPException(status_code=422, detail="expiry is required")
    if not date_str:
        date_str = date.today().isoformat()
    try:
        selected_day = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="date must use YYYY-MM-DD")
    next_day = (selected_day + timedelta(days=1)).strftime("%Y-%m-%d")
    is_unknown = selected_expiry in ("UNKNOWN", "LEGACY")

    def _query():
        with get_db() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
            if "expiry" not in columns:
                return None, [], True
            predicate = "expiry IS NULL" if is_unknown else "expiry = ?"
            params = [index_name, date_str + " 00:00:00", next_day + " 00:00:00"]
            if not is_unknown:
                params.append(selected_expiry)
            snapshot = conn.execute(
                "SELECT id, timestamp, spot, expiry, net_gex, max_gex_strike, "
                "max_pain, gamma_flip FROM snapshots WHERE index_name = ? "
                "AND timestamp >= ? AND timestamp < ? AND " + predicate +
                " ORDER BY timestamp DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            if not snapshot:
                return None, [], False
            rows = conn.execute(
                "SELECT strike, option_type, oi, oi_change, oi_change_pct, volume, "
                "volume_valid, source_age_sec, ltp, iv, delta, gamma, theta, vega, gex "
                "FROM option_snapshots WHERE snapshot_id = ? ORDER BY strike, option_type",
                (snapshot["id"],),
            ).fetchall()
        return dict(snapshot), [dict(row) for row in rows], False

    snapshot, rows, migration_missing = await asyncio.to_thread(_query)
    if migration_missing:
        return {
            "index_name": index_name, "date": date_str, "expiry": None,
            "asof": None, "spot": None, "strikes": [],
            "analytics": {}, "quality": {"migration_missing": True},
        }
    if not snapshot:
        return {
            "index_name": index_name, "date": date_str,
            "expiry": None if is_unknown else selected_expiry,
            "asof": None, "spot": None, "strikes": [],
            "analytics": {}, "quality": {"empty": True},
        }

    by_strike = {}
    for row in rows:
        strike = int(row["strike"])
        bucket = by_strike.setdefault(strike, {"strike": strike, "CE": None, "PE": None})
        side = row["option_type"].upper()
        if side in ("CE", "PE"):
            bucket[side] = {
                key: row.get(key) for key in (
                    "oi", "oi_change", "oi_change_pct", "volume", "volume_valid",
                    "source_age_sec", "ltp", "iv", "delta", "gamma", "theta", "vega", "gex"
                )
            }
    strikes = [by_strike[key] for key in sorted(by_strike)]
    calls = [(row["strike"], (row["CE"] or {}).get("oi") or 0) for row in strikes]
    puts = [(row["strike"], (row["PE"] or {}).get("oi") or 0) for row in strikes]
    call_wall = max(calls, key=lambda item: item[1])[0] if calls and max(calls, key=lambda item: item[1])[1] else None
    put_wall = max(puts, key=lambda item: item[1])[0] if puts and max(puts, key=lambda item: item[1])[1] else None

    # Max-pain is calculated from the chain's observed open interest, using
    # the standard expiry settlement payout proxy; if the backend snapshot
    # already stored max_pain, prefer that audited value.
    computed_max_pain = None
    if strikes:
        payout_by_strike = []
        for settlement in (item["strike"] for item in strikes):
            payout = sum(oi * max(settlement - strike, 0) for strike, oi in calls)
            payout += sum(oi * max(strike - settlement, 0) for strike, oi in puts)
            payout_by_strike.append((payout, settlement))
        computed_max_pain = min(payout_by_strike)[1] if payout_by_strike else None

    analytics = {
        "call_wall": call_wall,
        "put_wall": put_wall,
        "max_pain": snapshot.get("max_pain") or computed_max_pain,
        "gamma_flip": snapshot.get("gamma_flip"),
        "max_gex_strike": snapshot.get("max_gex_strike"),
        "net_gex": snapshot.get("net_gex"),
        "max_pain_source": "snapshot" if snapshot.get("max_pain") is not None else (
            "open_interest_estimate" if computed_max_pain is not None else None
        ),
    }
    return {
        "index_name": index_name,
        "date": date_str,
        "expiry": snapshot.get("expiry"),
        "expiry_known": snapshot.get("expiry") is not None,
        "asof": snapshot["timestamp"],
        "spot": snapshot.get("spot"),
        "strikes": strikes,
        "analytics": analytics,
        "quality": {
            "snapshot_rows": len(strikes),
            "missing_ce_pairs": sum(1 for row in strikes if row["CE"] is None),
            "missing_pe_pairs": sum(1 for row in strikes if row["PE"] is None),
            "legacy_expiry": is_unknown,
        },
    }


@app.get("/api/chart/options/history")
async def get_chart_option_history(
    index: str = Query(default="NIFTY", description="Underlying index"),
    expiry: str = Query(..., description="Exact expiry key, or UNKNOWN for legacy rows"),
    strike: int = Query(..., ge=1),
    option_type: str = Query(..., description="CE or PE"),
    date_str: str = Query(default=None, alias="date"),
):
    """Read-only, expiry-aware option history for TradeThesis Charts.

    Two-step lookup: first find the day's snapshot IDs for the exact index and
    expiry, then load only the selected strike/side. Old rows with expiry NULL
    are accessible only through expiry=UNKNOWN and are never merged with a
    dated contract series.
    """
    index_name = index.strip().upper()
    side = option_type.strip().upper()
    selected_expiry = expiry.strip().upper()
    if index_name not in ("NIFTY", "SENSEX"):
        raise HTTPException(status_code=422, detail="index must be NIFTY or SENSEX")
    if side not in ("CE", "PE"):
        raise HTTPException(status_code=422, detail="option_type must be CE or PE")
    if not selected_expiry:
        raise HTTPException(status_code=422, detail="expiry is required")
    if not date_str:
        date_str = date.today().isoformat()
    try:
        day_start = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="date must use YYYY-MM-DD")
    next_day = (day_start + timedelta(days=1)).strftime("%Y-%m-%d")
    expiry_is_unknown = selected_expiry in ("UNKNOWN", "LEGACY")

    def _query():
        with get_db() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
            if "expiry" not in columns:
                return [], True, 0
            expiry_predicate = "expiry IS NULL" if expiry_is_unknown else "expiry = ?"
            params = [index_name, date_str + " 00:00:00", next_day + " 00:00:00"]
            if not expiry_is_unknown:
                params.append(selected_expiry)
            snapshot_rows = conn.execute(
                "SELECT id, timestamp, spot, expiry FROM snapshots "
                "WHERE index_name = ? AND timestamp >= ? AND timestamp < ? AND "
                + expiry_predicate + " ORDER BY id",
                tuple(params),
            ).fetchall()
            if not snapshot_rows:
                return [], False, 0

            unknown_snapshot_count = len(snapshot_rows) if expiry_is_unknown else 0
            snapshot_by_id = {row["id"]: row for row in snapshot_rows}
            snapshot_ids = list(snapshot_by_id)
            marks = ",".join("?" for _ in snapshot_ids)
            option_rows = conn.execute(
                "SELECT snapshot_id, oi, oi_change, oi_change_pct, volume, volume_valid, "
                "source_age_sec, ltp, iv, delta, gamma, theta, vega, gex "
                "FROM option_snapshots WHERE strike = ? AND option_type = ? "
                "AND snapshot_id IN (" + marks + ") ORDER BY snapshot_id",
                (strike, side, *snapshot_ids),
            ).fetchall()

        points = []
        for row in option_rows:
            parent = snapshot_by_id[row["snapshot_id"]]
            points.append({
                "timestamp": parent["timestamp"],
                "expiry": parent["expiry"],
                "expiry_known": parent["expiry"] is not None,
                "spot": parent["spot"],
                "option_type": side,
                "oi": row["oi"],
                "oi_change": row["oi_change"],
                "oi_change_pct": row["oi_change_pct"],
                "volume": row["volume"],
                "volume_valid": bool(row["volume_valid"]),
                "source_age_sec": row["source_age_sec"],
                "ltp": row["ltp"],
                "iv": row["iv"],
                "delta": row["delta"],
                "gamma": row["gamma"],
                "theta": row["theta"],
                "vega": row["vega"],
                "gex": row["gex"],
            })
        return points, False, unknown_snapshot_count

    points, migration_missing, unknown_snapshot_count = await asyncio.to_thread(_query)
    exchange = "NFO" if index_name == "NIFTY" else "BFO"
    resolved_expiry = None if expiry_is_unknown else selected_expiry
    times = []
    for point in points:
        try:
            times.append(datetime.strptime(point["timestamp"], "%Y-%m-%d %H:%M:%S"))
        except (TypeError, ValueError):
            continue
    gaps_detected = any((right - left).total_seconds() > 90 for left, right in zip(times, times[1:]))

    return {
        "instrument": {
            "exchange": exchange,
            "underlying": index_name,
            "expiry": resolved_expiry,
            "expiry_known": not expiry_is_unknown and not migration_missing,
            "strike": strike,
            "option_type": side,
        },
        "sampling": {
            "source": "option_chain_snapshots",
            "expected_seconds": 30,
            "bar_semantics": "sampled_observations",
        },
        "points": points,
        "quality": {
            "migration_missing": migration_missing,
            "missing_expiry_rows": unknown_snapshot_count if expiry_is_unknown else 0,
            "gaps_detected": gaps_detected,
            "last_timestamp": points[-1]["timestamp"] if points else None,
        },
    }


@app.get("/api/gex-history")
async def get_gex_history(
    date_str: str = Query(default=None, alias="date"),
    index: str = Query(default="NIFTY", description="Instrument name")
):
    if not date_str:
        date_str = date.today().isoformat()

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                s.timestamp AS timestamp,
                COALESCE(SUM(COALESCE(o.gex, 0)), 0) AS net_gex
            FROM snapshots AS s
            LEFT JOIN option_snapshots AS o
              ON o.snapshot_id = s.id
             AND o.index_name = s.index_name
             AND COALESCE(o.volume, 0) >= ?
            WHERE date(s.timestamp) = ?
              AND s.index_name = ?
            GROUP BY s.id, s.timestamp
            ORDER BY s.timestamp
            """,
            (MIN_ELIGIBLE_VOLUME, date_str, index)
        ).fetchall()

    timeseries = [{"timestamp": row["timestamp"], "net_gex": row["net_gex"]} for row in rows]
    return {"index_name": index, "timeseries": timeseries}


@app.get("/api/gex-by-strike")
async def get_gex_by_strike(
    timestamp: str,
    index: str = Query(default="NIFTY", description="Instrument name")
):
    with get_db() as conn:
        snapshot = conn.execute(
            "SELECT id FROM snapshots WHERE timestamp = ? AND index_name = ?",
            (timestamp, index)
        ).fetchone()

        if not snapshot:
            raise HTTPException(status_code=404, detail="Snapshot not found")

        rows = conn.execute("""
            SELECT strike, option_type, gex
            FROM option_snapshots
            WHERE snapshot_id = ?
              AND COALESCE(volume, 0) >= ?
            ORDER BY strike
        """, (snapshot["id"], MIN_ELIGIBLE_VOLUME)).fetchall()

    gex_data = {}
    for row in rows:
        s = row["strike"]
        if s not in gex_data:
            gex_data[s] = {"ce_gex": 0, "pe_gex": 0, "net_gex": 0}
        gex_val = row["gex"] or 0
        if row["option_type"] == "CE":
            gex_data[s]["ce_gex"] = gex_val
        else:
            gex_data[s]["pe_gex"] = gex_val
        gex_data[s]["net_gex"] = gex_data[s]["ce_gex"] + gex_data[s]["pe_gex"]

    result = [{"strike": k, **v} for k, v in sorted(gex_data.items())]
    return result


@app.get("/api/available-dates")
async def get_available_dates(index: str = Query(default="NIFTY", description="Instrument name")):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT date(timestamp) as dt FROM snapshots WHERE index_name = ? ORDER BY dt DESC",
            (index,)
        ).fetchall()

    return {"index_name": index, "dates": [row["dt"] for row in rows]}


@app.get("/api/strikes")
async def get_strikes(
    timestamp: str = Query(default=None),
    index: str = Query(default="NIFTY", description="Instrument name")
):
    with get_db() as conn:
        if timestamp:
            snapshot = conn.execute(
                "SELECT id FROM snapshots WHERE timestamp = ? AND index_name = ?",
                (timestamp, index)
            ).fetchone()
            if not snapshot:
                raise HTTPException(status_code=404, detail="Snapshot not found")
            snapshot_id = snapshot["id"]
        else:
            row = conn.execute(
                "SELECT id FROM snapshots WHERE index_name = ? ORDER BY timestamp DESC LIMIT 1",
                (index,)
            ).fetchone()
            if not row:
                return {"strikes": []}
            snapshot_id = row["id"]

        rows = conn.execute(
            "SELECT DISTINCT strike FROM option_snapshots WHERE snapshot_id = ? ORDER BY strike",
            (snapshot_id,)
        ).fetchall()

    return {"strikes": [row["strike"] for row in rows]}


# ── v3.15: futures-OI buildup classification (Long/Short Buildup cards) ──

def _classify_buildup(px_chg: float, oi_chg: float) -> str:
    if px_chg >= 0 and oi_chg >= 0:
        return "LONG BUILDUP"
    if px_chg >= 0:
        return "SHORT COVERING"
    if oi_chg >= 0:
        return "SHORT BUILDUP"
    return "LONG UNWINDING"


@app.get("/api/buildup")
async def get_buildup(
    index: str = Query(default=None, description="Instrument name (default: NIFTY + SENSEX)"),
    date: str = Query(default=None, description="Trading date (default: latest available)"),
    timestamp: str = Query(default=None, description="Specific snapshot timestamp for replay mode"),
):
    """Futures-OI buildup status: price change x FUTURES OI change since the
    day's first snapshot. OI source: futures_oi (mode-3 ticks, v3.15+); falls
    back to summed option OI for dates recorded before futures OI existed.

    REPLAY MODE: pass `timestamp` to evaluate buildup up to that exact
    snapshot instead of the day's last snapshot."""
    targets = [index.strip().upper()] if index else ["NIFTY", "SENSEX"]
    out = {}
    with get_db() as conn:
        for idx in targets:
            day = date
            if not day:
                r = conn.execute(
                    "SELECT date(MAX(timestamp)) AS d FROM snapshots WHERE index_name = ?",
                    (idx,)).fetchone()
                day = r["d"] if r else None
            if not day:
                continue
            first = conn.execute(
                "SELECT * FROM snapshots WHERE index_name = ? AND date(timestamp) = ? "
                "ORDER BY timestamp LIMIT 1", (idx, day)).fetchone()
            if not first:
                continue

            # ── REPLAY MODE: use the exact timestamp snapshot ──
            if timestamp:
                last = conn.execute(
                    "SELECT * FROM snapshots WHERE index_name = ? AND timestamp = ?",
                    (idx, timestamp)).fetchone()
                if not last:
                    out[idx] = {"date": day, "label": "NO DATA", "error": "timestamp not found"}
                    continue
                last_px, foi, last_ts = last["spot"], last["futures_oi"], last["timestamp"]
                r = conn.execute(
                    "SELECT COALESCE(SUM(oi),0) FROM option_snapshots WHERE snapshot_id = ?",
                    (last["id"],)).fetchone()
                oi_sum = r[0] or None
                is_live = False
            else:
                # latest reading: live in-memory snapshot when it belongs to this day
                live = snapshot_engine.get_latest_snapshot(idx)
                if live and str(live.get("timestamp", "")).startswith(day):
                    last_px = live.get("spot")
                    foi = live.get("futures_oi")
                    oi_sum = sum(o.get("oi", 0) for o in live.get("options", [])) or None
                    last_ts = live.get("timestamp")
                    is_live = True
                else:
                    last = conn.execute(
                        "SELECT * FROM snapshots WHERE index_name = ? AND date(timestamp) = ? "
                        "ORDER BY timestamp DESC LIMIT 1", (idx, day)).fetchone()
                    if not last:
                        continue
                    last_px, foi, last_ts = last["spot"], last["futures_oi"], last["timestamp"]
                    r = conn.execute(
                        "SELECT COALESCE(SUM(oi),0) FROM option_snapshots WHERE snapshot_id = ?",
                        (last["id"],)).fetchone()
                    oi_sum = r[0] or None
                    is_live = False

            f0 = first["futures_oi"]
            if f0 is not None and foi is not None:
                oi0, oi1, oi_src = f0, foi, "futures"
            else:
                r0 = conn.execute(
                    "SELECT COALESCE(SUM(oi),0) FROM option_snapshots WHERE snapshot_id = ?",
                    (first["id"],)).fetchone()
                oi0, oi1, oi_src = (r0[0] or None), oi_sum, "options"

            if not last_px or not first["spot"] or not oi0 or oi1 is None:
                out[idx] = {"date": day, "label": "NO DATA", "error": "insufficient data"}
                continue

            px_chg = (last_px - first["spot"]) / first["spot"] * 100
            oi_chg = (oi1 - oi0) / oi0 * 100
            out[idx] = {
                "date": day, "label": _classify_buildup(px_chg, oi_chg),
                "px": last_px, "px_chg": round(px_chg, 2),
                "futures_oi": foi, "oi_chg": round(oi_chg, 2), "oi_source": oi_src,
                "baseline_ts": first["timestamp"], "last_ts": last_ts, "live": is_live,
            }
    return out


# ── Strike-level CE / PE options buildup ─────────────────────────────
# Uses two persisted option-chain snapshots for the SAME contract and expiry.
# This is separate from /api/buildup, which classifies index-futures positioning.
_OPTIONS_BUILDUP_INTERVALS = {
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
}


def _classify_option_buildup(previous_ltp, current_ltp, previous_oi, current_oi):
    """Classify a contract from premium and OI movement between two snapshots.

    A 1-paise premium tolerance avoids classifying floating-point noise as a
    directional premium move. If either input is unchanged, the evidence is
    mixed rather than forcing one of the four conventional labels.
    """
    if previous_ltp is None or current_ltp is None or previous_oi is None or current_oi is None:
        return "UNAVAILABLE"
    # Zero/negative LTP is an unquoted or invalid contract reading, not a
    # meaningful premium move. Never classify it as buildup.
    if float(previous_ltp) <= 0 or float(current_ltp) <= 0:
        return "UNAVAILABLE"

    premium_delta = float(current_ltp) - float(previous_ltp)
    oi_delta = int(current_oi) - int(previous_oi)
    premium_direction = 1 if premium_delta > 0.01 else (-1 if premium_delta < -0.01 else 0)
    oi_direction = 1 if oi_delta > 0 else (-1 if oi_delta < 0 else 0)

    if premium_direction == 0 and oi_direction == 0:
        return "NO CHANGE"
    if premium_direction == 0 or oi_direction == 0:
        return "MIXED"
    if premium_direction > 0 and oi_direction > 0:
        return "LONG BUILDUP"
    if premium_direction < 0 and oi_direction > 0:
        return "SHORT BUILDUP"
    if premium_direction > 0 and oi_direction < 0:
        return "SHORT COVERING"
    return "LONG UNWINDING"


def _option_buildup_bias(option_type: str, classification: str):
    """Translate option-side positioning into an underlying-market interpretation."""
    if classification not in {"LONG BUILDUP", "SHORT BUILDUP", "SHORT COVERING", "LONG UNWINDING"}:
        return None
    ce_bullish = classification in {"LONG BUILDUP", "SHORT COVERING"}
    bullish = ce_bullish if option_type == "CE" else not ce_bullish
    return "BULLISH" if bullish else "BEARISH"


def _load_options_buildup_payload(index_name: str, date_str: str | None,
                                  timestamp: str | None, interval: str) -> dict:
    """Load the current and comparison option snapshots without blocking the API loop."""
    if timestamp and not date_str:
        date_str = timestamp[:10]

    with get_db() as conn:
        # Live mode omits the date so after-hours/weekend views resolve to the
        # latest actual trading session rather than today's empty date.
        if not date_str:
            latest = conn.execute(
                "SELECT date(MAX(timestamp)) AS d FROM snapshots WHERE index_name = ?",
                (index_name,),
            ).fetchone()
            date_str = latest["d"] if latest else None

        if not date_str:
            return {
                "ready": False,
                "reason": "No saved option-chain history is available for this instrument.",
                "index_name": index_name,
                "date": None,
                "interval": interval,
                "rows": [],
            }

        if timestamp:
            current = conn.execute(
                "SELECT id, timestamp FROM snapshots "
                "WHERE index_name = ? AND timestamp = ?",
                (index_name, timestamp),
            ).fetchone()
        else:
            current = conn.execute(
                "SELECT id, timestamp FROM snapshots "
                "WHERE index_name = ? AND date(timestamp) = ? "
                "ORDER BY timestamp DESC LIMIT 1",
                (index_name, date_str),
            ).fetchone()

        if not current:
            return {
                "ready": False,
                "reason": "No saved option-chain snapshot is available for this timestamp.",
                "index_name": index_name,
                "date": date_str,
                "interval": interval,
                "rows": [],
            }

        as_of_timestamp = current["timestamp"]
        first = conn.execute(
            "SELECT timestamp FROM snapshots "
            "WHERE index_name = ? AND date(timestamp) = ? "
            "ORDER BY timestamp LIMIT 1",
            (index_name, date_str),
        ).fetchone()

        if interval == "session":
            baseline = first
        else:
            target = datetime.strptime(as_of_timestamp, "%Y-%m-%d %H:%M:%S") - timedelta(
                seconds=_OPTIONS_BUILDUP_INTERVALS[interval]
            )
            target_timestamp = target.strftime("%Y-%m-%d %H:%M:%S")
            baseline = conn.execute(
                "SELECT timestamp FROM snapshots "
                "WHERE index_name = ? AND date(timestamp) = ? "
                "AND timestamp <= ? AND timestamp < ? "
                "ORDER BY timestamp DESC LIMIT 1",
                (index_name, date_str, target_timestamp, as_of_timestamp),
            ).fetchone()

        if not baseline or baseline["timestamp"] >= as_of_timestamp:
            if interval == "session":
                reason = "A second saved snapshot is needed before session buildup can be calculated."
            else:
                first_time = first["timestamp"] if first else None
                reason = (
                    f"Not enough saved history for {interval}. "
                    f"The first snapshot for this session is {first_time[11:16] if first_time else 'not available'}."
                )
            return {
                "ready": False,
                "reason": reason,
                "index_name": index_name,
                "date": date_str,
                "interval": interval,
                "as_of_timestamp": as_of_timestamp,
                "baseline_timestamp": None,
                "rows": [],
            }

        baseline_row = conn.execute(
            "SELECT id FROM snapshots WHERE index_name = ? AND timestamp = ?",
            (index_name, baseline["timestamp"]),
        ).fetchone()
        if not baseline_row:
            return {
                "ready": False,
                "reason": "The comparison snapshot is no longer available.",
                "index_name": index_name,
                "date": date_str,
                "interval": interval,
                "rows": [],
            }

        current_options = conn.execute(
            "SELECT strike, option_type, oi, volume, ltp "
            "FROM option_snapshots WHERE snapshot_id = ? AND index_name = ? "
            "AND COALESCE(volume, 0) >= ? "
            "ORDER BY strike DESC, option_type",
            (current["id"], index_name, MIN_ELIGIBLE_VOLUME),
        ).fetchall()
        previous_options = conn.execute(
            "SELECT strike, option_type, oi, volume, ltp "
            "FROM option_snapshots WHERE snapshot_id = ? AND index_name = ?",
            (baseline_row["id"], index_name),
        ).fetchall()

    previous_by_contract = {
        (row["strike"], row["option_type"]): row for row in previous_options
    }
    rows_by_strike = {}
    summary = {
        "CE": {"contracts": 0, "net_oi_change": 0},
        "PE": {"contracts": 0, "net_oi_change": 0},
    }

    for current_option in current_options:
        strike = int(current_option["strike"])
        side = str(current_option["option_type"]).upper()
        if side not in ("CE", "PE"):
            continue
        previous_option = previous_by_contract.get((strike, side))
        if strike not in rows_by_strike:
            rows_by_strike[strike] = {"strike": strike, "CE": None, "PE": None}

        if previous_option is None:
            rows_by_strike[strike][side] = {
                "classification": "UNAVAILABLE",
                "bias": None,
                "premium_change": None,
                "premium_change_pct": None,
                "oi_change": None,
                "oi_change_pct": None,
                "volume_change": None,
            }
            continue

        previous_ltp = previous_option["ltp"]
        current_ltp = current_option["ltp"]
        previous_oi = previous_option["oi"]
        current_oi = current_option["oi"]
        previous_volume = previous_option["volume"]
        current_volume = current_option["volume"]

        classification = _classify_option_buildup(
            previous_ltp, current_ltp, previous_oi, current_oi
        )
        premium_change = (
            float(current_ltp) - float(previous_ltp)
            if current_ltp is not None and previous_ltp is not None else None
        )
        premium_change_pct = (
            round((premium_change / float(previous_ltp)) * 100, 2)
            if premium_change is not None and float(previous_ltp) > 0 else None
        )
        oi_change = (
            int(current_oi or 0) - int(previous_oi or 0)
            if current_oi is not None and previous_oi is not None else None
        )
        oi_change_pct = (
            round((oi_change / int(previous_oi)) * 100, 2)
            if oi_change is not None and previous_oi is not None and int(previous_oi) > 0 else None
        )
        volume_change = (
            int(current_volume or 0) - int(previous_volume or 0)
            if current_volume is not None and previous_volume is not None else None
        )

        rows_by_strike[strike][side] = {
            "classification": classification,
            "bias": _option_buildup_bias(side, classification),
            "premium_change": round(premium_change, 2) if premium_change is not None else None,
            "premium_change_pct": premium_change_pct,
            "oi_change": oi_change,
            "oi_change_pct": oi_change_pct,
            "volume_change": volume_change,
        }
        if oi_change is not None:
            summary[side]["contracts"] += 1
            summary[side]["net_oi_change"] += oi_change

    elapsed_seconds = (
        datetime.strptime(as_of_timestamp, "%Y-%m-%d %H:%M:%S")
        - datetime.strptime(baseline["timestamp"], "%Y-%m-%d %H:%M:%S")
    ).total_seconds()

    return {
        "ready": True,
        "index_name": index_name,
        "date": date_str,
        "interval": interval,
        "as_of_timestamp": as_of_timestamp,
        "baseline_timestamp": baseline["timestamp"],
        "elapsed_seconds": int(elapsed_seconds),
        "source": "snapshot",
        "summary": summary,
        "rows": sorted(rows_by_strike.values(), key=lambda row: row["strike"], reverse=True),
    }


@app.get("/api/options-buildup")
async def get_options_buildup(
    index: str = Query(default="NIFTY", description="Instrument name"),
    date_str: str = Query(default=None, alias="date", description="Trading date"),
    timestamp: str = Query(default=None, description="Exact snapshot timestamp for replay mode"),
    interval: str = Query(default="15m", description="Comparison interval: 5m, 15m, 30m, 1h, or session"),
):
    """Strike-level CE/PE buildup from synchronized option-chain snapshots.

    Each contract is compared with its own earlier snapshot. Replay uses the
    exact selected timestamp; live mode uses the latest persisted snapshot.
    Session mode uses the first saved snapshot of the trading date.
    """
    if interval not in {*_OPTIONS_BUILDUP_INTERVALS.keys(), "session"}:
        raise HTTPException(status_code=400, detail="interval must be 5m, 15m, 30m, 1h, or session")

    index_name = index.strip().upper()
    return await asyncio.to_thread(
        _load_options_buildup_payload, index_name, date_str, timestamp, interval
    )

@app.get("/api/market-status")
async def get_market_status(index: str = Query(default="NIFTY", description="Instrument name")):
    """Authoritative session status for the selected instrument.

    Explicit NSE_SPECIAL_SESSIONS entries override the normal weekend/holiday
    gates for equity sessions, allowing announced Muhurat or other special
    trading windows without treating every weekend as open.
    """
    now = market_time_ist()
    index_name = index.strip().upper()
    instrument_kind = app_settings.get_instrument_kind(index_name).upper()
    is_commodity = instrument_kind == "COMMODITY"
    if is_commodity:
        from scrip_master import mcx_hours
        hours = mcx_hours(index_name)
    else:
        hours = ((9, 15), (15, 30))
    special_hours = None if is_commodity else _special_session_hours(now)
    market_open = market_open_for(hours, now=now)

    reason = ""
    if special_hours is not None:
        start = special_hours[0].strftime("%H:%M")
        end = special_hours[1].strftime("%H:%M")
        reason = "Special NSE trading session" if market_open else f"Outside special NSE session hours ({start}-{end} IST)"
    elif not market_open:
        if now.weekday() > 4:
            reason = "Weekend (no configured special session)"
        else:
            from snapshot_engine import _is_trading_holiday
            if _is_trading_holiday():
                reason = "NSE holiday today (per trading calendar)"
            else:
                reason = "Outside trading hours"

    return {
        "index_name": index_name,
        "instrument_kind": instrument_kind,
        "market_open": market_open,
        "reason": reason,
        "session_hours": [f"{hours[0][0]:02d}:{hours[0][1]:02d}", f"{hours[1][0]:02d}:{hours[1][1]:02d}"],
        "special_session": special_hours is not None,
        "live_available": streamer_adapter.mode == "real",
        "timestamp": now.isoformat(),
    }


# ─────────────────────────────────────────────────────────────
# ALERT API ENDPOINTS (v2.2)
def _load_backtest_day(index_name: str, date: str):
    """Synchronous full-day loader for the backtest endpoint.

    Runs in the thread pool via asyncio.to_thread so the event loop
    stays responsive (v3.16 — same fix as /api/history in v3.11)."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE index_name = ? AND date(timestamp) = ? ORDER BY timestamp",
            (index_name, date)).fetchall()
        opt_rows = conn.execute(
            "SELECT * FROM option_snapshots WHERE snapshot_id IN "
            "(SELECT id FROM snapshots WHERE index_name = ? AND date(timestamp) = ?)",
            (index_name, date)).fetchall()
    return rows, opt_rows


# ─────────────────────────────────────────────────────────────
# User-armed, one-shot Call/Put wall-departure watches
# ─────────────────────────────────────────────────────────────

@app.get("/api/wall-watches")
async def get_wall_watches(index: str = Query(default="NIFTY")):
    return {"symbol": index.strip().upper(), "watches": wall_watch_manager.get_watches(index)}


@app.post("/api/wall-watches/{symbol}/{side}/arm")
async def arm_wall_watch(symbol: str, side: str):
    symbol = symbol.strip().upper()
    side = side.strip().upper()
    if side not in ("CE", "PE"):
        raise HTTPException(status_code=422, detail="side must be CE (Call Wall) or PE (Put Wall)")
    if streamer_adapter.mode != "real":
        raise HTTPException(status_code=503, detail="Live broker feed is unavailable")
    state = await asyncio.to_thread(streamer_adapter.get_current_state, symbol)
    data = (state or {}).get("data") or {}
    if data.get("error"):
        raise HTTPException(status_code=503, detail=str(data["error"]))
    if data.get("market_open") is False:
        raise HTTPException(status_code=409, detail="Arm wall alerts while the market feed is live")
    walls = calculate_wall_strikes(data.get("options") or [], data.get("spot"))
    strike, side_present = walls.get(side, (None, False))
    if not side_present or strike is None:
        raise HTTPException(status_code=409, detail=f"No current {('Call' if side == 'CE' else 'Put')} Wall is available to arm")
    return wall_watch_manager.arm(symbol, side, strike)


@app.post("/api/wall-watches/{symbol}/{side}/disarm")
async def disarm_wall_watch(symbol: str, side: str):
    symbol = symbol.strip().upper()
    side = side.strip().upper()
    if side not in ("CE", "PE"):
        raise HTTPException(status_code=422, detail="side must be CE (Call Wall) or PE (Put Wall)")
    return wall_watch_manager.disarm(symbol, side)


# ─────────────────────────────────────────────────────────────

@app.get("/api/alerts/settings")
async def get_alert_settings():
    return alert_engine.get_settings()


@app.post("/api/alerts/settings")
async def update_alert_settings(settings: dict):
    alert_engine.update_settings(settings)
    return {"status": "saved"}


@app.get("/api/alerts/status")
async def get_alert_status() -> AlertStatus:
    return AlertStatus(**alert_engine.get_status())


@app.post("/api/alerts/reset")
async def reset_alert_states(index: str = Query(default=None)):
    alert_engine.reset_states(index)
    return {"status": "reset", "index": index}


@app.get("/api/alerts/history")
async def get_alert_history(
    index: str = Query(default=None),
    date: str = Query(default=None),
    rule_type: str = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    from alert_db import get_alert_history
    result = get_alert_history(index, date, rule_type, page, page_size)
    return AlertHistoryResponse(**result)


@app.get("/api/alerts/history/dates")
async def get_alert_history_dates(index: str = Query(default=None)):
    """Lightweight per-day alert counts for the history calendar.
    Returns {"dates": [{"date": "2026-09-04", "count": 7}, ...]} newest first."""
    from alert_db import get_alert_date_counts
    return {"dates": get_alert_date_counts(index)}


@app.post("/api/alerts/backtest")
async def run_backtest(req: BacktestRequest):
    from database import get_db
    # Isolated scratch state for this backtest run: evaluate_rules reads and
    # writes THIS map instead of the live alert_rule_state table, so a
    # backtest can neither see nor mutate live armed/disarmed state,
    # last_fired_at, cooldown, or rearm-debounce state. Live evaluations
    # (snapshot writer / Tier-3 scanner) pass no state_map and are unaffected.
    bt_rule_state: dict = {}
    triggers = []

    # v3.16: full-day read (150-300k rows) runs in the thread pool.
    # Doing this synchronously blocked the event loop and froze WS
    # broadcasts for every client while a backtest ran.
    rows, opt_rows = await asyncio.to_thread(_load_backtest_day, index_name, date)

    return BacktestResponse(
        date_str=req.date_str,
        index_name=req.index_name,
        total_triggers=len(triggers),
        triggers=triggers,
    )


@app.get("/api/alerts/sounds")
async def list_sounds():
    return {"sounds": get_all_sounds()}


@app.get("/api/alerts/sounds/{sound_id}")
async def get_sound_data(sound_id: str):
    data = get_sound_base64(sound_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Sound not found")
    return {"sound_id": sound_id, "base64": data}


@app.post("/api/alerts/sounds/upload")
async def upload_sound(
    file: UploadFile = File(...),
    name: str = Form(...),
):
    if not file.content_type or not file.content_type.startswith("audio/"):
        raise HTTPException(status_code=400, detail="File must be an audio file")

    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 5MB)")

    result = save_uploaded_sound(name, file.content_type, content)
    return result


@app.delete("/api/alerts/sounds/{sound_id}")
async def delete_sound(sound_id: str):
    remove_custom_sound(sound_id)
    return {"status": "deleted"}


@app.post("/api/alerts/telegram/test")
async def test_telegram(cfg: dict):
    success, msg = test_telegram_connection(
        cfg.get("bot_token", ""),
        cfg.get("chat_id", ""),
    )
    return {"success": success, "message": msg}


@app.get("/api/chart/alerts")
async def get_chart_alert_rules(symbol: str = Query(default=None)):
    return {"rules": await asyncio.to_thread(list_chart_alert_rules, symbol)}


@app.post("/api/chart/alerts")
async def post_chart_alert_rule(payload: dict):
    try:
        return await asyncio.to_thread(create_chart_alert_rule, payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.patch("/api/chart/alerts/{rule_id}")
async def patch_chart_alert_rule(rule_id: str, payload: dict):
    try:
        result = await asyncio.to_thread(update_chart_alert_rule, rule_id, payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if result is None:
        raise HTTPException(status_code=404, detail="Chart alert rule not found")
    return result


@app.delete("/api/chart/alerts/{rule_id}")
async def remove_chart_alert_rule(rule_id: str):
    removed = await asyncio.to_thread(delete_chart_alert_rule, rule_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Chart alert rule not found")
    return {"status": "deleted", "id": rule_id}


@app.get("/api/chart/alerts/history")
async def get_chart_alert_history(
    symbol: str = Query(default=None),
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
):
    events = await asyncio.to_thread(list_chart_alert_history, symbol, after_id, limit)
    return {"events": events}


@app.get("/api/scanner/candles")
async def scanner_candles(symbol: str = Query(...), tf: str = Query(...),
                          date: str = Query(default=None)):
    """Date-bounded tracked-underlying candles from the shared 1m store.

    NSE/BSE index and equity bars are anchored to 09:15 IST. MCX commodity
    bars are built from the configured front-month FUTCOM stream and anchored
    to that symbol's MCX session (typically 09:00 IST). These are never
    described as commodity spot candles.
    """
    from wall_scanner import _aggregate, _label

    interval = tf.strip().upper()
    aliases = {"1M": "1m", "5M": "5m", "15M": "15m", "30M": "30m",
               "1H": "1H", "4H": "4H", "1D": "1D"}
    interval = aliases.get(interval, tf.strip())
    if interval not in ("1m", "5m", "15m", "30m", "1H", "4H", "1D"):
        raise HTTPException(status_code=400, detail="tf must be one of 1m|5m|15m|30m|1H|4H|1D")

    symbol_name = symbol.strip().upper()
    if not symbol_name or len(symbol_name) > 40:
        raise HTTPException(status_code=422, detail="invalid symbol")
    if not date:
        date = datetime.now().strftime("%Y-%m-%d")
    try:
        selected_day = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must use YYYY-MM-DD")
    next_day = (selected_day + timedelta(days=1)).strftime("%Y-%m-%d")

    try:
        instrument_kind = app_settings.get_instrument_kind(symbol_name).strip().upper()
    except Exception:
        instrument_kind = "INDEX" if symbol_name in ("NIFTY", "SENSEX") else "STOCK"
    is_commodity = instrument_kind == "COMMODITY"
    if is_commodity:
        from scrip_master import mcx_hours
        (open_h, open_m), (close_h, close_m) = mcx_hours(symbol_name)
        source = "mcx_front_month_futures"
    else:
        open_h, open_m = 9, 15
        close_h, close_m = 15, 30
        source = "angel_one_cash_ticks"

    session_open = open_h * 60 + open_m
    session_close = close_h * 60 + close_m
    ones = await asyncio.to_thread(
        candle_builder.load_1m,
        symbol_name,
        since_ts_minute=f"{date} 00:00:00",
        until_ts_minute=f"{next_day} 00:00:00",
    )

    metadata = {
        "symbol": symbol_name,
        "kind": instrument_kind,
        "source": source,
        "session_open": f"{open_h:02d}:{open_m:02d}",
        "session_close": f"{close_h:02d}:{close_m:02d}",
    }
    if interval == "1m":
        filtered = [
            candle for candle in ones
            if session_open <= (int(candle["ts_minute"][11:13]) * 60
                                + int(candle["ts_minute"][14:16])) <= session_close
        ]
        return {**metadata, "tf": interval, "date": date, "candles": filtered}

    minutes_by_interval = {"5m": 5, "15m": 15, "30m": 30, "1H": 60, "4H": 240}
    bucket_width = minutes_by_interval.get(interval)
    out, cur, part = [], None, []
    for candle in ones:
        ts_minute = candle["ts_minute"]
        minutes = int(ts_minute[11:13]) * 60 + int(ts_minute[14:16])
        if minutes < session_open or minutes > session_close:
            continue
        bucket_start = 0 if interval == "1D" else (
            session_open + ((minutes - session_open) // bucket_width) * bucket_width
        )
        if cur is None:
            cur, part = bucket_start, [candle]
        elif bucket_start == cur:
            part.append(candle)
        else:
            aggregated = _aggregate(symbol_name, part)
            aggregated["ts_minute"] = _label(date, session_open if interval == "1D" else cur)
            out.append(aggregated)
            cur, part = bucket_start, [candle]
    if part:
        aggregated = _aggregate(symbol_name, part)
        aggregated["ts_minute"] = _label(date, session_open if interval == "1D" else cur)
        out.append(aggregated)
    return {**metadata, "tf": interval, "date": date, "candles": out}


@app.get("/api/scanner/alerts")
async def scanner_alerts(symbol: str = Query(default=None),
                         date: str = Query(default=None)):
    """Persisted wall_reversal alerts (markers queried, never recomputed)."""
    from alert_db import get_alert_history
    res = get_alert_history(index_name=symbol, date_str=date,
                            rule_type="wall_reversal", page=1, page_size=200)
    entries = []
    for e in res["entries"]:
        try:
            meta = json.loads(e["market_state"])
        except Exception:
            meta = {}
        entries.append({**meta, "id": e["id"], "timestamp": e["timestamp"],
                        "rule_name": e["rule_name"]})
    return {"alerts": entries, "total": res["total"]}


@app.get("/api/health")
async def health_check():
    """Health check endpoint."""
    return {
        "market_open": is_market_open(),
        "mode": streamer_adapter.mode,
        "timestamp": datetime.now().isoformat(),
        "indices": {
            name: {
                "connected": s.ws_connected,
                "messages": s.data_store.msg_count,
                "spot": s.spot_poller.get_spot(),
            }
            for name, s in streamer_adapter.streamers.items()
        },
        "ws_slots": streamer_adapter.manager.stats() if streamer_adapter.manager else None,
        "alerts": {
            "engine_running": True,
            "total_firings_today": alert_engine.get_status()["total_firings_today"],
        },
    }


# ─────────────────────────────────────────────────────────────
# DIAGNOSTIC: AG8004 REST-auth triage (read-only, session-safe)
# ─────────────────────────────────────────────────────────────

def _diagnose_angel_rest() -> dict:
    """Classify the AG8004 failure using the RUNNING session — deliberately
    NO fresh login here: a new generateSession would invalidate the live
    feed's JWT. Two read-only probes:
      1. ordinary REST market data (LTP) via the SDK
      2. the optionGreek endpoint, byte-identical to the Tier-4 feed's call
    Verdicts:
      CASE_C both ok        -> earlier failure was request-specific; feed recovers alone
      CASE_A LTP ok         -> optionGreek-SPECIFIC authorization/entitlement issue
      CASE_B LTP also AG8004-> ALL REST market-data unauthorized for this app
                               (portal migration / IP-binding / entitlement),
                               NOT the key string — check the app's registered
                               static IP + permissions on the Angel portal.
    Never returns the JWT or API key."""
    import requests
    out = {"mode": streamer_adapter.mode, "tests": {}}
    auth = getattr(streamer_adapter, "auth_manager", None)
    if streamer_adapter.mode != "real" or auth is None:
        out["error"] = "live streaming unavailable — diagnostic needs real mode"
        return out
    try:
        jwt = auth.get_valid_jwt()
    except Exception as e:
        out["error"] = f"jwt unavailable: {e}"
        return out

    ltp = {"attempted": True}
    try:
        fn = getattr(auth.smart_api, "getLtpData", None) or getattr(auth.smart_api, "ltpData", None)
        if fn is None:
            ltp = {"attempted": False, "reason": "SDK has no LTP method"}
        else:
            r = fn("NSE", "RELIANCE-EQ", "2885")
            ltp["ok"] = bool(isinstance(r, dict) and r.get("status"))
            ltp["message"] = (str(r.get("message", ""))[:200] if isinstance(r, dict) else str(r)[:200])
            ltp["errorcode"] = (str(r.get("errorcode", "")) if isinstance(r, dict) else "")
    except Exception as e:
        ltp["ok"] = False
        ltp["message"] = f"exception: {e}"
    out["tests"]["ltp"] = ltp

    grk = {"attempted": True}
    try:
        st = streamer_adapter.streamers.get("NIFTY")
        expiry = getattr(st, "expiry_str", None) if st else None
        if not expiry:
            grk = {"attempted": False, "reason": "NIFTY streamer/expiry unavailable"}
        else:
            headers = {
                "Content-Type": "application/json", "Accept": "application/json",
                "X-SourceID": "WEB",
                "X-ClientLocalIP": os.getenv("CLIENT_LOCAL_IP", "192.168.1.1"),
                "X-MACAddress": os.getenv("CLIENT_MAC", "aa:bb:cc:dd:ee:ff"),
                "X-UserType": "USER",
                "Authorization": jwt,
                "X-PrivateKey": auth.api_key,
            }
            resp = requests.post(
                "https://apiconnect.angelone.in/rest/secure/angelbroking/marketData/v1/optionGreek",
                headers=headers,
                data=json.dumps({"name": "NIFTY", "expirydate": expiry}),
                timeout=15)
            try:
                data = resp.json()
            except Exception:
                data = {}
            grk["http_status"] = resp.status_code
            grk["ok"] = bool(data.get("status"))
            grk["message"] = str(data.get("message", ""))[:200]
            grk["errorcode"] = str(data.get("errorcode", ""))
            grk["rows"] = len(data.get("data") or []) if data.get("status") else 0
    except Exception as e:
        grk["ok"] = False
        grk["message"] = f"exception: {e}"
    out["tests"]["option_greek"] = grk

    lo, go = out["tests"].get("ltp", {}), out["tests"].get("option_greek", {})
    if lo.get("ok") and go.get("ok"):
        out["verdict"] = ("CASE_C: both REST probes work — the AG8004 was request-specific; "
                          "the Tier-4 feed should recover on its own next probe")
    elif lo.get("ok") and not go.get("ok"):
        out["verdict"] = ("CASE_A: ordinary REST market data WORKS but optionGreek is rejected "
                          "(AG8004) — optionGreek-SPECIFIC authorization/entitlement. Check the "
                          "app's service permissions on the Angel portal / raise with Angel support.")
    elif not lo.get("ok"):
        out["verdict"] = ("CASE_B: ALL REST market data rejected (AG8004) while login+WS work — "
                          "app-level REST authorization issue (portal migration / static-IP binding "
                          "/ app entitlement), NOT the API-key string. Check the app's registered "
                          "static IP and permissions on the Angel portal.")
    return out


@app.post("/api/diagnose/angel-rest")
async def diagnose_angel_rest():
    """DIAGNOSTIC ONLY: AG8004 triage using the live session. Read-only; no secrets."""
    return await asyncio.to_thread(_diagnose_angel_rest)


# ─────────────────────────────────────────────────────────────
# WebSocket Endpoint
# ─────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    peer = f"{websocket.client.host}:{websocket.client.port}" if websocket.client else "?"
    try:
        await manager.connect(websocket)
    except RuntimeError:
        # Client vanished mid-handshake (dev-mode StrictMode orphan or
        # reconnect race) — nothing is un-accepted on our side; the socket
        # simply no longer exists. Not an error; close quietly.
        logging.info(f"[WS] {peer} vanished before accept completed — closing quietly")
        return
    try:
        with streamer_adapter._stocks_lock:
            _names = list(streamer_adapter.streamers.keys())
        for index_name in _names:
            streamer = streamer_adapter.streamers.get(index_name)
            if not streamer:
                continue
            state = await asyncio.to_thread(
                streamer.get_current_state
            )
            if not await manager.send_personal_message(state, websocket):
                # Socket died during the initial push — stop building
                # state for it; the receive loop below would only blow up.
                break

        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=60.0)
                try:
                    msg = json.loads(data)
                    if msg.get("action") == "ping":
                        await manager.send_personal_message({"type": "pong"}, websocket)
                except json.JSONDecodeError:
                    pass
            except asyncio.TimeoutError:
                logging.info(f"[WS] {peer} silent for 60s, closing connection")
                break

    except WebSocketDisconnect:
        logging.info(f"[WS] {peer} disconnected")
    except RuntimeError as e:
        # Starlette raises RuntimeError('WebSocket is not connected. Need to
        # call "accept" first.') when a dead StrictMode/reconnect-race socket
        # is used post-close. For a server-side data push this is a normal
        # client-gone event, not a handler bug — log at INFO with the peer.
        logging.info(f"[WS] {peer} closed mid-session ({e}) — cleaned up")
    except Exception as e:
        logging.error(f"[WS] Handler error [{peer}]: {e}")
    finally:
        manager.disconnect(websocket)


# ─────────────────────────────────────────────────────────────
# Static Files (Frontend)
# ─────────────────────────────────────────────────────────────

frontend_build = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")
if os.path.exists(frontend_build):
    app.mount("/assets", StaticFiles(directory=os.path.join(frontend_build, "assets")), name="assets")

    @app.get("/{path:path}")
    async def serve_frontend(path: str):
        index_path = os.path.join(frontend_build, "index.html")
        if os.path.exists(index_path):
            return FileResponse(index_path)
        raise HTTPException(status_code=404)
else:
    @app.get("/")
    async def root():
        return {
            "status": "API only — no frontend build found",
            "endpoints": [
                "/api/current", "/api/snapshots", "/api/instruments",
                "/api/alerts/settings", "/api/alerts/history", "/api/health",
            ],
        }


if __name__ == "__main__":
    import uvicorn
    # Native uvicorn switch: suppress per-request access lines only.
    # Startup/shutdown INFO ("Uvicorn running on...", "Application startup
    # complete") comes from the uvicorn.error logger and is unaffected.
    uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)
