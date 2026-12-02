import React, { useState, useEffect, useCallback, useRef } from 'react';
import { AnalyticsHeader } from './components/AnalyticsHeader';
import { MarketTimer } from './components/MarketTimer';
import { BuildupCard } from './components/BuildupCard';
import { OptionChain } from './components/OptionChain';
import { WallMovementHistory } from './components/WallMovementHistory';
import { ReplayControls } from './components/ReplayControls';
import { ReplayPreviewProvider } from './components/ReplayPreviewContext';
import { GexChart } from './components/GexChart';
import { StrikeChart } from './components/StrikeChart';
import { NetGexChart } from './components/NetGexChart';
import { SettingsModal } from './components/SettingsModal';
import {
  loadOptionChainColumns, saveOptionChainColumns, COMPACT_OPTION_CHAIN_COLUMNS, FULL_OPTION_CHAIN_COLUMNS,
  loadHideZeroVolumeStrikes, saveHideZeroVolumeStrikes,
} from './components/optionChainColumns';
import type { OptionChainColumnVisibility } from './components/optionChainColumns';
import { AlertHistoryPanel } from './components/AlertHistory';
import { AlertToastContainer } from './components/AlertToast';
import { useWebSocket } from './hooks/useWebSocket';
import { useSnapshots, useSnapshot, useGexHistory, useStrikeHistory, useAvailableDates, useLastKnownSnapshot, useMarketStatus } from './hooks/useApi';
import { useAlertSettings, useAlertNotifications, AlertFiring } from './hooks/useAlerts';
import { AlertTriangle, Info, WifiOff, Bell, Settings, X, ChevronDown } from 'lucide-react';
import { hoursForType, isSessionOpen, getMarketDateIST, InstrumentKind, SessionHours } from './session';
import { canReturnToLive, resolveLiveStatus, resolveInitialReplayDate, resolveClosedMarketFallbackDate, shouldResumeLiveDate } from './replayPolicy.js';
import { computeOiWalls } from './oiWalls.js';
import { hasEligibleVolumeContract, hasStoredEligibleVolumeContract } from './zeroVolumePolicy.js';
import { useIsMobile } from "./components/mobile/useIsMobile";
import MobileApp from "./components/mobile/MobileApp";

const STORAGE_KEY = 'option_chain_view_state';
const HIGHEST_VOLUME_HIGHLIGHT_STORAGE_KEY = 'option_chain_highest_volume_highlight_v1';
const HISTORY_LAST_OPENED_KEY = 'history_last_opened_at';
const SCROLL_KEY = 'option_chain_scroll_y';
const BASE_TAB_TITLE = 'Options dashboard';
const BASE_TAB_FAVICON = '/options-chain.svg';
const ALERT_TAB_FAVICON = '/options-chain-alert.svg';

// Source freshness threshold: every required upstream feed must have
// delivered a tick within 75 seconds. These ages are measured by the backend
// at receipt time, not inferred from when a payload was rebroadcast.
const STALE_AFTER_MS = 75_000;

function setTabFavicon(href: string): void {
  let link = document.querySelector<HTMLLinkElement>('link[rel~="icon"]');
  if (!link) {
    link = document.createElement('link');
    link.rel = 'icon';
    link.type = 'image/svg+xml';
    document.head.appendChild(link);
  }
  if (link.getAttribute('href') !== href) link.href = href;
}

function isTabInBackground(): boolean {
  return document.visibilityState === 'hidden' || !document.hasFocus();
}

function makeTabAlertTitle(indexName: string, ruleName: string): string {
  const title = `${indexName || 'Market'}: ${ruleName || 'New alert'}`.replace(/\s+/g, ' ').trim();
  return title.length > 48 ? `${title.slice(0, 45)}…` : title;
}

interface TabAlertHeadline {
  key: string;
  title: string;
  timestamp: string;
}

interface PersistedState {
  selectedIndex: string;
  selectedDate: string;
  currentTimestamp: string | null;
  liveMode: boolean;
  fullMode: boolean;
  selectedStrike: number | null;
}

function loadPersistedState(): Partial<PersistedState> {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) return JSON.parse(raw);
  } catch {}
  return {};
}

function savePersistedState(state: PersistedState) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {}
}

function loadHighestVolumeHighlight(): boolean {
  try {
    const saved = localStorage.getItem(HIGHEST_VOLUME_HIGHLIGHT_STORAGE_KEY);
    return saved === null ? true : saved === 'true';
  } catch {
    return true;
  }
}

function saveHighestVolumeHighlight(enabled: boolean): void {
  try {
    localStorage.setItem(HIGHEST_VOLUME_HIGHLIGHT_STORAGE_KEY, String(enabled));
  } catch {}
}
function getLastOpenedHistory(): string {
  try { return localStorage.getItem(HISTORY_LAST_OPENED_KEY) || ''; } catch { return ''; }
}
function saveLastOpenedHistory(ts: string) {
  try { localStorage.setItem(HISTORY_LAST_OPENED_KEY, ts); } catch {}
}


