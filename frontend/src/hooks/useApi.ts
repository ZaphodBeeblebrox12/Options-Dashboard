import { useState, useEffect, useCallback, useRef } from 'react';

const API_BASE = '';

// ── Simple in-memory cache for replay mode ─────────────────────
const _cache: Record<string, { data: any; ts: number }> = {};
const CACHE_TTL_MS = 60_000;

function _cacheKey(endpoint: string) {
  return endpoint;
}

function _getCached(endpoint: string) {
  const entry = _cache[_cacheKey(endpoint)];
  if (!entry) return null;
  if (Date.now() - entry.ts > CACHE_TTL_MS) {
    delete _cache[_cacheKey(endpoint)];
    return null;
  }
  return entry.data;
}

function _setCached(endpoint: string, data: any) {
  _cache[_cacheKey(endpoint)] = { data, ts: Date.now() };
}

export function useApi() {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchJson = useCallback(async (endpoint: string, signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_BASE}${endpoint}`, { signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      return data;
    } catch (e: any) {
      if (e.name === 'AbortError') return null;
      setError(e.message);
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  return { fetchJson, loading, error };
}

// ── useSnapshots ───────────────────────────────────────────────
export function useSnapshots(date: string, index: string, liveMode: boolean) {
  const [timestampState, setTimestampState] = useState<{
    key: string;
    data: string[];
    loading: boolean;
  }>({ key: '', data: [], loading: true });
  const { fetchJson } = useApi();
  const lastGoodRef = useRef<{ key: string; data: string[] } | null>(null);
  const requestKey = date && index ? `${date}|${index}` : '';

  useEffect(() => {
    if (!requestKey) {
      setTimestampState({ key: '', data: [], loading: false });
      return;
    }

    let active = true;
    const key = requestKey;

    // A new date/index must stay in a loading state until its timestamp list
    // has resolved. Keep already-loaded data in place during same-key refreshes.
    setTimestampState((current) => current.key === key
      ? current
      : { key, data: [], loading: true });

    const load = () => {
      fetchJson(`/api/snapshots?date=${encodeURIComponent(date)}&index=${encodeURIComponent(index)}`).then((data) => {
        if (!active) return;

        if (Array.isArray(data?.timestamps)) {
          const next = { key, data: data.timestamps as string[], loading: false };
          setTimestampState(next);
          lastGoodRef.current = { key, data: next.data };
        } else if (lastGoodRef.current?.key === key) {
          setTimestampState({ key, data: lastGoodRef.current.data, loading: false });
        } else {
          setTimestampState((current) => current.key === key
            ? { ...current, loading: false }
            : { key, data: [], loading: false });
        }
      });
    };

    load();
    const interval = liveMode ? window.setInterval(load, 30000) : null;
    return () => {
      active = false;
      if (interval != null) window.clearInterval(interval);
    };
  }, [date, index, requestKey, fetchJson, liveMode]);

  const matchesCurrentRequest = timestampState.key === requestKey;
  return {
    timestamps: matchesCurrentRequest ? timestampState.data : [],
    isLoading: Boolean(requestKey && (!matchesCurrentRequest || timestampState.loading)),
  };
}

// ── useSnapshot ────────────────────────────────────────────────
// CRITICAL FIX: keyed fallback so a failed seek to a new timestamp
// does not show the previous timestamp's data.
export function useSnapshot(timestamp: string | null, index: string, _liveMode: boolean) {
  const [snapshotEntry, setSnapshotEntry] = useState<{ key: string; data: any } | null>(null);
  const [loadState, setLoadState] = useState<{ key: string | null; loading: boolean }>({
    key: null,
    loading: false,
  });
  const lastGoodRef = useRef<{ key: string; data: any } | null>(null);

  const fetchJson = useCallback(async (endpoint: string, signal?: AbortSignal) => {
    try {
      const res = await fetch(`${API_BASE}${endpoint}`, { signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return await res.json();
    } catch (e: any) {
      if (e.name === 'AbortError') return null;
      return null;
    }
  }, []);

  const currentEndpoint = timestamp && index
    ? `/api/snapshot/${encodeURIComponent(timestamp)}?index=${index}`
    : null;

  // Resolve a cached snapshot during render so a cache hit never flashes a
  // loading or unavailable state between timestamp changes.
  const cachedSnapshot = currentEndpoint ? _getCached(currentEndpoint) : null;

  useEffect(() => {
    if (!currentEndpoint) {
      setLoadState({ key: null, loading: false });
      return;
    }

    const controller = new AbortController();
    const cached = _getCached(currentEndpoint);
    if (cached) {
      setSnapshotEntry({ key: currentEndpoint, data: cached });
      lastGoodRef.current = { key: currentEndpoint, data: cached };
      setLoadState({ key: currentEndpoint, loading: false });
      return () => controller.abort();
    }

    // Store the request key with its loading state. The returned loading flag
    // can therefore reflect a newly selected timestamp on its first render.
    setLoadState({ key: currentEndpoint, loading: true });
    fetchJson(currentEndpoint, controller.signal).then((data) => {
      // An older, aborted seek must not clear the loading state for a newer one.
      if (controller.signal.aborted) return;

      if (data) {
        _setCached(currentEndpoint, data);
        lastGoodRef.current = { key: currentEndpoint, data };
        setSnapshotEntry({ key: currentEndpoint, data });
      } else if (lastGoodRef.current?.key === currentEndpoint) {
        // Same endpoint failed (e.g. network hiccup while already viewing this ts)
        setSnapshotEntry({ key: currentEndpoint, data: lastGoodRef.current.data });
      }

      setLoadState({ key: currentEndpoint, loading: false });
    });

    return () => controller.abort();
  }, [currentEndpoint, fetchJson]);

  const snapshot = currentEndpoint && snapshotEntry?.key === currentEndpoint
    ? snapshotEntry.data
    : cachedSnapshot;
  const hasSnapshot = snapshot !== null && snapshot !== undefined;
  const isLoading = Boolean(
    currentEndpoint &&
    !hasSnapshot &&
    (loadState.key !== currentEndpoint || loadState.loading)
  );

  return { snapshot, isLoading };
}

// ── useGexHistory ──────────────────────────────────────────────
export function useGexHistory(date: string, index: string, liveMode: boolean) {
  const [data, setData] = useState<any[]>([]);
  const { fetchJson } = useApi();
  const lastGoodRef = useRef<{ key: string; data: any[] } | null>(null);

  useEffect(() => {
    if (!date || !index) return;
    const key = `${date}|${index}`;

    const load = () => {
      fetchJson(`/api/gex-history?date=${date}&index=${index}`).then((res) => {
        if (res?.timeseries) {
          setData(res.timeseries);
          lastGoodRef.current = { key, data: res.timeseries };
        } else if (lastGoodRef.current?.key === key) {
          setData(lastGoodRef.current.data);
        }
      });
    };

    load();
    if (!liveMode) return;
    const interval = setInterval(load, 30000);
    return () => clearInterval(interval);
  }, [date, index, fetchJson, liveMode]);

  return data;
}

// ── useStrikeHistory ───────────────────────────────────────────
export function useStrikeHistory(strike: number | null, date: string, index: string, liveMode: boolean) {
  const [data, setData] = useState<any[]>([]);
  const { fetchJson } = useApi();
  const abortRef = useRef<AbortController | null>(null);
  const lastGoodRef = useRef<{ key: string; data: any[] } | null>(null);

  useEffect(() => {
    if (!strike || !date || !index) return;
    const key = `${strike}|${date}|${index}`;

    if (abortRef.current) {
      abortRef.current.abort();
    }
    abortRef.current = new AbortController();

    const load = () => {
      fetchJson(`/api/history/${strike}?date=${date}&index=${index}`, abortRef.current?.signal).then((res) => {
        if (res?.timeseries) {
          setData(res.timeseries);
          lastGoodRef.current = { key, data: res.timeseries };
        } else if (lastGoodRef.current?.key === key) {
          setData(lastGoodRef.current.data);
        }
      });
    };

    load();
    if (!liveMode) return;
    const interval = setInterval(load, 30000);
    return () => {
      clearInterval(interval);
      abortRef.current?.abort();
    };
  }, [strike, date, index, fetchJson, liveMode]);

  return data;
}

// ── useGexByStrike ─────────────────────────────────────────────
export function useGexByStrike(timestamp: string | null, index: string, liveMode: boolean) {
  const [data, setData] = useState<any[]>([]);
  const { fetchJson } = useApi();
  const abortRef = useRef<AbortController | null>(null);
  const lastGoodRef = useRef<{ key: string; data: any[] } | null>(null);

  useEffect(() => {
    if (!timestamp || !index) return;

    if (abortRef.current) {
      abortRef.current.abort();
    }
    abortRef.current = new AbortController();

    const endpoint = `/api/gex-by-strike?timestamp=${encodeURIComponent(timestamp)}&index=${index}`;

    const cached = _getCached(endpoint);
    if (cached) {
      setData(cached);
      lastGoodRef.current = { key: endpoint, data: cached };
      return;
    }

    fetchJson(endpoint, abortRef.current.signal).then((res) => {
      if (res) {
        _setCached(endpoint, res);
        lastGoodRef.current = { key: endpoint, data: res };
        setData(res);
      } else if (lastGoodRef.current?.key === endpoint) {
        setData(lastGoodRef.current.data);
      }
    });

    if (!liveMode) return;
    const interval = setInterval(() => {
      fetchJson(endpoint).then((res) => {
        if (res) {
          _setCached(endpoint, res);
          lastGoodRef.current = { key: endpoint, data: res };
          setData(res);
        } else if (lastGoodRef.current?.key === endpoint) {
          setData(lastGoodRef.current.data);
        }
      });
    }, 30000);

    return () => {
      clearInterval(interval);
      abortRef.current?.abort();
    };
  }, [timestamp, index, fetchJson, liveMode]);

  return data;
}


// ── useMarketStatus ────────────────────────────────────────────
// The backend is authoritative, including explicitly configured special
// weekend/holiday sessions. null means the exchange status is not confirmed.
export interface MarketStatus {
  index_name: string;
  market_open: boolean;
  reason: string;
  session_hours?: [string, string];
  special_session?: boolean;
  live_available?: boolean;
  timestamp?: string;
}

export function useMarketStatus(index: string) {
  const [state, setState] = useState<{ key: string; data: MarketStatus | null }>({
    key: '',
    data: null,
  });

  useEffect(() => {
    if (!index) return;
    let active = true;
    const load = async () => {
      try {
        const res = await fetch(`/api/market-status?index=${encodeURIComponent(index)}`);
        if (!res.ok) return;
        const data = await res.json();
        if (active && typeof data?.market_open === 'boolean') {
          setState({ key: index, data });
        }
      } catch {
        // Retain the last confirmed exchange status through transient failures.
      }
    };

    load();
    const interval = window.setInterval(load, 15_000);
    return () => {
      active = false;
      window.clearInterval(interval);
    };
  }, [index]);

  return state.key === index ? state.data : null;
}

// ── useLastKnownSnapshot ───────────────────────────────────────
// Reads /api/current only when LIVE mode is outside the instrument session.
// The endpoint prefers an in-memory snapshot and falls back to the newest
// persisted DB snapshot. The UI must continue to label this data as CLOSED.
export function useLastKnownSnapshot(index: string, enabled: boolean) {
  const [snapshot, setSnapshot] = useState<any>(null);

  useEffect(() => {
    if (!index || !enabled) {
      setSnapshot(null);
      return;
    }

    let active = true;
    const load = async () => {
      try {
        const res = await fetch(`/api/current?index=${encodeURIComponent(index)}`);
        if (res.status === 404) {
          if (active) setSnapshot(null);
          return;
        }
        if (!res.ok) return;
        const data = await res.json();
        if (active) setSnapshot(data && Array.isArray(data.options) ? data : null);
      } catch {
        // Preserve the last successful snapshot through a transient API error.
      }
    };

    load();
    const interval = window.setInterval(load, 60_000);
    return () => {
      active = false;
      window.clearInterval(interval);
    };
  }, [index, enabled]);

  return snapshot;
}

// ── useAvailableDates ──────────────────────────────────────────
export function useAvailableDates(index: string, liveMode: boolean) {
  const [dateState, setDateState] = useState<{ key: string; data: string[] }>({ key: '', data: [] });
  const { fetchJson } = useApi();
  const lastGoodRef = useRef<{ key: string; data: string[] } | null>(null);

  useEffect(() => {
    if (!index) return;
    const key = index;

    const load = () => {
      fetchJson(`/api/available-dates?index=${index}`).then((res) => {
        if (res?.dates) {
          setDateState({ key, data: res.dates });
          lastGoodRef.current = { key, data: res.dates };
        } else if (lastGoodRef.current?.key === key) {
          setDateState({ key, data: lastGoodRef.current.data });
        }
      });
    };

    load();
    if (!liveMode) return;
    const interval = setInterval(load, 60000);
    return () => clearInterval(interval);
  }, [index, fetchJson, liveMode]);

  return dateState.key === index ? dateState.data : [];
}
