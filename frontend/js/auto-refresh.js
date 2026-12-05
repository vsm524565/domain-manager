// Shared bounded status auto-refresh controller (Off / 5s / 10s / 20s, default 10s).
// Guarantees single-flight non-overlapping polls, one active timer, AbortSignal
// cancellation on route leave/logout, automatic pause while document.hidden with
// immediate refresh on return, and strict error visibility (never hides failures).
// Read-only UI refresh only: never triggers check runs, schedule changes, or sends.

export const ALLOWED_INTERVALS = [0, 5, 10, 20];
export const DEFAULT_INTERVAL_SEC = 10;

function formatClockTime(date = new Date()) {
  const pad = n => String(n).padStart(2, '0');
  return `${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}:${pad(date.getUTCSeconds())} UTC`;
}

export function createAutoRefreshController({ selectEl, buttonEl, statusEl, runRefresh, onInactiveRefresh }) {
  let intervalSec = DEFAULT_INTERVAL_SEC;
  let active = false;
  let targetKey = null;
  let targetFn = null;
  let inFlight = false;
  let pendingManual = false;
  let timerId = null;
  let activeAbort = null;
  let generation = 0;
  let lastUpdatedText = null;
  let lastErrorText = null;

  function clearTimer() {
    if (timerId !== null) {
      window.clearTimeout(timerId);
      timerId = null;
    }
  }

  function abortInFlight() {
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    inFlight = false;
    pendingManual = false;
  }

  function renderStatus() {
    if (!statusEl) return;
    if (!active) {
      statusEl.textContent = '';
      statusEl.className = 'small muted tabular refresh-status';
      return;
    }
    if (inFlight) {
      statusEl.textContent = 'Refreshing status…';
      statusEl.className = 'small muted tabular refresh-status';
      return;
    }
    if (document.hidden && intervalSec > 0) {
      statusEl.textContent = lastUpdatedText
        ? `Paused (tab hidden) · Last ${lastUpdatedText}`
        : 'Paused (tab hidden)';
      statusEl.className = 'small muted tabular refresh-status';
      return;
    }
    if (lastErrorText) {
      const retryNote = intervalSec > 0 ? ` · retrying in ${intervalSec}s` : '';
      statusEl.textContent = `Refresh failed (${lastErrorText})${retryNote}`;
      statusEl.className = 'small tabular refresh-status refresh-error';
      return;
    }
    if (intervalSec === 0) {
      statusEl.textContent = lastUpdatedText ? `Updated ${lastUpdatedText} · Auto-refresh off` : 'Auto-refresh off';
      statusEl.className = 'small muted tabular refresh-status';
      return;
    }
    statusEl.textContent = lastUpdatedText
      ? `Updated ${lastUpdatedText} · UI every ${intervalSec}s`
      : `UI auto-refresh: every ${intervalSec}s`;
    statusEl.className = 'small muted tabular refresh-status';
  }

  function scheduleNext() {
    clearTimer();
    if (!active || intervalSec <= 0 || document.hidden || inFlight) return;
    const snapGen = generation;
    timerId = window.setTimeout(() => {
      timerId = null;
      if (!active || generation !== snapGen || document.hidden || inFlight) return;
      executeRefresh('timer');
    }, intervalSec * 1000);
  }

  async function executeRefresh(source = 'manual') {
    if (!active) return;
    if (inFlight) {
      if (source === 'manual') pendingManual = true;
      return;
    }
    clearTimer();
    const snapGen = generation;
    const snapTargetFn = targetFn;
    const snapKey = targetKey;
    const controller = new AbortController();
    activeAbort = controller;
    inFlight = true;
    renderStatus();

    let result = { ok: true, error: null };
    try {
      result = await runRefresh({
        signal: controller.signal,
        targetKey: snapKey,
        targetFn: snapTargetFn,
        source
      });
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      result = { ok: false, error: 'network error' };
    } finally {
      if (activeAbort === controller) activeAbort = null;
      if (generation === snapGen) {
        inFlight = false;
      }
    }

    if (!active || generation !== snapGen || controller.signal.aborted) return;

    if (result && result.ok) {
      lastUpdatedText = formatClockTime();
      lastErrorText = null;
    } else {
      lastErrorText = (result && result.error) ? String(result.error) : 'status unavailable';
    }
    renderStatus();

    if (pendingManual) {
      pendingManual = false;
      executeRefresh('manual');
      return;
    }
    scheduleNext();
  }

  function setTarget(key, refreshFn, opts = {}) {
    generation += 1;
    clearTimer();
    abortInFlight();
    targetKey = key || null;
    targetFn = typeof refreshFn === 'function' ? refreshFn : null;
    active = true;
    lastErrorText = opts && opts.initialError ? String(opts.initialError) : null;
    lastUpdatedText = lastErrorText ? null : formatClockTime();
    renderStatus();
    scheduleNext();
  }

  function markUpdated(ok = true, errorText = null) {
    if (!active) return;
    if (ok) {
      lastUpdatedText = formatClockTime();
      lastErrorText = null;
    } else {
      lastErrorText = errorText || 'status unavailable';
    }
    renderStatus();
  }

  function setIntervalSec(nextSec) {
    const parsed = Number.parseInt(String(nextSec), 10);
    if (!ALLOWED_INTERVALS.includes(parsed)) return;
    intervalSec = parsed;
    if (selectEl && String(selectEl.value) !== String(parsed)) {
      selectEl.value = String(parsed);
    }
    clearTimer();
    renderStatus();
    if (active && intervalSec > 0 && !document.hidden && !inFlight) {
      scheduleNext();
    }
  }

  function stop() {
    generation += 1;
    active = false;
    targetKey = null;
    targetFn = null;
    clearTimer();
    abortInFlight();
    lastUpdatedText = null;
    lastErrorText = null;
    renderStatus();
  }

  function handleVisibilityChange() {
    if (!active) return;
    if (document.hidden) {
      clearTimer();
      if (inFlight) {
        generation += 1;
        abortInFlight();
      }
      renderStatus();
    } else {
      renderStatus();
      if (intervalSec > 0) {
        executeRefresh('visibility');
      }
    }
  }

  if (selectEl) {
    selectEl.value = String(intervalSec);
    selectEl.addEventListener('change', ev => {
      setIntervalSec(ev.target.value);
    });
  }

  if (buttonEl) {
    buttonEl.addEventListener('click', () => {
      if (active) executeRefresh('manual');
      else if (typeof onInactiveRefresh === 'function') onInactiveRefresh();
    });
  }

  document.addEventListener('visibilitychange', handleVisibilityChange);

  return {
    setTarget,
    markUpdated,
    setIntervalSec,
    getIntervalSec: () => intervalSec,
    triggerNow: () => executeRefresh('manual'),
    stop
  };
}