function App() {
  const persisted = loadPersistedState();

  const initialLiveMode = persisted.liveMode ?? true;
  const [selectedIndex, setSelectedIndex] = useState(persisted.selectedIndex || "NIFTY");
  // A restored LIVE state must always point at today's market date in IST.
  // Historical dates are restored only when the persisted mode is REPLAY.
  const [selectedDate, setSelectedDate] = useState(() => {
    const today = getMarketDateIST();
    return initialLiveMode ? today : (persisted.selectedDate || today);
  });
  const [currentIndex, setCurrentIndex] = useState(-1);
  const [isPlaying, setIsPlaying] = useState(false);
  const [fullMode, setFullMode] = useState(persisted.fullMode ?? false);
  const [columnVisibility, setColumnVisibility] = useState<OptionChainColumnVisibility>(() => loadOptionChainColumns(persisted.fullMode ?? false));
  const [highlightHighestVolume, setHighlightHighestVolume] = useState<boolean>(() => loadHighestVolumeHighlight());
  const [hideZeroVolumeStrikes, setHideZeroVolumeStrikes] = useState<boolean>(() => loadHideZeroVolumeStrikes());
  const [selectedStrike, setSelectedStrike] = useState<number | null>(persisted.selectedStrike ?? null);
  const [liveMode, setLiveMode] = useState(initialLiveMode);
  const [marketOpenMap, setMarketOpenMap] = useState<Record<string, boolean>>({});
  const [indexKinds, setIndexKinds] = useState<Record<string, InstrumentKind>>({});
  const [wsErrorMap, setWsErrorMap] = useState<Record<string, string | null>>({});
  const [showReconnectBanner, setShowReconnectBanner] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [showAlertHistory, setShowAlertHistory] = useState(false);
  const [unseenAlertCount, setUnseenAlertCount] = useState(0);
  const [tabAlertHeadlines, setTabAlertHeadlines] = useState<TabAlertHeadline[]>([]);
  const [tabAlertIndex, setTabAlertIndex] = useState(0);
  const [showFeedDetails, setShowFeedDetails] = useState(false);
  const feedDetailsRef = useRef<HTMLDivElement>(null);
  // Re-evaluate feed health even if the WebSocket stops delivering messages.
  const [now, setNow] = useState(() => Date.now());
  const playTimerRef = useRef<ReturnType<typeof setInterval>>();
  const hasRestoredRef = useRef(false);
  const enteringLiveRef = useRef(false);
  const previousMarketStatusRef = useRef<{ indexName: string; marketOpen: boolean } | null>(null);
  const scrollRestoredRef = useRef(false);
  const hasUserSelectedDateRef = useRef(false);
  const tabWasHiddenRef = useRef(isTabInBackground());
  const processedAlertKeysRef = useRef<Set<string>>(new Set());

  const markTabAlertsRead = useCallback(() => {
    saveLastOpenedHistory(new Date().toISOString());
    setUnseenAlertCount(0);
    setTabAlertHeadlines([]);
    setTabAlertIndex(0);
    document.title = BASE_TAB_TITLE;
    setTabFavicon(BASE_TAB_FAVICON);
  }, []);

  // A tab activation is the acknowledgement gesture: all alerts that arrived
  // while this page was in the background are now considered seen.
  useEffect(() => {
    const markActiveTabRead = () => {
      if (isTabInBackground()) return;
      tabWasHiddenRef.current = false;
      markTabAlertsRead();
    };

    const handleVisibilityChange = () => {
      if (isTabInBackground()) {
        tabWasHiddenRef.current = true;
      } else if (tabWasHiddenRef.current) {
        markActiveTabRead();
      }
    };

    const handleBlur = () => {
      tabWasHiddenRef.current = true;
    };

    const handleFocus = () => {
      if (tabWasHiddenRef.current) markActiveTabRead();
    };

    if (!isTabInBackground()) markActiveTabRead();
    document.addEventListener('visibilitychange', handleVisibilityChange);
    window.addEventListener('blur', handleBlur);
    window.addEventListener('focus', handleFocus);

    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      window.removeEventListener('blur', handleBlur);
      window.removeEventListener('focus', handleFocus);
    };
  }, [markTabAlertsRead]);

  // Show the existing options-chain mark with a red unread dot, and rotate the
  // latest alert headline while the dashboard is in the background.
  useEffect(() => {
    if (!isTabInBackground()) {
      document.title = BASE_TAB_TITLE;
      setTabFavicon(BASE_TAB_FAVICON);
      return;
    }

    if (unseenAlertCount <= 0) {
      document.title = BASE_TAB_TITLE;
      setTabFavicon(BASE_TAB_FAVICON);
      return;
    }

    const headline = tabAlertHeadlines.length > 0
      ? tabAlertHeadlines[tabAlertIndex % tabAlertHeadlines.length].title
      : 'New market alert';
    const countLabel = unseenAlertCount > 1 ? ` · ${unseenAlertCount}` : '';
    document.title = `⚠ ${headline}${countLabel}`;
    setTabFavicon(ALERT_TAB_FAVICON);
  }, [tabAlertHeadlines, tabAlertIndex, unseenAlertCount]);

  useEffect(() => {
    if (!isTabInBackground() || tabAlertHeadlines.length < 2 || unseenAlertCount < 2) return;
    const timer = setInterval(() => {
      setTabAlertIndex((current) => (current + 1) % tabAlertHeadlines.length);
    }, 4500);
    return () => clearInterval(timer);
  }, [tabAlertHeadlines.length, unseenAlertCount]);

  const wsUrl = `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/ws`;
  const { connected, lastMessage } = useWebSocket(wsUrl);

  const isMobile = useIsMobile();

  const marketStatus = useMarketStatus(selectedIndex);
  // Only a backend-confirmed OPEN session is eligible for live-feed behavior.
  // A weekend can still be OPEN during an officially announced special session.
  const isLiveSession = liveMode && marketStatus?.market_open === true;
  const isClosedLiveView = liveMode && marketStatus?.market_open === false;

  const { timestamps, isLoading: timestampsLoading } = useSnapshots(selectedDate, selectedIndex, isLiveSession);
  const currentTimestamp = (currentIndex >= 0 && currentIndex < timestamps.length) ? timestamps[currentIndex] : null;
  const { snapshot, isLoading: snapshotLoading } = useSnapshot(currentTimestamp, selectedIndex, isLiveSession);
  const gexHistory = useGexHistory(selectedDate, selectedIndex, isLiveSession);
  const strikeHistory = useStrikeHistory(selectedStrike, selectedDate, selectedIndex, isLiveSession);
  const availableDates = useAvailableDates(selectedIndex, isLiveSession);

  // Replay restores its latest available date as before. Live mode does the
  // same only after the backend has explicitly confirmed the market is CLOSED.
  // This avoids treating Saturday/Sunday as closed during a special session.
  useEffect(() => {
    const fallbackDate = liveMode
      ? resolveClosedMarketFallbackDate(selectedDate, availableDates, {
          liveMode,
          statusConfirmed: marketStatus !== null,
          marketOpen: marketStatus?.market_open === true,
          userSelectedDate: hasUserSelectedDateRef.current,
        })
      : resolveInitialReplayDate(selectedDate, availableDates, hasUserSelectedDateRef.current);
    if (!fallbackDate) return;
    setSelectedDate(fallbackDate);
    setCurrentIndex(-1);
    setIsPlaying(false);
    hasRestoredRef.current = false;
    scrollRestoredRef.current = false;
  }, [liveMode, marketStatus, selectedDate, availableDates]);

  // If Live was selected while the market was closed, move back to today's
  // date when the backend later confirms a new OPEN session. This handles
  // both short special sessions and the next regular trading day.
  useEffect(() => {
    if (!marketStatus) return;
    const previous = previousMarketStatusRef.current;
    previousMarketStatusRef.current = {
      indexName: selectedIndex,
      marketOpen: marketStatus.market_open,
    };
    if (
      previous?.indexName !== selectedIndex ||
      !shouldResumeLiveDate(
        previous.marketOpen,
        marketStatus.market_open,
        liveMode,
        hasUserSelectedDateRef.current,
      )
    ) return;

    setSelectedDate(getMarketDateIST());
    setCurrentIndex(-1);
    setIsPlaying(false);
    enteringLiveRef.current = true;
    hasRestoredRef.current = false;
    scrollRestoredRef.current = false;
  }, [liveMode, marketStatus?.market_open, selectedIndex]);

  const [liveDataMap, setLiveDataMap] = useState<Record<string, any>>({});
  const [alertScope, setAlertScope] = useState<'viewed' | 'all'>('viewed');
  const { settings: alertSettings } = useAlertSettings();
  const { toasts, addToast, removeToast, playAlertSound } = useAlertNotifications();

  const sessionHours: SessionHours = hoursForType(indexKinds[selectedIndex]);
  const marketOpen = marketStatus?.market_open ?? marketOpenMap[selectedIndex] ?? isSessionOpen(sessionHours);
  const lastKnownSnapshot = useLastKnownSnapshot(selectedIndex, isClosedLiveView);

  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 10_000);
    return () => clearInterval(t);
  }, []);

  useEffect(() => {
    if (!showFeedDetails) return;
    const handlePointerDown = (event: PointerEvent) => {
      if (!feedDetailsRef.current?.contains(event.target as Node)) setShowFeedDetails(false);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setShowFeedDetails(false);
    };
    document.addEventListener('pointerdown', handlePointerDown);
    window.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown);
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [showFeedDetails]);

  useEffect(() => {
    const load = () =>
      fetch('/api/settings')
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => { if (d) setAlertScope(d.alert_scope === 'all' ? 'all' : 'viewed'); })
        .catch(() => {});
    load();
    window.addEventListener('app-settings-changed', load);
    return () => window.removeEventListener('app-settings-changed', load);
  }, []);

  useEffect(() => {
    let alive = true;
    const load = () =>
      fetch('/api/instruments')
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (!alive || !d) return;
          const map: Record<string, InstrumentKind> = {};
          const put = (x: any, fallbackKind: InstrumentKind) => {
            if (!x) return;
            const name = typeof x === 'string' ? x : x.name;
            const kind = (typeof x === 'string' ? fallbackKind : x.kind) || fallbackKind;
            if (name) map[name] = kind;
          };
          (d.tier1 || []).forEach((x: any) => put(x, 'index'));
          (d.stocks || []).forEach((x: any) => put(x, 'stock'));
          (d.instruments || []).forEach((x: any) => put(x, 'stock'));
          if (Object.keys(map).length > 0) setIndexKinds(map);
        })
        .catch(() => {});
    load();
    const t = setInterval(load, 60000);
    return () => { alive = false; clearInterval(t); };
  }, []);

  useEffect(() => { saveOptionChainColumns(columnVisibility); }, [columnVisibility]);
  useEffect(() => { saveHighestVolumeHighlight(highlightHighestVolume); }, [highlightHighestVolume]);
  useEffect(() => { saveHideZeroVolumeStrikes(hideZeroVolumeStrikes); }, [hideZeroVolumeStrikes]);

  const saveableStateRef = useRef<PersistedState>({
    selectedIndex, selectedDate, currentTimestamp: null,
    liveMode, fullMode, selectedStrike,
  });

  useEffect(() => {
    saveableStateRef.current = {
      selectedIndex, selectedDate,
      currentTimestamp: currentIndex >= 0 && currentIndex < timestamps.length ? timestamps[currentIndex] : null,
      liveMode, fullMode, selectedStrike,
    };
  });

  useEffect(() => {
    const save = () => {
      savePersistedState(saveableStateRef.current);
      try { localStorage.setItem(SCROLL_KEY, String(window.scrollY)); } catch {}
    };
    window.addEventListener('beforeunload', save);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') save();
    });
    return () => { window.removeEventListener('beforeunload', save); };
  }, []);

  useEffect(() => {
    if (hasRestoredRef.current) return;
    if (timestamps.length === 0) return;
    if (enteringLiveRef.current) {
      setCurrentIndex(timestamps.length - 1);
      enteringLiveRef.current = false;
      hasRestoredRef.current = true;
      return;
    }
    const savedTs = persisted.currentTimestamp;
    if (savedTs) {
      const idx = timestamps.indexOf(savedTs);
      if (idx >= 0) { setCurrentIndex(idx); hasRestoredRef.current = true; return; }
    }
    setCurrentIndex(timestamps.length - 1);
    hasRestoredRef.current = true;
  }, [timestamps, selectedDate]);

  useEffect(() => {
    if (liveMode && timestamps.length > 0 && !isPlaying) {
      setCurrentIndex(timestamps.length - 1);
    }
  }, [timestamps, liveMode, isPlaying]);

  useEffect(() => {
    if (currentIndex < 0) return;
    if (scrollRestoredRef.current) return;
    const savedY = localStorage.getItem(SCROLL_KEY);
    if (savedY) {
      requestAnimationFrame(() => {
        window.scrollTo({ top: parseInt(savedY, 10), behavior: 'instant' });
        localStorage.removeItem(SCROLL_KEY);
      });
    }
    scrollRestoredRef.current = true;
  }, [currentIndex]);

  useEffect(() => {
    if (!connected) setShowReconnectBanner(true);
    else { const t = setTimeout(() => setShowReconnectBanner(false), 2000); return () => clearTimeout(t); }
  }, [connected]);

  useEffect(() => {
    if (!lastMessage) return;

    if (lastMessage.type === 'tick') {
      const idx = lastMessage.data?.index_name || 'NIFTY';
      setLiveDataMap((prev) => ({
        ...prev,
        [idx]: { ...lastMessage.data, __receivedAtMs: Date.now() },
      }));
      if (lastMessage.data.market_open !== undefined) {
        setMarketOpenMap((prev) => ({ ...prev, [idx]: lastMessage.data.market_open }));
      }
      setWsErrorMap((prev) => ({ ...prev, [idx]: lastMessage.data.error || null }));
    }

    if (lastMessage.type === 'alert') {
      const alertData: AlertFiring = lastMessage.data;
      const alertKey = `${alertData.timestamp}|${alertData.rule_type}|${alertData.index_name}`;
      const processedKeys = processedAlertKeysRef.current;

      // Other dependencies in this effect (selected index, scope, settings)
      // can change while lastMessage still points at the same event. Handle
      // each alert once so unread counts, toasts and sounds are not duplicated.
      if (!processedKeys.has(alertKey)) {
        processedKeys.add(alertKey);
        if (processedKeys.size > 200) {
          const oldestKey = processedKeys.values().next().value;
          if (oldestKey) processedKeys.delete(oldestKey);
        }

        if (isTabInBackground()) {
          setUnseenAlertCount((c) => c + 1);
          const headline: TabAlertHeadline = {
            key: alertKey,
            title: makeTabAlertTitle(alertData.index_name, alertData.rule_name),
            timestamp: alertData.timestamp,
          };
          setTabAlertIndex(0);
          setTabAlertHeadlines((current) => [
            headline,
            ...current.filter((item) => item.key !== alertKey),
          ].slice(0, 5));
        } else {
          // Foreground alerts are immediately seen; persist that point-in-time
          // so the periodic history refresh does not resurrect them as unread.
          markTabAlertsRead();
        }

        if (alertScope === 'all' || alertData.index_name === selectedIndex) {
          const channels = alertData.channels_fired ?? [];
          if (channels.includes('toast')) {
            addToast(alertData);
          }
          if (channels.includes('sound') && alertSettings?.sound.master_enabled) {
            const ruleConfig = alertSettings?.rules.find((r) => r.rule_type === alertData.rule_type);
            const soundId = ruleConfig?.custom_sound_id || ruleConfig?.sound_choice || 'alert';
            const volume = (alertSettings.sound.volume_percent || 80) / 100;
            playAlertSound(soundId, volume);
          }
        }
      }
    }
  }, [lastMessage, selectedIndex, alertSettings, alertScope, addToast, playAlertSound, markTabAlertsRead]);

  useEffect(() => {
    if (isPlaying) {
      playTimerRef.current = setInterval(() => {
        setCurrentIndex((prev) => {
          if (prev >= timestamps.length - 1) { setIsPlaying(false); return prev; }
          return prev + 1;
        });
      }, 5000);
    }
    return () => { if (playTimerRef.current) clearInterval(playTimerRef.current); };
  }, [isPlaying, timestamps.length]);

  useEffect(() => {
    if (!isPlaying || timestamps.length === 0 || currentIndex < timestamps.length - 1) return;

    // Playback of a prior session must never change source to today's live feed.
    setIsPlaying(false);
    setLiveMode(canReturnToLive(
      true,
      selectedDate,
      getMarketDateIST(),
      marketOpen,
    ));
  }, [currentIndex, isPlaying, timestamps.length, marketOpen, selectedDate]);

  useEffect(() => {
    setCurrentIndex(-1); setIsPlaying(false); setSelectedStrike(null);
    hasRestoredRef.current = false; scrollRestoredRef.current = false;
  }, [selectedIndex]);

  const liveData = liveDataMap[selectedIndex];
  const hasLiveData = liveData && Array.isArray(liveData.options) && liveData.options.length > 0 && liveData.spot != null;
  // While the exchange is confirmed CLOSED, use the dated snapshot sequence
  // selected above (chain, slider, GEX and strike history stay in sync). The
  // /api/current last-known payload is an emergency fallback only.
  // An unconfirmed status never falls back to stale data.
  const displayData = liveMode
    ? (isClosedLiveView ? (snapshot ?? lastKnownSnapshot) :
       (isLiveSession && hasLiveData ? liveData : null))
    : snapshot;
  const wsError = wsErrorMap[selectedIndex] || null;

  // Freshness is based on source-tick ages from the backend, not the timestamp
  // attached when a cached/rebroadcast payload was assembled.
  const liveMessageAgeMs = typeof liveData?.__receivedAtMs === 'number'
    ? Math.max(0, now - liveData.__receivedAtMs)
    : Number.POSITIVE_INFINITY;
  // The receive-age term also catches a frozen WebSocket/broadcast path where
  // no new payload arrives to advance the backend's source-age measurements.
  const needsFuturesFreshness = !!liveData &&
    (liveData.instrument_kind === 'commodity' || liveData.futures != null);
  const feedAgeSeconds = (age: unknown): number | null =>
    typeof age === 'number' && Number.isFinite(age) && age >= 0 && Number.isFinite(liveMessageAgeMs)
      ? Math.max(0, age + liveMessageAgeMs / 1000)
      : null;
  const spotFeedAge = feedAgeSeconds(liveData?.spot_age_sec);
  const optionsFeedAge = feedAgeSeconds(liveData?.option_age_sec);
  const futuresFeedAge = feedAgeSeconds(liveData?.futures_age_sec);
  // Missing age telemetry is not proof that a source feed has stopped.
  // Report measured-old feeds as STALE, but keep missing measurements UNKNOWN.
  const requiredFeedAges = [
    spotFeedAge,
    optionsFeedAge,
    ...(needsFuturesFreshness ? [futuresFeedAge] : []),
  ];
  const hasStaleMarketSources = requiredFeedAges.some(
    (age) => age !== null && age * 1000 > STALE_AFTER_MS
  );
  const hasUnknownMarketSources = requiredFeedAges.some((age) => age === null);
  const hasFreshMarketSources = requiredFeedAges.length > 0 &&
    requiredFeedAges.every((age) => age !== null && age * 1000 <= STALE_AFTER_MS);
  const formatFeedAge = (age: number | null) => age === null ? 'Age unknown' : `${Math.round(age)}s`;
  const liveStatusLabel = resolveLiveStatus({
    liveMode,
    marketOpen,
    connected,
    hasLiveData: !!hasLiveData,
    hasFreshMarketSources,
    hasStaleMarketSources,
    hasUnknownMarketSources,
    hasError: !!wsError,
  });
  const isLiveDataStale = isLiveSession && liveStatusLabel === 'STALE';
  const isTrulyLive = liveStatusLabel === 'LIVE';
  // Wall watches are anchored against a fresh backend snapshot. Do not make
  // missing age telemetry alone disable the control: UNVERIFIED means the
  // freshness proof is incomplete, not that the live option chain is unusable.
  // Explicitly stale, disconnected, closed-session, or errored feeds remain
  // ineligible; the arm endpoint performs the final server-side validation.
  const canArmWallWatch = isLiveSession && connected &&
    !!hasLiveData && !hasStaleMarketSources && !wsError;

  const spot = displayData?.spot ?? null;
  const futuresSpread = displayData?.futures_spread ?? null;
  const spreadLabel = displayData?.spread_label ?? null;
  const maxPain = displayData?.max_pain ?? null;
  const gammaFlip = displayData?.gamma_flip ?? null;
  const timestamp = displayData?.timestamp ?? '';
  const options = displayData?.options ?? [];
  const instrumentTier = (displayData as any)?.tier ?? (selectedIndex === 'NIFTY' || selectedIndex === 'SENSEX' ? 1 : 2);


  const normalizedOptions = React.useMemo(() => {
    if (!options) return [];
    if (Array.isArray(options)) return options;
    const result: any[] = [];
    Object.entries(options).forEach(([strike, data]: [string, any]) => {
      if (data.CE) result.push({ strike: Number(strike), option_type: 'CE', oi: data.CE.oi ?? 0, oi_change: 0, oi_change_pct: data.CE.oi_change_pct ?? null, volume: data.CE.volume ?? 0, volume_valid: data.CE.volume_valid ?? false, source_updated_at: data.CE.source_updated_at ?? null, source_age_sec: data.CE.source_age_sec ?? null, ltp: data.CE.ltp ?? 0, iv: data.CE.iv, delta: data.CE.delta, gamma: data.CE.gamma, theta: data.CE.theta, vega: data.CE.vega, gex: data.CE.gex });
      if (data.PE) result.push({ strike: Number(strike), option_type: 'PE', oi: data.PE.oi ?? 0, oi_change: 0, oi_change_pct: data.PE.oi_change_pct ?? null, volume: data.PE.volume ?? 0, volume_valid: data.PE.volume_valid ?? false, source_updated_at: data.PE.source_updated_at ?? null, source_age_sec: data.PE.source_age_sec ?? null, ltp: data.PE.ltp ?? 0, iv: data.PE.iv, delta: data.PE.delta, gamma: data.PE.gamma, theta: data.PE.theta, vega: data.PE.vega, gex: data.PE.gex });
    });
    return result;
  }, [options]);

  // Live data requires verified feed provenance. Legacy replay snapshots
  // predate that flag, so replay uses the stored numeric volume with the same
  // >=2 cutoff. This restores saved GEX without relaxing live validation.
  const isSnapshotVolumeEligible = isLiveSession
    ? hasEligibleVolumeContract
    : hasStoredEligibleVolumeContract;
  const eligibleOptions = React.useMemo(
    () => (normalizedOptions as any[]).filter(isSnapshotVolumeEligible),
    [normalizedOptions, isLiveSession]
  );

  // Headline GEX metrics are reconstructed from eligible per-contract values
  // so replay doesn't reuse old snapshot aggregates containing volume 0 or 1.
  const eligibleGexSummary = React.useMemo(() => {
    if (eligibleOptions.length === 0) return { netGex: null as number | null, maxGexStrike: null as number | null };
    let netGex = 0;
    let largestAbsGex = 0;
    let maxGexStrike: number | null = null;
    for (const option of eligibleOptions) {
      const strike = Number(option.strike);
      const gex = Number(option.gex);
      if (!Number.isFinite(strike) || !Number.isFinite(gex)) continue;
      netGex += gex;
      if (Math.abs(gex) > largestAbsGex) {
        largestAbsGex = Math.abs(gex);
        maxGexStrike = strike;
      }
    }
    return { netGex, maxGexStrike };
  }, [eligibleOptions]);
  const netGex = eligibleGexSummary.netGex;
  const maxGexStrike = eligibleGexSummary.maxGexStrike;

  // Spot is deliberately not an input: price crossing a wall must never make
  // the GEX overlay jump to another strike.
  const { ceWall, peWall } = React.useMemo(
    () => computeOiWalls(eligibleOptions, isLiveSession ? 'live' : 'replay'),
    [eligibleOptions, isLiveSession]
  );

  // Live GEX bars use eligible contracts only; replay applies this same filter
  // to the selected historical snapshot's per-contract GEX values.
  const derivedGexByStrike = React.useMemo(() => {
    const byStrike: Record<number, { strike: number; ce_gex: number; pe_gex: number; net_gex: number }> = {};
    for (const option of eligibleOptions) {
      const strike = Number(option.strike);
      if (!Number.isFinite(strike)) continue;
      const point = byStrike[strike] ?? { strike, ce_gex: 0, pe_gex: 0, net_gex: 0 };
      const gex = Number(option.gex);
      const value = Number.isFinite(gex) ? gex : 0;
      if (option.option_type === 'CE') point.ce_gex = value;
      if (option.option_type === 'PE') point.pe_gex = value;
      point.net_gex = point.ce_gex + point.pe_gex;
      byStrike[strike] = point;
    }
    return Object.values(byStrike).sort((a, b) => a.strike - b.strike);
  }, [eligibleOptions]);
  const displayedGexByStrike = derivedGexByStrike;

  const handlePlay = useCallback(() => {
    if (currentIndex >= timestamps.length - 1) setCurrentIndex(0);
    setLiveMode(false); setIsPlaying(true);
  }, [currentIndex, timestamps.length]);

  const handlePause = useCallback(() => setIsPlaying(false), []);
  const handleSeek = useCallback((index: number) => {
    const isAtEnd = index >= 0 && timestamps.length > 0 && index === timestamps.length - 1;
    setLiveMode(canReturnToLive(isAtEnd, selectedDate, getMarketDateIST(), marketOpen));
    setIsPlaying(false);
    setCurrentIndex(index);
  }, [timestamps.length, marketOpen, selectedDate]);
  const handleRefresh = useCallback(() => window.location.reload(), []);
  const handleDateChange = useCallback((date: string) => { hasUserSelectedDateRef.current = true; setSelectedDate(date); setCurrentIndex(-1); setIsPlaying(false); setLiveMode(false); hasRestoredRef.current = false; scrollRestoredRef.current = false; }, []);
  const handleIndexChange = useCallback((index: string) => {
    hasUserSelectedDateRef.current = false;
    setSelectedIndex(index);
    setCurrentIndex(-1);
    setIsPlaying(false);
    setSelectedStrike(null);
    if (liveMode) {
      setSelectedDate(getMarketDateIST());
      enteringLiveRef.current = true;
    } else {
      enteringLiveRef.current = false;
    }
    hasRestoredRef.current = false;
    scrollRestoredRef.current = false;
  }, [liveMode]);
  const handleSelectStrike = useCallback((strike: number) => setSelectedStrike(strike), []);
  const handleFullModeChange = useCallback((v: boolean) => {
    setFullMode(v);
    setColumnVisibility(v ? { ...FULL_OPTION_CHAIN_COLUMNS } : { ...COMPACT_OPTION_CHAIN_COLUMNS });
  }, []);
  const handleColumnVisibilityChange = useCallback((next: OptionChainColumnVisibility) => setColumnVisibility(next), []);
  const toggleLiveMode = useCallback(() => {
    hasUserSelectedDateRef.current = false;
    setLiveMode((prev) => {
      const next = !prev;
      if (next) { setIsPlaying(false); setSelectedDate(getMarketDateIST()); setCurrentIndex(-1); enteringLiveRef.current = true; hasRestoredRef.current = false; scrollRestoredRef.current = false; }
      return next;
    });
  }, []);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement || e.target instanceof HTMLSelectElement) return;
      if ((e.ctrlKey || e.metaKey) && e.key === ',') {
        e.preventDefault();
        setShowSettings((s) => !s);
        return;
      }
      if (e.key === 'l' || e.key === 'L') {
        e.preventDefault();
        toggleLiveMode();
      }
      if (e.key === 'End') {
        e.preventDefault();
        if (timestamps.length > 0) {
          handleSeek(timestamps.length - 1);
        }
      }
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [timestamps.length, toggleLiveMode, handleSeek]);

  const atmStrike = React.useMemo(() => {
    const payloadAtm = (displayData as any)?.atm ?? null;
    if (payloadAtm != null) return payloadAtm;
    if (!spot || normalizedOptions.length === 0) return null;
    const strikes = [...new Set(normalizedOptions.map((o: any) => o.strike))].sort((a: number, b: number) => a - b);
    return strikes.reduce((closest: number, s: number) => Math.abs(s - spot) < Math.abs(closest - spot) ? s : closest);
  }, [spot, normalizedOptions, displayData]);

  const refreshUnseenCount = useCallback(async () => {
    const today = getMarketDateIST();
    try {
      const res = await fetch(`/api/alerts/history?date=${today}&page_size=200`);
      if (!res.ok) return;
      const data = await res.json();
      const entries = data.entries || [];

      // Read the timestamp after the request completes. If the user returned
      // to this tab while the request was in flight, the activation timestamp
      // wins and older alerts are not incorrectly shown as unread.
      const lastOpened = getLastOpenedHistory();
      const lastOpenedDate = lastOpened ? new Date(lastOpened) : null;
      const unseenEntries = entries
        .filter((entry: any) => !lastOpenedDate || new Date(entry.timestamp) > lastOpenedDate)
        .sort((a: any, b: any) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime());

      if (!isTabInBackground()) {
        setUnseenAlertCount(0);
        setTabAlertHeadlines([]);
        setTabAlertIndex(0);
        return;
      }

      const refreshedHeadlines: TabAlertHeadline[] = unseenEntries.slice(0, 5).map((entry: any) => ({
        key: `${entry.timestamp}|${entry.rule_type}|${entry.index_name}`,
        title: makeTabAlertTitle(entry.index_name, entry.rule_name),
        timestamp: entry.timestamp,
      }));
      // The history API can lag the live WebSocket event briefly. Merge both
      // sources so a refresh cannot temporarily erase a just-arrived alert.
      setUnseenAlertCount((current) => Math.max(current, unseenEntries.length));
      setTabAlertHeadlines((current) => {
        const byKey = new Map<string, TabAlertHeadline>();
        [...refreshedHeadlines, ...current].forEach((item) => byKey.set(item.key, item));
        return [...byKey.values()]
          .sort((a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime())
          .slice(0, 5);
      });
      setTabAlertIndex(0);
    } catch {}
  }, []);

  const handleTestToast = useCallback(() => {
    addToast({
      timestamp: new Date().toISOString(),
      index_name: selectedIndex,
      rule_type: 'atm_negative_gex_oi_wall',
      rule_name: 'ATM + Negative GEX + OI Wall',
      spot: spot ?? 25142.35,
      atm_strike: atmStrike ?? 25150,
      max_ce_oi_strike: atmStrike ?? 25150,
      max_pe_oi_strike: atmStrike ? atmStrike - 150 : 25000,
      max_negative_gex_strike: atmStrike ?? 25150,
      net_gex: netGex ?? -1250000,
      channels_fired: ['toast', 'sound', 'telegram'],
    });
  }, [addToast, selectedIndex, spot, atmStrike, netGex]);

  useEffect(() => {
    refreshUnseenCount();
    const interval = setInterval(refreshUnseenCount, 60000);
    return () => clearInterval(interval);
  }, [refreshUnseenCount]);

  const toastDuration = alertSettings?.toast_duration_ms ?? 6000;

  if (isMobile) {
    return (
      <MobileApp
        connected={connected}
        lastMessage={lastMessage}
        lastKnownSnapshot={lastKnownSnapshot}
        marketOpen={marketOpen}
        toasts={toasts}
        removeToast={removeToast}
        onInstrumentChange={(name) => setSelectedIndex(name)}
      />
    );
  }

  return (
    <div className="min-h-screen bg-terminal-bg">
      <AlertToastContainer alerts={toasts} onDismiss={removeToast} duration={toastDuration} />

      {showReconnectBanner && (
        <div className="bg-amber-900/40 border-b border-amber-700/50 px-4 py-1.5 flex items-center justify-center gap-2">
          <WifiOff className="w-3.5 h-3.5 text-amber-400" />
          <span className="text-xs font-mono text-amber-300">
            {connected ? 'Reconnected — resuming live data...' : 'Connection lost — replay data is cached. Reconnecting...'}
          </span>
        </div>
      )}

      {!marketOpen && (
        <div className="bg-slate-800/50 border-b border-slate-700/50 px-4 py-1.5 flex items-center justify-center gap-2">
          <Info className="w-3.5 h-3.5 text-slate-400" />
          <span className="text-xs font-mono text-slate-400">
            {marketStatus?.market_open === false
              ? `${marketStatus.reason || 'Market closed'} — showing the latest available snapshots.`
              : 'Checking official exchange session status…'}
          </span>
        </div>
      )}
      {wsError && liveMode && marketOpen && (
        <div className="bg-red-900/30 border-b border-red-700/50 px-4 py-1.5 flex items-center justify-center gap-2">
          <AlertTriangle className="w-3.5 h-3.5 text-red-400" />
          <span className="text-xs font-mono text-red-300">{wsError}</span>
        </div>
      )}

      <div className="border-b border-terminal-border bg-terminal-panel px-3 sm:px-4 py-2 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 sm:gap-0">
        <div className="flex items-center gap-2 flex-wrap">
          <img src="/options-chain.svg" alt="" aria-hidden="true" className="h-6 w-6 shrink-0" />
          <h1 className="text-sm font-bold tracking-wide">
            <span className="sm:hidden">{selectedIndex} Dashboard</span>
            <span className="hidden sm:inline">{selectedIndex} Option Chain Replay Dashboard</span>
          </h1>
          <span className={`text-[10px] font-mono px-2 py-0.5 rounded shrink-0 ${connected ? 'bg-terminal-pe/20 text-terminal-pe' : 'bg-terminal-ce/20 text-terminal-ce'}`}>
            <span className="sm:hidden">{connected ? 'WS' : '—'}</span>
            <span className="hidden sm:inline">{connected ? 'WS Connected' : 'WS Disconnected'}</span>
          </span>
        </div>
        <div className="flex items-center gap-2">
          <button onClick={() => { setShowAlertHistory(true); markTabAlertsRead(); }} className="relative flex items-center gap-1.5 px-3 py-1.5 rounded text-xs font-mono bg-terminal-bg text-terminal-muted hover:text-terminal-text transition-colors">
            <Bell className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">History</span>
            {unseenAlertCount > 0 && (
              <span className="absolute -top-1.5 -right-1.5 min-w-[16px] h-4 px-1 bg-red-500 text-white text-[9px] font-bold rounded-full flex items-center justify-center border border-terminal-bg">
                {unseenAlertCount > 99 ? '99+' : unseenAlertCount}
              </span>
            )}
          </button>
          <button onClick={() => setShowSettings(true)} className="flex items-center gap-1.5 px-3 py-1.5 rounded text-xs font-mono bg-terminal-bg text-terminal-muted hover:text-terminal-text transition-colors">
            <Settings className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">Settings</span>
          </button>
          {/* Mode control stays independent from feed health. A stale feed must
              never replace the LIVE/REPLAY mode label or change its action. */}
          <button
            type="button"
            onClick={toggleLiveMode}
            aria-pressed={liveMode}
            aria-label={liveMode ? 'Switch to replay mode' : 'Switch to live mode'}
            title={liveMode ? 'Live mode selected — click to switch to replay' : 'Replay mode selected — click to return to live'}
            className={`flex items-center gap-1.5 px-3 py-1.5 rounded text-xs font-mono font-semibold transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-terminal-atm ${
              liveMode
                ? 'bg-terminal-pe/20 text-terminal-pe hover:bg-terminal-pe/30'
                : 'bg-terminal-atm/15 text-terminal-atm hover:bg-terminal-atm/25'
            }`}
          >
            <span className={`w-1.5 h-1.5 rounded-full ${liveMode ? 'bg-terminal-pe animate-pulse' : 'bg-terminal-atm'}`} />
            {liveMode ? 'LIVE' : 'REPLAY'}
          </button>
          {liveMode && (
            <div className="relative" ref={feedDetailsRef}>
              <button
                type="button"
                onClick={() => setShowFeedDetails((open) => !open)}
                aria-expanded={showFeedDetails}
                aria-controls="live-feed-details"
                aria-label={`Feed status: ${liveStatusLabel}. Open feed details`}
                title={liveStatusLabel === 'UNVERIFIED'
                  ? 'Source age telemetry is unavailable; values may still be updating'
                  : 'Show market feed freshness details'}
                className={`flex items-center gap-1.5 px-2 py-1.5 rounded text-[10px] font-mono font-semibold transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-terminal-atm ${
                  liveStatusLabel === 'LIVE'
                    ? 'bg-terminal-pe/10 text-terminal-pe hover:bg-terminal-pe/20'
                    : liveStatusLabel === 'STALE'
                      ? 'bg-amber-500/15 text-amber-400 hover:bg-amber-500/25'
                      : liveStatusLabel === 'NO FEED'
                        ? 'bg-terminal-ce/15 text-terminal-ce hover:bg-terminal-ce/25'
                        : 'bg-terminal-bg text-terminal-muted hover:text-terminal-text'
                }`}
              >
                <span className={`w-1.5 h-1.5 rounded-full ${
                  liveStatusLabel === 'LIVE'
                    ? 'bg-terminal-pe'
                    : liveStatusLabel === 'STALE'
                      ? 'bg-amber-400'
                      : liveStatusLabel === 'NO FEED'
                        ? 'bg-terminal-ce'
                        : 'bg-terminal-muted'
                }`} />
                {liveStatusLabel === 'LIVE' ? 'FEED OK' : liveStatusLabel}
                <ChevronDown className={`w-3 h-3 transition-transform ${showFeedDetails ? 'rotate-180' : ''}`} />
              </button>

              {showFeedDetails && (
                <div
                  id="live-feed-details"
                  role="dialog"
                  aria-label="Live market feed details"
                  className="absolute right-0 top-full z-50 mt-2 w-64 rounded-md border border-terminal-border bg-terminal-panel shadow-xl"
                >
                  <div className="flex items-center justify-between border-b border-terminal-border px-3 py-2">
                    <span className="text-[10px] font-mono font-bold uppercase tracking-wider text-terminal-text">Feed health</span>
                    <span className="text-[9px] font-mono text-terminal-muted">75s limit</span>
                  </div>
                  <div className="space-y-2 px-3 py-2.5">
                    {[
                      { label: 'Spot', age: spotFeedAge },
                      { label: 'Options', age: optionsFeedAge },
                      ...(needsFuturesFreshness ? [{ label: 'Futures', age: futuresFeedAge }] : []),
                    ].map((feed) => {
                      const fresh = feed.age !== null && feed.age * 1000 <= STALE_AFTER_MS;
                      const status = feed.age === null ? 'UNMEASURED' : fresh ? 'FRESH' : 'STALE';
                      const statusColor = feed.age === null
                        ? 'text-terminal-muted'
                        : fresh ? 'text-terminal-pe' : 'text-amber-400';
                      return (
                        <div key={feed.label} className="flex items-center justify-between gap-3">
                          <span className="text-[11px] font-mono text-terminal-muted">{feed.label}</span>
                          <span className={`text-[10px] font-mono tabular-nums ${statusColor}`}>
                            {formatFeedAge(feed.age)}
                          </span>
                          <span className={`w-20 text-right text-[9px] font-mono font-bold ${statusColor}`}>
                            {status}
                          </span>
                        </div>
                      );
                    })}
                    <div className="flex items-center justify-between border-t border-terminal-border pt-2">
                      <span className="text-[11px] font-mono text-terminal-muted">WebSocket</span>
                      <span className={`text-[10px] font-mono font-bold ${connected ? 'text-terminal-pe' : 'text-terminal-ce'}`}>
                        {connected ? 'CONNECTED' : 'DISCONNECTED'}
                      </span>
                    </div>
                    {wsError && (
                      <div className="rounded bg-terminal-ce/10 px-2 py-1.5 text-[10px] leading-relaxed text-terminal-ce break-words">
                        {wsError}
                      </div>
                    )}
                    {!marketOpen && (
                      <p className="text-[10px] leading-relaxed text-terminal-muted">
                        Market is closed. Feed ages show when the last ticks were received.
                      </p>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="p-2 sm:p-3 space-y-2 sm:space-y-3">
        <ReplayPreviewProvider resetKey={`${selectedDate}|${selectedIndex}|${liveMode ? 'live' : 'replay'}`}>
          <MarketTimer
            mode={liveMode ? 'live' : 'replay'}
            referenceTimestamp={currentTimestamp ?? (displayData as any)?.timestamp ?? null}
            sessionHours={sessionHours}
            instrumentKind={indexKinds[selectedIndex]}
            marketOpen={marketOpen}
          />
          <AnalyticsHeader indexName={selectedIndex} isFetching={snapshotLoading} spot={spot} futuresSpread={futuresSpread} spreadLabel={spreadLabel} maxGexStrike={maxGexStrike} maxPain={maxPain} gammaFlip={gammaFlip} timestamp={timestamp} isLive={isTrulyLive} isStale={isLiveDataStale}>
            {(!liveMode || isTrulyLive) && (
              <BuildupCard indexName={selectedIndex} date={selectedDate} live={isLiveSession} timestamp={currentTimestamp || undefined} embedded />
            )}
          </AnalyticsHeader>
          <ReplayControls timestamps={timestamps} currentIndex={currentIndex} isFetching={snapshotLoading} isPlaying={isPlaying} onPlay={handlePlay} onPause={handlePause} onSeek={handleSeek} onRefresh={handleRefresh} selectedDate={selectedDate} onDateChange={handleDateChange} selectedIndex={selectedIndex} onIndexChange={handleIndexChange} availableDates={availableDates} sessionHours={sessionHours} />
        </ReplayPreviewProvider>
        <OptionChain
          options={normalizedOptions} spot={spot} maxPain={maxPain} gammaFlip={gammaFlip}
          columnVisibility={columnVisibility} highlightHighestVolume={highlightHighestVolume}
          hideZeroVolumeStrikes={hideZeroVolumeStrikes}
          selectedStrike={selectedStrike} onSelectStrike={handleSelectStrike}
          buildupDate={selectedDate} buildupTimestamp={!isLiveSession ? (currentTimestamp || undefined) : undefined}
          indexName={selectedIndex} timestamp={timestamp} historyDate={selectedDate} liveMode={isLiveSession} canArm={canArmWallWatch}
          isLoading={!isLiveSession && (timestampsLoading || (timestamps.length > 0 && currentTimestamp == null) || snapshotLoading)}
          emptyTitle={isLiveSession
            ? 'Waiting for live option data'
            : isClosedLiveView
              ? (timestamps.length === 0 ? 'No stored snapshots available' : 'Market closed')
              : !liveMode
                ? (timestamps.length === 0 ? 'No snapshots for selected date' : 'Historical snapshot unavailable')
                : 'Checking market status'}
          emptyDescription={isClosedLiveView
            ? 'The exchange has confirmed that the market is closed. The dashboard is showing the newest persisted trading session.'
            : !liveMode
              ? (timestamps.length === 0
                ? `No saved snapshots were recorded for ${selectedDate}. Choose a highlighted date or return to LIVE.`
                : 'The selected historical snapshot could not be loaded. Try another timestamp or refresh.')
              : 'The dashboard is checking the exchange session before selecting live or historical data.'}
          emptyFootnote={!isLiveSession
            ? 'Closed-market and replay views use persisted snapshots; missing market data is never fabricated.'
            : 'Check backend logs and the Angel One connection before changing credentials.'}
        />
        <WallMovementHistory
          date={selectedDate}
          indexName={selectedIndex}
          liveMode={isLiveSession}
          asOfTimestamp={!isLiveSession ? currentTimestamp : null}
        />
        {instrumentTier === 1 && (
          <GexChart data={displayedGexByStrike} atmStrike={atmStrike} maxPain={maxPain} gammaFlip={gammaFlip}
                    ceWall={ceWall} peWall={peWall} indexName={selectedIndex} timestamp={timestamp} />
        )}
        <StrikeChart data={strikeHistory} strike={selectedStrike ?? 0} indexName={selectedIndex} timestamp={timestamp} />
        {instrumentTier === 1 && (
          <NetGexChart data={gexHistory} indexName={selectedIndex} timestamp={timestamp} />
        )}
      </div>

      {showSettings && (
        <SettingsModal
          onClose={() => setShowSettings(false)}
          fullMode={fullMode}
          onFullModeChange={handleFullModeChange}
          columnVisibility={columnVisibility}
          onColumnVisibilityChange={handleColumnVisibilityChange}
          highlightHighestVolume={highlightHighestVolume}
          onHighlightHighestVolumeChange={setHighlightHighestVolume}
          hideZeroVolumeStrikes={hideZeroVolumeStrikes}
          onHideZeroVolumeStrikesChange={setHideZeroVolumeStrikes}
          onTestToast={handleTestToast}
        />
      )}

      {showAlertHistory && (
        <div className="fixed inset-0 z-50 flex items-start justify-center pt-4 sm:pt-8 px-2 sm:px-4">
          <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={() => setShowAlertHistory(false)} />
          <div className="relative w-full max-w-5xl max-h-[90vh] overflow-y-auto terminal-panel">
            <div className="sticky top-0 bg-terminal-panel border-b border-terminal-border px-4 py-2 flex items-center justify-between z-10">
              <span className="text-sm font-bold">Alert History</span>
              <button onClick={() => setShowAlertHistory(false)} className="p-1 rounded hover:bg-white/10 text-terminal-muted">
                <X className="w-4 h-4" />
              </button>
            </div>
            <AlertHistoryPanel
              indexName={selectedIndex}
              onNavigate={(sym) => { setShowAlertHistory(false); handleIndexChange(sym); }}
            />
          </div>
        </div>
      )}
    </div>
  );
}

export default App;
