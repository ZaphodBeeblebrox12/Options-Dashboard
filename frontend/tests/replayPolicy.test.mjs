import test from 'node:test';
import assert from 'node:assert/strict';
import { canReturnToLive, isSourceFresh, resolveLiveStatus } from '../src/replayPolicy.js';

test('finishing a historical day never switches to live when the market is open today', () => {
  assert.equal(canReturnToLive(true, '2026-10-27', '2026-10-29', true), false);
});

test('finishing the current date returns to live only when the market is open', () => {
  assert.equal(canReturnToLive(true, '2026-10-29', '2026-10-29', true), true);
  assert.equal(canReturnToLive(true, '2026-10-29', '2026-10-29', false), false);
});

test('seeking before the final snapshot never switches to live', () => {
  assert.equal(canReturnToLive(false, '2026-10-29', '2026-10-29', true), false);
});

test('a fresh payload timestamp does not hide an old source tick', () => {
  assert.equal(isSourceFresh(80, 0, 75_000), false);
  assert.equal(isSourceFresh(40, 36_000, 75_000), false);
  assert.equal(isSourceFresh(20, 10_000, 75_000), true);
});

test('missing or invalid source ages are never treated as fresh', () => {
  assert.equal(isSourceFresh(null, 0, 75_000), false);
  assert.equal(isSourceFresh(Number.NaN, 0, 75_000), false);
  assert.equal(isSourceFresh(1, Number.POSITIVE_INFINITY, 75_000), false);
  assert.equal(isSourceFresh(-1, 0, 75_000), false);
});

test('replay status takes precedence over live connection state', () => {
  assert.equal(resolveLiveStatus({
    liveMode: false,
    marketOpen: true,
    connected: true,
    hasLiveData: true,
    hasFreshMarketSources: true,
    hasError: false,
  }), 'REPLAY');
});

test('a connected WebSocket with a measured stale source is never labelled live', () => {
  assert.equal(resolveLiveStatus({
    liveMode: true,
    marketOpen: true,
    connected: true,
    hasLiveData: true,
    hasFreshMarketSources: false,
    hasStaleMarketSources: true,
    hasUnknownMarketSources: false,
    hasError: false,
  }), 'STALE');
});

test('missing feed is distinct from a stale feed', () => {
  const common = { liveMode: true, marketOpen: true, hasFreshMarketSources: false, hasError: false };
  assert.equal(resolveLiveStatus({ ...common, connected: false, hasLiveData: false }), 'NO FEED');
  assert.equal(resolveLiveStatus({ ...common, connected: true, hasLiveData: false }), 'NO FEED');
});

test('market closed is not reported as live or stale', () => {
  assert.equal(resolveLiveStatus({
    liveMode: true,
    marketOpen: false,
    connected: true,
    hasLiveData: true,
    hasFreshMarketSources: false,
    hasError: false,
  }), 'CLOSED');
});


test('missing source-age telemetry is unverified, not falsely stale', () => {
  assert.equal(resolveLiveStatus({
    liveMode: true,
    marketOpen: true,
    connected: true,
    hasLiveData: true,
    hasFreshMarketSources: false,
    hasStaleMarketSources: false,
    hasUnknownMarketSources: true,
    hasError: false,
  }), 'UNVERIFIED');
});

test('a measured old source remains stale even when another source age is unknown', () => {
  assert.equal(resolveLiveStatus({
    liveMode: true,
    marketOpen: true,
    connected: true,
    hasLiveData: true,
    hasFreshMarketSources: false,
    hasStaleMarketSources: true,
    hasUnknownMarketSources: true,
    hasError: false,
  }), 'STALE');
});

test('initial replay falls back from today to the latest available trading date', async () => {
  const { resolveInitialReplayDate } = await import('../src/replayPolicy.js');
  assert.equal(
    resolveInitialReplayDate('2026-11-18', ['2026-11-17', '2026-11-16']),
    '2026-11-17'
  );
});

test('initial replay keeps the selected date when snapshots exist', async () => {
  const { resolveInitialReplayDate } = await import('../src/replayPolicy.js');
  assert.equal(
    resolveInitialReplayDate('2026-11-17', ['2026-11-17', '2026-11-16']),
    null
  );
});

test('initial replay does not silently replace an explicitly selected date', async () => {
  const { resolveInitialReplayDate } = await import('../src/replayPolicy.js');
  assert.equal(
    resolveInitialReplayDate('2026-11-18', ['2026-11-17', '2026-11-16'], true),
    null
  );
});

test('initial replay remains empty when an instrument has no stored dates', async () => {
  const { resolveInitialReplayDate } = await import('../src/replayPolicy.js');
  assert.equal(resolveInitialReplayDate('2026-11-18', []), null);
});

test('Live mode does not fall back until market status is confirmed', async () => {
  const { resolveClosedMarketFallbackDate } = await import('../src/replayPolicy.js');
  assert.equal(resolveClosedMarketFallbackDate('2026-11-28', ['2026-11-27'], {
    liveMode: true, statusConfirmed: false, marketOpen: false,
  }), null);
});

test('a confirmed OPEN special weekend session keeps today selected', async () => {
  const { resolveClosedMarketFallbackDate } = await import('../src/replayPolicy.js');
  assert.equal(resolveClosedMarketFallbackDate('2026-11-29', ['2026-11-29', '2026-11-27'], {
    liveMode: true, statusConfirmed: true, marketOpen: true,
  }), null);
});

test('a confirmed CLOSED weekend falls back to the newest date with snapshots', async () => {
  const { resolveClosedMarketFallbackDate } = await import('../src/replayPolicy.js');
  assert.equal(resolveClosedMarketFallbackDate('2026-11-28', ['2026-11-27', '2026-11-26'], {
    liveMode: true, statusConfirmed: true, marketOpen: false,
  }), '2026-11-27');
});

test('a confirmed CLOSED session keeps today when snapshots exist today', async () => {
  const { resolveClosedMarketFallbackDate } = await import('../src/replayPolicy.js');
  assert.equal(resolveClosedMarketFallbackDate('2026-11-29', ['2026-11-29', '2026-11-27'], {
    liveMode: true, statusConfirmed: true, marketOpen: false,
  }), null);
});

test('closed-market fallback respects an explicit user date selection', async () => {
  const { resolveClosedMarketFallbackDate } = await import('../src/replayPolicy.js');
  assert.equal(resolveClosedMarketFallbackDate('2026-11-28', ['2026-11-27'], {
    liveMode: true, statusConfirmed: true, marketOpen: false, userSelectedDate: true,
  }), null);
});

test('a confirmed CLOSED-to-OPEN transition resumes the current live date', async () => {
  const { shouldResumeLiveDate } = await import('../src/replayPolicy.js');
  assert.equal(shouldResumeLiveDate(false, true, true), true);
});

test('an OPEN special session is not treated as a closed-to-open transition on first load', async () => {
  const { shouldResumeLiveDate } = await import('../src/replayPolicy.js');
  assert.equal(shouldResumeLiveDate(null, true, true), false);
});

test('a market reopening does not override an explicit Replay date', async () => {
  const { shouldResumeLiveDate } = await import('../src/replayPolicy.js');
  assert.equal(shouldResumeLiveDate(false, true, false), false);
});
