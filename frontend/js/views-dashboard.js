// Dashboard view (#/dashboard) for standalone Domain Manager (P1 + P2a).
// Displays real runtime heartbeat freshness (-5..60s inclusive), real site
// observations, open incidents, and notification outbox states without ever
// synthesizing healthy status or equating delivery capability with sent mail.

import { CHECK_META, CHECK_ORDER } from './api-client.js';
import { banner, chip, el, fmtTime, kvList } from './dom.js';
import { projectRuntime, watchSnapshotExpiry } from './freshness-clock.js';
import { notificationHref, siteHref } from './router.js';
import { incidentStateChip } from './views-incidents.js';
import { notificationStateChip } from './views-notifications.js';

function componentChip(comp) {
  if (!comp) return chip('Unknown', 'warn');
  const st = comp.effectiveState;
  const age = Number.isInteger(comp.ageSeconds) ? ` (${comp.ageSeconds}s)` : '';
  if (st === 'alive') return chip(`Alive${age}`, 'ok');
  if (st === 'stale') return chip(`Stale${age}`, 'warn');
  if (st === 'clock_skew') return chip(`Clock skew${age}`, 'warn');
  if (st === 'unavailable') return chip('Unavailable', 'inactive');
  return chip('Unknown', 'warn');
}

function summarizeSiteHealth(site, statusObj, engineFresh) {
  if (site.state === 'stopped') return chip('Stopped', 'inactive');
  if (!engineFresh) {
    return chip(statusObj ? 'Health unknown (engine not fresh)' : 'Active (inventory)', statusObj ? 'warn' : 'info');
  }
  if (!statusObj) return chip('Observation unavailable', 'warn');

  let openInc = 0;
  let failing = 0;
  let okCount = 0;
  let pending = 0;
  let degradedFreshness = 0;
  let tlsWarn = false;

  for (const name of CHECK_ORDER) {
    const c = statusObj.checks[name];
    if (!c || c.support !== 'implemented' || !c.enabled || c.freshness === 'disabled' || c.freshness === 'unsupported') continue;
    if (c.open_incident) openInc += 1;
    // Contract §6.4: ONLY freshness === 'fresh' justifies current target health claims.
    if (c.freshness === 'fresh' && c.last_result) {
      if (c.last_result.outcome === 'fail' || c.last_result.outcome === 'error') failing += 1;
      else if (c.last_result.outcome === 'ok') {
        okCount += 1;
        if (name === 'tls' && c.last_result.detail && c.last_result.detail.warning) tlsWarn = true;
      }
    } else if (c.freshness === 'pending') {
      pending += 1;
    } else if (c.freshness === 'stale' || c.freshness === 'future' || c.freshness === 'unavailable') {
      degradedFreshness += 1;
    }
  }

  if (openInc > 0) return chip(`${openInc} open incident${openInc === 1 ? '' : 's'}`, 'danger');
  if (failing > 0) return chip(`${failing} check failing`, 'warn');
  if (degradedFreshness > 0) return chip(`${degradedFreshness} check stale/unavailable`, 'warn');
  if (okCount === 0 && pending > 0) return chip('Pending (awaiting fresh run)', 'inactive');
  if (tlsWarn) return chip('Fresh OK · TLS expiring soon', 'warn');
  if (pending > 0) return chip(`${okCount} fresh OK · ${pending} pending`, 'info');
  if (okCount > 0) return chip(`${okCount} fresh checks OK`, 'ok');
  return chip('No fresh observations', 'inactive');
}

