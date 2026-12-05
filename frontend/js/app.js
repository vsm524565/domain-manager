// Main application shell & router coordinator for standalone Domain Manager (P1 + P2a).
// Enforces confirmed logout (never clears CSRF or claims signed out on uncertain
// logout), tracks sessionEpoch + server-confirmed actor, and guards late callbacks.

import { createApiClient } from './api-client.js';
import { createAutoRefreshController } from './auto-refresh.js';
import {
  announce, banner, chip, el, focusHeading, renderCapabilityBadges, updateNavCurrent
} from './dom.js';
import { projectRuntime, watchSnapshotExpiry } from './freshness-clock.js';
import { parseHash, siteHref } from './router.js';
import { renderAuthView } from './views-auth.js';
import { renderDashboard } from './views-dashboard.js';
import { renderAccessSettings, renderHistory } from './views-history-settings.js';
import { renderIncidents } from './views-incidents.js';
import { createLifecycleController } from './views-lifecycle.js';
import { createNotificationsController } from './views-notifications.js';
import { createSiteAddController } from './views-site-add.js';
import { renderSiteChecks } from './views-site-checks.js';
import { createSiteEditController } from './views-site-edit.js';
import { renderSiteDetail, renderSitesList } from './views-sites.js';

const api = createApiClient();
const authRoot = document.getElementById('auth-root');
const authMain = document.getElementById('auth-main');
const appShell = document.getElementById('app-shell');
const primaryNav = document.getElementById('primary-nav');
const accountSlot = document.getElementById('account-slot');
const accessModeBar = document.getElementById('access-mode-bar');
const capabilityBar = document.getElementById('capability-bar');
const sessionAlertSlot = document.getElementById('session-alert-slot');
const liveStatus = document.getElementById('live-status');
const screen = document.getElementById('screen');
const reloadBtn = document.getElementById('reload-view-btn');
const autoRefreshSelect = document.getElementById('auto-refresh-select');
const autoRefreshStatus = document.getElementById('auto-refresh-status');

let currentUser = null;
let currentCaps = {};
let sessionEpoch = 0;
let routeGen = 0;
let activeRoute = null;
let activeAbort = null;
let nextFlash = null;
let logoutBusy = false;
let logoutWarning = null;
let topbarExpiryStop = null;
let topbarRefreshGen = 0;

function stopTopbarExpiry() {
  if (topbarExpiryStop) {
    topbarExpiryStop();
    topbarExpiryStop = null;
  }
}

function say(msg) {
  announce(liveStatus, msg);
}

function getSessionContext() {
  return { actor: currentUser ? currentUser.username : null, epoch: sessionEpoch };
}

function isViewActive(view, siteId = null) {
  if (!currentUser || !activeRoute || activeRoute.view !== view) return false;
  if (siteId !== null) return activeRoute.siteId === String(siteId).toLowerCase();
  return true;
}

function setFlash(tone, title, body) {
  nextFlash = banner({ tone, role: 'status', title, body });
}

function consumeFlash() {
  const f = nextFlash;
  nextFlash = null;
  return f;
}

function renderSessionAlert() {
  if (!logoutWarning) {
    sessionAlertSlot.replaceChildren();
    return;
  }
  sessionAlertSlot.replaceChildren(banner({
    tone: 'warn',
    role: 'alert',
    title: 'Sign-out could not be confirmed',
    body: [
      `${logoutWarning} Your session on the server may still be active.`,
      'Retry sign out to revoke the server session, or check session status.'
    ],
    actions: [
      el('button', {
        type: 'button',
        id: 'retry-logout-btn',
        class: 'btn danger',
        disabled: logoutBusy,
        onClick: () => performLogout()
      }, logoutBusy ? 'Signing out…' : 'Retry sign out'),
      el('button', {
        type: 'button',
        id: 'check-session-btn',
        class: 'btn secondary',
        disabled: logoutBusy,
        onClick: () => checkSessionStatus()
      }, 'Check session')
    ]
  }));
}

const notificationsCtrl = createNotificationsController({
  api,
  getSessionContext,
  isViewActive,
  announce: say,
  onChannelChanged: () => refreshTopbarStatus()
});

