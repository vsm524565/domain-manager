// Shared bounded runtime-snapshot expiry helper (monotonic performance.now()).
// Uses receipt timestamp + conservative 1s margin against the §6.4 60s heartbeat
// bound to withdraw live operational/target-health claims in place when an open
// page outlives its snapshot. Never upgrades a non-fresh state to alive.

export const HEARTBEAT_MAX_AGE_SEC = 60;
export const EXPIRY_MARGIN_MS = 1000;
const COMPONENT_NAMES = ['scheduler', 'checker', 'delivery'];

function nowMonotonic() {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now();
}

export function attachReceiptTimestamp(runtimeData, receivedAtMs = nowMonotonic()) {
  if (!runtimeData || typeof runtimeData !== 'object') return runtimeData;
  return { ...runtimeData, receivedAtMs };
}

export function projectRuntime(snapshot, nowMs = nowMonotonic()) {
  if (!snapshot || typeof snapshot !== 'object') return null;
  const receivedAtMs = typeof snapshot.receivedAtMs === 'number' ? snapshot.receivedAtMs : nowMs;
  const elapsedMs = Math.max(0, nowMs - receivedAtMs);

  const components = {};
  let anyExpired = false;
  for (const name of COMPONENT_NAMES) {
    const orig = snapshot.components && snapshot.components[name];
    if (!orig) {
      components[name] = { valid: false, effectiveState: 'unknown', rawState: null, ageSeconds: null, lastBeat: null, expired: false };
      continue;
    }
    if (orig.effectiveState === 'alive' && Number.isInteger(orig.ageSeconds)) {
      const baseAgeSec = Math.max(0, orig.ageSeconds);
      const effectiveAgeMs = baseAgeSec * 1000 + elapsedMs + EXPIRY_MARGIN_MS;
      if (effectiveAgeMs > HEARTBEAT_MAX_AGE_SEC * 1000) {
        anyExpired = true;
        const shownAge = Math.max(HEARTBEAT_MAX_AGE_SEC + 1, Math.floor((baseAgeSec * 1000 + elapsedMs) / 1000));
        components[name] = { ...orig, effectiveState: 'stale', ageSeconds: shownAge, expired: true };
      } else {
        components[name] = { ...orig, expired: false };
      }
    } else {
      // Never upgrade a non-fresh state.
      components[name] = { ...orig, expired: false };
    }
  }

  const hasImplemented = Object.values(snapshot.checks || {}).some(v => v === 'implemented');
  const engineFresh = (
    snapshot.monitoring_enabled === true &&
    components.scheduler.effectiveState === 'alive' &&
    components.checker.effectiveState === 'alive' &&
    hasImplemented
  );
  const deliveryFresh = components.delivery.effectiveState === 'alive';

  const origCaps = snapshot.capabilities || {};
  const capabilities = {
    ...origCaps,
    monitoring_active: origCaps.monitoring_active === true && !engineFresh ? null : origCaps.monitoring_active,
    delivery: origCaps.delivery === true && !deliveryFresh ? null : origCaps.delivery
  };

  return {
    ...snapshot,
    components,
    capabilities,
    engineFresh,
    deliveryFresh,
    snapshotExpired: anyExpired
  };
}

export function nextExpiryDelayMs(snapshot, nowMs = nowMonotonic()) {
  if (!snapshot || typeof snapshot !== 'object' || !snapshot.components) return null;
  const receivedAtMs = typeof snapshot.receivedAtMs === 'number' ? snapshot.receivedAtMs : nowMs;
  const elapsedMs = Math.max(0, nowMs - receivedAtMs);

  let soonest = null;
  for (const name of COMPONENT_NAMES) {
    const comp = snapshot.components[name];
    if (!comp || comp.effectiveState !== 'alive' || !Number.isInteger(comp.ageSeconds)) continue;
    const baseAgeSec = Math.max(0, comp.ageSeconds);
    const remaining = (HEARTBEAT_MAX_AGE_SEC - baseAgeSec) * 1000 - EXPIRY_MARGIN_MS - elapsedMs;
    if (remaining >= 0) {
      soonest = soonest === null ? remaining : Math.min(soonest, remaining);
    }
  }
  return soonest === null ? null : Math.ceil(soonest) + 15;
}

export function watchSnapshotExpiry({ snapshot, signal = null, onUpdate }) {
  let timerId = null;
  let stopped = false;

  function stop() {
    stopped = true;
    if (timerId !== null) {
      window.clearTimeout(timerId);
      timerId = null;
    }
  }

  function scheduleNext() {
    if (stopped || (signal && signal.aborted)) return;
    const delay = nextExpiryDelayMs(snapshot);
    if (delay === null) return;
    timerId = window.setTimeout(() => {
      timerId = null;
      if (stopped || (signal && signal.aborted)) return;
      const projected = projectRuntime(snapshot);
      if (projected) onUpdate(projected);
      scheduleNext();
    }, delay);
  }

  if (signal) {
    if (signal.aborted) {
      stopped = true;
      return stop;
    }
    signal.addEventListener('abort', stop, { once: true });
  }

  scheduleNext();
  return stop;
}