export async function renderDashboard({ screen, api, capabilities, flash, announce, signal }) {
  const [sitesRes, accessRes, runtimeRes, incRes, notifRes] = await Promise.all([
    api.listSites({ state: 'all', limit: 200 }, signal),
    api.getAccessSettings(signal),
    api.getRuntime(signal),
    api.listIncidents({ state: 'open', limit: 20 }, signal),
    api.listNotifications({ limit: 8 }, signal)
  ]);

  if (signal && signal.aborted) return null;

  if (sitesRes.kind !== 'ok') {
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Dashboard'),
      banner({
        tone: 'danger',
        title: 'Unable to load site inventory',
        body: sitesRes.message || 'The Domain Manager API did not return site data.',
        actions: [el('a', { class: 'btn secondary', href: '#/sites' }, 'Open Sites')]
      })
    );
    announce('Failed to load dashboard.');
    return { initialFailed: true, retryable: sitesRes.status !== 404, error: sitesRes.message || 'Unable to load site inventory' };
  }

  const sites = Array.isArray(sitesRes.data.sites) ? sitesRes.data.sites : [];
  let activeSites = sites.filter(s => s.state === 'active');
  let stoppedSites = sites.filter(s => s.state === 'stopped');
  let hasMore = Boolean(sitesRes.data.next_cursor);
  let loadedSites = [...sites];

  let access = accessRes.kind === 'ok' ? accessRes.data : null;
  let currentRuntimeRes = runtimeRes;
  let rtRaw = runtimeRes.kind === 'ok' ? runtimeRes.data : null;
  let isP1Backend = runtimeRes.kind === 'refused' && runtimeRes.status === 404;
  let runtimeFailed = runtimeRes.kind !== 'ok' && !isP1Backend;
  const capChip = (val, label) => (val === true ? chip(`${label}: active`, 'info') : (val === false ? chip(`${label}: not yet active`, 'inactive') : chip(`${label}: unknown`, 'warn')));

  let currentIncRes = incRes;
  let currentNotifRes = notifRes;
  let openIncidents = incRes.kind === 'ok' ? incRes.data.incidents : null;
  let recentNotifs = notifRes.kind === 'ok' ? notifRes.data.notifications : null;

  let topSites = loadedSites.slice(0, 6);
  let siteStatuses = new Map();
  if (!isP1Backend) {
    const statusResults = await Promise.all(topSites.map(s => api.getSiteStatus(s.site_id, signal)));
    topSites.forEach((s, i) => {
      if (statusResults[i] && statusResults[i].kind === 'ok') {
        siteStatuses.set(s.site_id, statusResults[i].data);
      }
    });
  }

  const liveSlot = el('div', { id: 'dash-live-slot', class: 'stack' });
  const incidentsSlot = el('div', { id: 'dash-incidents-slot' });
  const notifsSlot = el('div', { id: 'dash-notifs-slot' });
  let stopExpiry = null;

  function resetExpiry(raw) {
    if (stopExpiry) {
      stopExpiry();
      stopExpiry = null;
    }
    if (raw) {
      stopExpiry = watchSnapshotExpiry({ snapshot: raw, signal, onUpdate: projected => renderLiveSections(projected) });
    }
  }
  if (signal) signal.addEventListener('abort', () => resetExpiry(null), { once: true });

  function renderLiveSections(rt) {
    const baseCaps = (rt && rt.capabilities) || (access && access.capabilities) || capabilities || {};
    const caps = runtimeFailed
      ? { ...baseCaps, monitoring_active: null, delivery: null }
      : baseCaps;
    const monitoringVal = typeof caps.monitoring_active === 'boolean' ? caps.monitoring_active : null;
    const deliveryVal = typeof caps.delivery === 'boolean' ? caps.delivery : null;
    const engineFresh = Boolean(rt && rt.engineFresh === true);

    let topBanner = null;
    if (runtimeFailed) {
      topBanner = banner({
        tone: 'warn',
        role: 'alert',
        title: 'Runtime status unreadable — live health claims withdrawn',
        body: currentRuntimeRes.message || 'The /api/v1/runtime response failed validation. Do not assume checks or alert delivery are running.'
      });
    } else if (rt && !rt.monitoring_enabled) {
      topBanner = banner({
        tone: 'inactive',
        role: 'status',
        title: 'Monitoring is disabled on this host',
        body: 'Sites and schedules are stored, but the monitoring engine is off. Run "domain-manager monitoring enable" and restart serve to start real checks.'
      });
    } else if (rt && !rt.engineFresh) {
      topBanner = banner({
        tone: 'warn',
        role: 'alert',
        title: rt.snapshotExpired
          ? 'Runtime snapshot expired — live health unknown'
          : 'Monitoring engine heartbeat not fresh — live health unknown',
        body: `Scheduler: ${rt.components.scheduler.effectiveState}, Checker: ${rt.components.checker.effectiveState} (required freshness window: -5..60s inclusive). Historical observations remain visible, but live health is unknown until refreshed.`
      });
    } else if (!rt && monitoringVal !== true) {
      topBanner = banner({
        tone: monitoringVal === false ? 'inactive' : 'warn',
        role: 'status',
        title: monitoringVal === false ? 'Phase 1 mode: inventory and schedules only' : 'Capability status unknown',
        body: [
          monitoringVal === false
            ? 'Monitoring runner, alert delivery, and custom hostname activation are not yet active on this backend. Sites marked Active are stored with their schedules and ready for later worker phases; no live checks or outbound alerts are running yet.'
            : 'The server did not report boolean capability flags. Do not assume monitoring, delivery, or hostname activation is active.'
        ]
      });
    }

    const stats = el('section', { class: 'stats-grid', 'aria-label': 'Inventory and monitoring summary' },
      el('div', { class: 'card' },
        el('span', { class: 'muted small' }, engineFresh ? 'Active monitored sites' : 'Active sites (inventory)'),
        el('div', { class: 'stat-value tabular' }, `${activeSites.length}${hasMore ? '+' : ''}`),
        el('div', { class: 'chip-row' }, capChip(monitoringVal, 'Monitoring'))
      ),
      el('div', { class: 'card' },
        el('span', { class: 'muted small' }, 'Open incidents'),
        el('div', { class: 'stat-value tabular' }, openIncidents !== null ? String(openIncidents.length) : '—'),
        el('p', { class: 'muted small' }, openIncidents !== null
          ? '2 consecutive failures open; 1 OK recovers.'
          : 'Incidents unavailable on this backend.')
      ),
      el('div', { class: 'card' },
        el('span', { class: 'muted small' }, 'Stopped sites (historical)'),
        el('div', { class: 'stat-value tabular' }, `${stoppedSites.length}${hasMore ? '+' : ''}`),
        el('p', { class: 'muted small' }, 'UUID, schedules, results, and audit retained.')
      ),
      el('div', { class: 'card' },
        el('span', { class: 'muted small' }, 'Alert delivery capability'),
        el('div', { class: 'stat-value' }, deliveryVal === true ? 'Enabled' : (deliveryVal === false ? 'Not yet active' : 'Unknown')),
        el('div', { class: 'chip-row' },
          capChip(deliveryVal, 'Delivery'),
          rt && rt.channels.needs_attention > 0 ? chip(`${rt.channels.needs_attention} channel needs attention`, 'danger') : null
        )
      )
    );

    const runtimeCard = rt
      ? el('section', { class: 'card stack-tight', 'aria-labelledby': 'dash-runtime-h' },
          el('div', { class: 'page-header' },
            el('div', {},
              el('h2', { id: 'dash-runtime-h' }, 'Runtime engine & component heartbeats'),
              el('p', { class: 'muted small' }, 'Engine availability, site observations, delivery enablement, and confirmed messages are tracked separately. Freshness window: -5..60s inclusive.')
            ),
            el('div', { class: 'chip-row' },
              chip(rt.monitoring_enabled ? 'Monitoring flag: enabled' : 'Monitoring flag: disabled', rt.monitoring_enabled ? 'info' : 'inactive'),
              chip(`Channels: ${rt.channels.enabled}/${rt.channels.configured} enabled`, 'inactive')
            )
          ),
          el('div', { class: 'runtime-grid' },
            ...['scheduler', 'checker', 'delivery'].map(name => {
              const c = rt.components[name];
              return el('div', { class: 'runtime-tile', 'data-component': name },
                el('div', { class: 'runtime-tile-head' },
                  el('strong', {}, name[0].toUpperCase() + name.slice(1)),
                  componentChip(c)
                ),
                el('span', { class: 'muted small tabular' }, `Last beat: ${fmtTime(c.lastBeat)}`)
              );
            })
          ),
          el('div', { class: 'chip-row' },
            ...CHECK_ORDER.map(name => chip(
              `${CHECK_META[name].label}: ${rt.checks[name]}`,
              rt.checks[name] === 'implemented' ? 'info' : 'inactive'
            ))
          )
        )
      : null;

    const recentRows = topSites.map(s => el('tr', {},
      el('td', {},
        el('a', { href: siteHref(s.site_id) }, s.hostname),
        el('div', { class: 'muted small mono' }, s.site_id)
      ),
      el('td', {}, summarizeSiteHealth(s, siteStatuses.get(s.site_id) || null, engineFresh)),
      el('td', { class: 'tabular' }, `rev ${s.revision}`),
      el('td', {}, s.timezone),
      el('td', {},
        !isP1Backend
          ? el('a', { class: 'btn secondary', href: siteHref(s.site_id, 'checks') }, 'Checks')
          : el('span', { class: 'tabular small muted' }, fmtTime(s.updated_at))
      )
    ));

    const inventoryCard = el('section', { class: 'card stack-tight', 'aria-labelledby': 'dash-sites-h' },
      el('div', { class: 'page-header' },
        el('h2', { id: 'dash-sites-h' }, 'Monitored sites'),
        el('div', { class: 'actions' },
          el('a', { class: 'btn primary', href: '#/sites/add' }, 'Add site'),
          el('a', { class: 'btn secondary', href: '#/sites' }, 'All sites')
        )
      ),
      loadedSites.length === 0
        ? el('p', { class: 'muted' }, 'No sites configured yet. Add a site to store its hostname, timezone, and check schedules.')
        : el('div', { class: 'table-wrap' },
            el('table', {},
              el('thead', {}, el('tr', {},
                el('th', { scope: 'col' }, 'Site & UUID'),
                el('th', { scope: 'col' }, engineFresh ? 'Observation / State' : 'State'),
                el('th', { scope: 'col' }, 'Revision'),
                el('th', { scope: 'col' }, 'Timezone'),
                el('th', { scope: 'col' }, !isP1Backend ? 'Inspect' : 'Updated')
              )),
              el('tbody', {}, ...recentRows)
            )
          )
    );

    liveSlot.replaceChildren(topBanner || '', stats, runtimeCard || '', inventoryCard);
  }

  function renderSecondaryCards() {
    incidentsSlot.replaceChildren(
      !isP1Backend
        ? el('section', { class: 'card stack-tight', 'aria-labelledby': 'dash-inc-h' },
            el('div', { class: 'page-header' },
              el('h2', { id: 'dash-inc-h' }, 'Open incidents'),
              el('a', { class: 'btn secondary', href: '#/incidents' }, 'All incidents')
            ),
            openIncidents === null
              ? banner({ tone: 'warn', title: 'Incidents could not be loaded', body: currentIncRes.message || 'Invalid incident response.' })
              : (openIncidents.length === 0
                  ? el('p', { class: 'muted' }, 'No open incidents.')
                  : el('div', { class: 'table-wrap' },
                      el('table', {},
                        el('thead', {}, el('tr', {},
                          el('th', { scope: 'col' }, 'Site'),
                          el('th', { scope: 'col' }, 'Check'),
                          el('th', { scope: 'col' }, 'State'),
                          el('th', { scope: 'col' }, 'Last code'),
                          el('th', { scope: 'col' }, 'Opened')
                        )),
                        el('tbody', {}, ...openIncidents.slice(0, 5).map(inc => el('tr', {},
                          el('td', {}, el('a', { href: siteHref(inc.site_id, 'checks') }, inc.hostname)),
                          el('td', {}, CHECK_META[inc.check] ? CHECK_META[inc.check].label : inc.check),
                          el('td', {}, incidentStateChip(inc)),
                          el('td', {}, el('code', { class: 'mono small' }, inc.last_code)),
                          el('td', { class: 'tabular small' }, fmtTime(inc.opened_at))
                        )))
                      )
                    ))
          )
        : ''
    );

    notifsSlot.replaceChildren(
      !isP1Backend
        ? el('section', { class: 'card stack-tight', 'aria-labelledby': 'dash-notif-h' },
            el('div', { class: 'page-header' },
              el('h2', { id: 'dash-notif-h' }, 'Recent notifications (outbox)'),
              el('a', { class: 'btn secondary', href: '#/notifications' }, 'Channels & outbox')
            ),
            recentNotifs === null
              ? banner({ tone: 'warn', title: 'Notifications could not be loaded', body: currentNotifRes.message || 'Invalid notification response.' })
              : (recentNotifs.length === 0
                  ? el('p', { class: 'muted' }, 'No notifications queued yet.')
                  : el('div', { class: 'table-wrap' },
                      el('table', {},
                        el('thead', {}, el('tr', {},
                          el('th', { scope: 'col' }, 'Created'),
                          el('th', { scope: 'col' }, 'Kind / Event'),
                          el('th', { scope: 'col' }, 'Destination'),
                          el('th', { scope: 'col' }, 'Outcome'),
                          el('th', { scope: 'col' }, 'Detail')
                        )),
                        el('tbody', {}, ...recentNotifs.slice(0, 5).map(n => el('tr', {},
                          el('td', { class: 'tabular small' }, fmtTime(n.created_at)),
                          el('td', {}, `${n.kind} · ${n.event}`),
                          el('td', { class: 'mono small' }, n.destination_masked),
                          el('td', {}, notificationStateChip(n)),
                          el('td', {}, el('a', { class: 'btn secondary', href: notificationHref(n.notification_id) }, 'Open'))
                        )))
                      )
                    ))
          )
        : ''
    );
  }

  const initialRt = rtRaw ? projectRuntime(rtRaw) : null;
  const hostnameVal = (initialRt && typeof initialRt.capabilities.hostname_activation === 'boolean')
    ? initialRt.capabilities.hostname_activation
    : ((access && access.capabilities && typeof access.capabilities.hostname_activation === 'boolean') ? access.capabilities.hostname_activation : (capabilities && typeof capabilities.hostname_activation === 'boolean' ? capabilities.hostname_activation : null));
  const isProxyAccess = Boolean(
    access && ((access.tls && access.tls.mode === 'proxy_managed') || (access.hostname && access.hostname.mode === 'manual_reverse_proxy'))
  );
  const accessCard = el('section', { class: 'card stack-tight', 'aria-labelledby': 'dash-access-h' },
    el('div', { class: 'page-header' },
      el('h2', { id: 'dash-access-h' }, 'Panel access & hostname status'),
      el('a', { class: 'btn secondary', href: '#/settings/access' }, 'Access settings')
    ),
    access
      ? kvList([
          [isProxyAccess ? 'Configured public origin' : 'Bootstrap origin', el('code', { class: 'mono' }, access.origin)],
          ['TLS mode', isProxyAccess ? 'proxy_managed (front proxy; cert not validated by app)' : (access.tls ? access.tls.mode : '—')],
          ['Panel hostname', access.hostname && access.hostname.mode ? `${access.hostname.status} (${access.hostname.mode})` : ((access.hostname && access.hostname.status) || 'not_configured')],
          ['Hostname activation', capChip(hostnameVal, 'Hostname activation')]
        ])
      : el('p', { class: 'muted small' }, 'Panel access status could not be loaded.')
  );
  renderLiveSections(initialRt);
  renderSecondaryCards();
  resetExpiry(rtRaw);

  screen.replaceChildren(
    el('div', { class: 'page-header' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Dashboard'),
        el('p', { class: 'muted' }, 'Standalone Domain Manager runtime health, observations, incidents, and notification outbox.')
      ),
      el('div', { class: 'actions' },
        el('a', { class: 'btn primary', href: '#/sites/add' }, 'Add site'),
        el('a', { class: 'btn secondary', href: '#/notifications' }, 'Notifications')
      )
    ),
    flash || '',
    liveSlot,
    incidentsSlot,
    notifsSlot,
    accessCard
  );
  announce(`Dashboard loaded: ${activeSites.length} active sites, ${stoppedSites.length} stopped sites.`);

  return {
    initialError: runtimeFailed ? (runtimeRes.message || 'runtime unavailable') : null,
    async refreshInPlace(pollSignal) {
      const [sRes, aRes, rRes, iRes, nRes] = await Promise.all([
        api.listSites({ state: 'all', limit: 200 }, pollSignal),
        api.getAccessSettings(pollSignal),
        api.getRuntime(pollSignal),
        api.listIncidents({ state: 'open', limit: 20 }, pollSignal),
        api.listNotifications({ limit: 8 }, pollSignal)
      ]);
      if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };

      if (sRes.kind === 'ok') {
        loadedSites = Array.isArray(sRes.data.sites) ? sRes.data.sites : [];
        activeSites = loadedSites.filter(s => s.state === 'active');
        stoppedSites = loadedSites.filter(s => s.state === 'stopped');
        hasMore = Boolean(sRes.data.next_cursor);
        topSites = loadedSites.slice(0, 6);
      }
      if (aRes.kind === 'ok') access = aRes.data;

      currentRuntimeRes = rRes;
      rtRaw = rRes.kind === 'ok' ? rRes.data : null;
      const nowP1 = rRes.kind === 'refused' && rRes.status === 404 && isP1Backend;
      isP1Backend = nowP1;
      runtimeFailed = rRes.kind !== 'ok' && !nowP1;

      currentIncRes = iRes;
      openIncidents = iRes.kind === 'ok' ? iRes.data.incidents : null;
      currentNotifRes = nRes;
      recentNotifs = nRes.kind === 'ok' ? nRes.data.notifications : null;

      siteStatuses = new Map();
      let siteStatusErr = null;
      if (!isP1Backend && !runtimeFailed) {
        const statusResults = await Promise.all(topSites.map(s => api.getSiteStatus(s.site_id, pollSignal)));
        if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };
        topSites.forEach((s, i) => {
          const st = statusResults[i];
          if (st && st.kind === 'ok') siteStatuses.set(s.site_id, st.data);
          else if (st && !siteStatusErr) siteStatusErr = st.message || 'site status unavailable';
        });
      }

      renderLiveSections(rtRaw ? projectRuntime(rtRaw) : null);
      renderSecondaryCards();
      resetExpiry(rtRaw);

      const failed = sRes.kind !== 'ok' || runtimeFailed || Boolean(siteStatusErr);
      return { ok: !failed, error: failed ? (rRes.message || sRes.message || siteStatusErr || 'refresh failed') : null };
    }
  };
}