function showAuth(message = null) {
  sessionEpoch += 1;
  routeGen += 1;
  autoRefresh.stop();
  stopTopbarExpiry();
  notificationsCtrl.clearSecrets();
  if (activeAbort) activeAbort.abort();
  currentUser = null;
  currentCaps = {};
  activeRoute = null;
  logoutWarning = null;
  logoutBusy = false;
  sessionAlertSlot.replaceChildren();
  screen.replaceChildren();
  appShell.hidden = true;
  authRoot.hidden = false;
  document.title = 'Sign in · Domain Manager';
  renderAuthView({
    mount: authMain,
    api,
    initialMessage: message,
    onSignedIn: () => bootstrapSession()
  });
}

async function performLogout() {
  if (logoutBusy || !currentUser) return;
  const snapEpoch = sessionEpoch;
  logoutBusy = true;
  renderAccountSlot();
  renderSessionAlert();

  const res = await api.logout();
  if (sessionEpoch !== snapEpoch) return;
  logoutBusy = false;

  if (res.kind === 'ok' && res.confirmed) {
    showAuth('You have signed out.');
    return;
  }

  logoutWarning = res.message || 'The server did not confirm sign-out.';
  renderAccountSlot();
  renderSessionAlert();
  say('Sign-out could not be confirmed. Your server session may still be active.');
}

async function checkSessionStatus() {
  if (logoutBusy || !currentUser) return;
  const snapEpoch = sessionEpoch;
  logoutBusy = true;
  renderSessionAlert();

  const res = await api.authMe();
  if (sessionEpoch !== snapEpoch) return;
  logoutBusy = false;

  if (res.kind === 'refused' && res.status === 401) {
    showAuth('Session confirmed signed out.');
    return;
  }
  if (res.kind === 'ok') {
    currentUser = res.user;
    currentCaps = res.capabilities || {};
    logoutWarning = 'Your server session is still active (CSRF token refreshed).';
    renderAccountSlot();
    renderSessionAlert();
    say('Server session is still active.');
    return;
  }
  logoutWarning = res.message || 'Could not reach the server to verify session state.';
  renderSessionAlert();
}

function renderAccountSlot() {
  accountSlot.replaceChildren(
    el('span', { class: 'small muted' }, 'Signed in as'),
    el('span', { class: 'actor-name', id: 'current-actor' }, currentUser.username),
    el('button', {
      type: 'button',
      id: 'logout-btn',
      class: 'btn',
      disabled: logoutBusy,
      onClick: () => performLogout()
    }, logoutBusy ? 'Signing out…' : 'Sign out')
  );
}

function renderTopbarCapabilities(rt) {
  const caps = rt.capabilities || {};
  currentCaps = caps;
  const badges = renderCapabilityBadges(caps);
  if (rt.snapshotExpired) {
    badges.push(chip('Runtime snapshot expired — reload', 'warn'));
  } else if (rt.monitoring_enabled && !rt.engineFresh) {
    badges.push(chip('Engine heartbeat: not fresh', 'warn'));
  }
  if (rt.channels.needs_attention > 0) {
    badges.push(chip(`Channels needing attention: ${rt.channels.needs_attention}`, 'danger'));
  }
  capabilityBar.replaceChildren(...badges);
}

async function refreshTopbarStatus(signal) {
  const snapEpoch = sessionEpoch;
  topbarRefreshGen += 1;
  const snapRefreshGen = topbarRefreshGen;
  stopTopbarExpiry();
  const [accessRes, rtRes] = await Promise.all([
    api.getAccessSettings(signal),
    api.getRuntime(signal)
  ]);
  if (sessionEpoch !== snapEpoch || topbarRefreshGen !== snapRefreshGen) return;

  let topOk = true;
  let topErr = null;
  if (rtRes.kind === 'ok') {
    const projected = projectRuntime(rtRes.data);
    renderTopbarCapabilities(projected);
    topbarExpiryStop = watchSnapshotExpiry({
      snapshot: rtRes.data,
      onUpdate: expiredRt => {
        if (sessionEpoch !== snapEpoch || topbarRefreshGen !== snapRefreshGen) return;
        renderTopbarCapabilities(expiredRt);
      }
    });
  } else if (rtRes.kind === 'refused' && rtRes.status === 404) {
    // Never carry earlier true operational claims across a 404 /runtime response.
    // Genuine P1 false capability values stay false; any true value is withdrawn to unknown (null).
    const baseCaps = (accessRes.kind === 'ok' && accessRes.data && accessRes.data.capabilities) || currentCaps;
    const prevWasTrue = currentCaps.monitoring_active === true || currentCaps.delivery === true;
    const withdrawTrue = (prev, next) => (prev === true || next === true ? null : next);
    currentCaps = {
      ...baseCaps,
      monitoring_active: withdrawTrue(currentCaps.monitoring_active, baseCaps.monitoring_active),
      delivery: withdrawTrue(currentCaps.delivery, baseCaps.delivery)
    };
    const badges = renderCapabilityBadges(currentCaps);
    if (prevWasTrue) {
      badges.push(chip('Runtime status: unknown', 'warn'));
      topOk = false;
      topErr = 'runtime 404';
    }
    capabilityBar.replaceChildren(...badges);
  } else {
    // Refresh failure (401/403/5xx/network/malformed): withdraw operational claims; never reuse old healthy snapshot.
    currentCaps = {
      ...currentCaps,
      monitoring_active: null,
      delivery: null
    };
    capabilityBar.replaceChildren(...renderCapabilityBadges(currentCaps), chip('Runtime status: unknown', 'warn'));
    topOk = false;
    topErr = rtRes.message || 'runtime unavailable';
  }

  if (accessRes.kind === 'ok') {
    const d = accessRes.data;
    const hostStatus = d.hostname && d.hostname.status ? d.hostname.status : 'not_configured';
    const hostMode = d.hostname && d.hostname.mode ? d.hostname.mode : null;
    const isManualProxy = hostStatus === 'configured' && hostMode === 'manual_reverse_proxy';
    const accessLabel = hostStatus === 'not_configured'
      ? 'Bootstrap IP access'
      : (isManualProxy ? 'Manual reverse-proxy access' : `Hostname: ${hostStatus}`);
    accessModeBar.replaceChildren(
      chip(accessLabel, isManualProxy ? 'info' : 'inactive'),
      el('code', { class: 'mono small muted' }, d.origin)
    );
  } else {
    accessModeBar.replaceChildren(chip('Access status unavailable', 'warn'));
    if (topOk) { topOk = false; topErr = accessRes.message || 'access status unavailable'; }
  }
  return { ok: topOk, error: topErr };
}

const autoRefresh = createAutoRefreshController({
  selectEl: autoRefreshSelect,
  buttonEl: reloadBtn,
  statusEl: autoRefreshStatus,
  onInactiveRefresh: () => {
    if (currentUser) {
      refreshTopbarStatus();
      renderCurrentRoute();
    }
  },
  runRefresh: async ({ signal, targetFn }) => {
    if (!currentUser) return { ok: false, error: 'signed out' };
    const [topRes, viewRes] = await Promise.all([
      refreshTopbarStatus(signal),
      targetFn ? targetFn(signal) : Promise.resolve({ ok: true, error: null })
    ]);
    if (signal && signal.aborted) return { ok: true, error: null };
    const ok = Boolean((!topRes || topRes.ok) && (!viewRes || viewRes.ok));
    const error = (!topRes || !topRes.ok)
      ? (topRes && topRes.error)
      : (viewRes && !viewRes.ok ? viewRes.error : null);
    return { ok, error };
  }
});

const siteAdd = createSiteAddController({
  api,
  getSessionContext,
  isViewActive,
  announce: say,
  onCreated: (site, isDup) => {
    setFlash(
      'info',
      isDup ? `${site.hostname} was already created by this request` : `Created ${site.hostname}`,
      `Immutable site UUID ${site.site_id} (revision ${site.revision}). Check results appear once scheduled runs complete.`
    );
    window.location.hash = siteHref(site.site_id);
  }
});

const siteEdit = createSiteEditController({
  api,
  getSessionContext,
  isViewActive,
  announce: say,
  onUpdated: (site, isDup) => {
    setFlash(
      'info',
      isDup ? `Schedule update already saved (revision ${site.revision})` : `Saved schedules for ${site.hostname} (revision ${site.revision})`,
      'Updated check schedules saved. Disabling a check resolves any open incident for that check without alerting.'
    );
    window.location.hash = siteHref(site.site_id);
  }
});

const lifecycle = createLifecycleController({
  api,
  getSessionContext,
  isViewActive,
  announce: say,
  onStopped: (site, isDup) => {
    setFlash(
      'inactive',
      isDup ? `${site.hostname} was already stopped by this request` : `Stopped ${site.hostname} (revision ${site.revision})`,
      'Future checks and unsent alerts are suppressed. Any in-flight message may still complete. UUID, schedules, results, and audit history are preserved.'
    );
    window.location.hash = `#/history?site=${encodeURIComponent(site.site_id)}`;
  },
  onRestored: (site, isDup) => {
    setFlash(
      'info',
      isDup ? `${site.hostname} was already restored by this request` : `Restored ${site.hostname} (revision ${site.revision})`,
      'Returned to Active inventory with same UUID and a new generation for fresh runs only.'
    );
    window.location.hash = siteHref(site.site_id);
  }
});

async function mountRouteView(route, signal, flash) {
  if (route.view === 'dashboard') {
    document.title = 'Dashboard · Domain Manager';
    return renderDashboard({ screen, api, capabilities: currentCaps, flash, announce: say, signal });
  }
  if (route.view === 'sites_list') {
    document.title = 'Sites · Domain Manager';
    return renderSitesList({ screen, api, stateFilter: route.state, capabilities: currentCaps, flash, announce: say, signal });
  }
  if (route.view === 'site_add') {
    document.title = 'Add site · Domain Manager';
    siteAdd.render(screen);
    return null;
  }
  if (route.view === 'site_detail') {
    document.title = 'Site details · Domain Manager';
    return renderSiteDetail({ screen, api, siteId: route.siteId, capabilities: currentCaps, flash, announce: say, signal });
  }
  if (route.view === 'site_checks') {
    document.title = 'Site checks · Domain Manager';
    return renderSiteChecks({ screen, api, siteId: route.siteId, checkFilter: route.check, announce: say, signal });
  }
  if (route.view === 'site_edit') {
    document.title = 'Edit schedules · Domain Manager';
    await siteEdit.render(screen, route.siteId, signal);
    return null;
  }
  if (route.view === 'site_stop') {
    document.title = 'Stop monitoring · Domain Manager';
    await lifecycle.renderStop(screen, route.siteId, signal);
    return null;
  }
  if (route.view === 'site_restore') {
    document.title = 'Restore monitoring · Domain Manager';
    await lifecycle.renderRestore(screen, route.siteId, signal);
    return null;
  }
  if (route.view === 'incidents') {
    document.title = 'Incidents · Domain Manager';
    return renderIncidents({ screen, api, stateFilter: route.state, siteId: route.siteId, announce: say, signal });
  }
  if (route.view === 'notifications') {
    document.title = 'Notifications · Domain Manager';
    return notificationsCtrl.renderList({
      screen,
      stateFilter: route.state,
      kindFilter: route.kind,
      channelFilter: route.channelId,
      signal
    });
  }
  if (route.view === 'notification_detail') {
    document.title = 'Notification detail · Domain Manager';
    return notificationsCtrl.renderDetail({ screen, notificationId: route.notificationId, signal });
  }
  if (route.view === 'history') {
    document.title = 'History · Domain Manager';
    await renderHistory({ screen, api, selectedSiteId: route.siteId, flash, announce: say, signal });
    return null;
  }
  if (route.view === 'settings_access') {
    document.title = 'Access settings · Domain Manager';
    await renderAccessSettings({ screen, api, announce: say, signal });
    return null;
  }
  document.title = 'Not found · Domain Manager';
  screen.replaceChildren(
    el('h1', { id: 'page-title' }, 'Page not found'),
    banner({
      tone: 'warn',
      title: route.message || 'Unknown route',
      body: 'Use the navigation links to return to Dashboard or Sites.',
      actions: [el('a', { class: 'btn primary', href: '#/dashboard' }, 'Go to Dashboard')]
    })
  );
  return null;
}

function createInitialRetryTarget({ route, signal, snapEpoch, snapRouteGen }) {
  let promoted = false;
  let liveRefreshFn = null;

  return async function retryOrRefresh(pollSignal) {
    if (sessionEpoch !== snapEpoch || routeGen !== snapRouteGen || signal.aborted || (pollSignal && pollSignal.aborted)) {
      return { ok: true };
    }
    if (promoted) {
      return liveRefreshFn ? liveRefreshFn(pollSignal) : { ok: true };
    }
    // Bounded retry strictly while the read-only error placeholder is shown (zero forms/drafts).
    const attemptAbort = new AbortController();
    const onRouteAbort = () => attemptAbort.abort();
    const onPollAbort = () => attemptAbort.abort();
    signal.addEventListener('abort', onRouteAbort, { once: true });
    if (pollSignal) pollSignal.addEventListener('abort', onPollAbort, { once: true });
    try {
      const nextHandle = await mountRouteView(route, attemptAbort.signal, null);
      if (sessionEpoch !== snapEpoch || routeGen !== snapRouteGen || signal.aborted || (pollSignal && pollSignal.aborted)) {
        attemptAbort.abort();
        return { ok: true };
      }
      if (nextHandle && typeof nextHandle.refreshInPlace === 'function') {
        promoted = true;
        liveRefreshFn = nextHandle.refreshInPlace;
        return nextHandle.initialError ? { ok: false, error: nextHandle.initialError } : { ok: true };
      }
      if (nextHandle && nextHandle.initialFailed) {
        if (!nextHandle.retryable) promoted = true;
        return { ok: false, error: nextHandle.error || 'could not load view' };
      }
      promoted = true;
      return { ok: true };
    } catch (err) {
      if (err && err.name === 'AbortError') return { ok: true };
      return { ok: false, error: 'could not load view' };
    } finally {
      if (pollSignal) pollSignal.removeEventListener('abort', onPollAbort);
      if (!promoted) signal.removeEventListener('abort', onRouteAbort);
    }
  };
}

async function renderCurrentRoute() {
  if (!currentUser) return;
  autoRefresh.stop();
  notificationsCtrl.clearSecrets();
  if (activeAbort) activeAbort.abort();
  activeAbort = new AbortController();
  const { signal } = activeAbort;
  const snapEpoch = sessionEpoch;
  routeGen += 1;
  const snapRouteGen = routeGen;

  const route = parseHash(window.location.hash);
  activeRoute = route;
  updateNavCurrent(primaryNav, route.nav);
  screen.setAttribute('aria-busy', 'true');
  const flash = consumeFlash();
  let viewHandle = null;

  try {
    viewHandle = await mountRouteView(route, signal, flash);
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    if (sessionEpoch !== snapEpoch || routeGen !== snapRouteGen) return;
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Unexpected error'),
      banner({ tone: 'danger', title: 'Could not render this view', body: 'Reload the view or check your session.' })
    );
  } finally {
    if (sessionEpoch === snapEpoch && routeGen === snapRouteGen && !signal.aborted) {
      screen.removeAttribute('aria-busy');
      focusHeading(screen);
      if (viewHandle && typeof viewHandle.refreshInPlace === 'function') {
        autoRefresh.setTarget(route.view, viewHandle.refreshInPlace, { initialError: viewHandle.initialError || null });
      } else if (viewHandle && viewHandle.initialFailed && viewHandle.retryable) {
        const retryFn = createInitialRetryTarget({ route, signal, snapEpoch, snapRouteGen });
        autoRefresh.setTarget(route.view, retryFn, { initialError: viewHandle.error || 'could not load view' });
      } else {
        autoRefresh.setTarget(route.view, null, { initialError: (viewHandle && viewHandle.initialFailed) ? viewHandle.error : null });
      }
    }
  }
}

async function bootstrapSession() {
  const res = await api.authMe();
  if (res.kind !== 'ok') {
    showAuth(res.kind === 'uncertain' ? res.message : null);
    return;
  }
  sessionEpoch += 1;
  currentUser = res.user;
  currentCaps = res.capabilities || {};
  logoutWarning = null;
  logoutBusy = false;
  authMain.replaceChildren();
  authRoot.hidden = true;
  appShell.hidden = false;
  renderAccountSlot();
  renderSessionAlert();
  if (!window.location.hash) {
    window.history.replaceState(null, '', '#/dashboard');
  }
  await Promise.all([refreshTopbarStatus(), renderCurrentRoute()]);
}

window.addEventListener('hashchange', () => {
  if (currentUser) renderCurrentRoute();
});

bootstrapSession();
