// Incidents view (#/incidents) for standalone Domain Manager (P2a).
// Reflects exact §6.2 lifecycle: 2 consecutive failing results open an incident,
// 1 ok recovers it; site_stopped / check_disabled resolve without sending alerts;
// unsupported checks never alter incidents.

import { CHECK_META } from './api-client.js';
import { banner, chip, el, fmtTime } from './dom.js';
import { projectRuntime, watchSnapshotExpiry } from './freshness-clock.js';
import { siteHref } from './router.js';
import { runtimeFreshnessBanner } from './views-site-checks.js';

export function incidentStateChip(inc) {
  if (inc.state === 'open') return chip('Open', 'danger');
  if (inc.resolution === 'recovered') return chip('Resolved · recovered', 'ok');
  if (inc.resolution === 'site_stopped') return chip('Resolved · site stopped', 'inactive');
  if (inc.resolution === 'check_disabled') return chip('Resolved · check disabled', 'inactive');
  return chip('Resolved', 'inactive');
}

export async function renderIncidents({ screen, api, stateFilter = 'open', siteId = null, announce, signal }) {
  const [incRes, sitesRes, runtimeRes] = await Promise.all([
    api.listIncidents({ state: stateFilter, siteId: siteId || '', limit: 50 }, signal),
    api.listSites({ state: 'all', limit: 200 }, signal),
    api.getRuntime(signal)
  ]);

  if (signal && signal.aborted) return null;

  if (incRes.kind !== 'ok') {
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Incidents'),
      banner({
        tone: incRes.status === 404 ? 'inactive' : 'danger',
        title: incRes.status === 404 ? 'Incidents not available on this server' : 'Could not load incidents',
        body: incRes.message || 'Incident data could not be validated.'
      })
    );
    announce('Failed to load incidents.');
    return { initialFailed: true, retryable: incRes.status !== 404, error: incRes.message || 'Could not load incidents' };
  }

  const sites = sitesRes.kind === 'ok' ? (sitesRes.data.sites || []) : [];
  let incidents = [...incRes.data.incidents];
  let nextCursor = incRes.data.next_cursor || null;
  let loadingMore = false;

  const listHost = el('div', { class: 'stack' });
  const moreHost = el('div', { class: 'actions' });

  function buildHref(nextState, nextSite) {
    const q = new URLSearchParams({ state: nextState });
    if (nextSite) q.set('site', nextSite);
    return `#/incidents?${q.toString()}`;
  }

  function drawList() {
    if (incidents.length === 0) {
      listHost.replaceChildren(
        el('div', { class: 'card' },
          el('p', { class: 'muted' }, `No ${stateFilter === 'all' ? '' : `${stateFilter} `}incidents recorded${siteId ? ' for this site' : ''}.`)
        )
      );
    } else {
      const rows = incidents.map(inc => el('tr', {},
        el('td', {},
          el('a', { href: siteHref(inc.site_id, 'checks') }, inc.hostname),
          el('div', { class: 'muted small mono' }, inc.site_id)
        ),
        el('td', {}, CHECK_META[inc.check] ? CHECK_META[inc.check].label : inc.check),
        el('td', {}, incidentStateChip(inc)),
        el('td', {}, el('code', { class: 'mono small' }, inc.last_code)),
        el('td', { class: 'tabular small' }, fmtTime(inc.opened_at)),
        el('td', { class: 'tabular small muted' }, fmtTime(inc.resolved_at)),
        el('td', {},
          el('a', { class: 'btn secondary', href: siteHref(inc.site_id, 'checks') }, 'Checks')
        )
      ));

      listHost.replaceChildren(
        el('div', { class: 'card table-wrap' },
          el('table', {},
            el('caption', { class: 'sr-only' }, 'Monitoring incidents'),
            el('thead', {}, el('tr', {},
              el('th', { scope: 'col' }, 'Site'),
              el('th', { scope: 'col' }, 'Check'),
              el('th', { scope: 'col' }, 'State & resolution'),
              el('th', { scope: 'col' }, 'Last code'),
              el('th', { scope: 'col' }, 'Opened'),
              el('th', { scope: 'col' }, 'Resolved'),
              el('th', { scope: 'col' }, 'Inspect')
            )),
            el('tbody', {}, ...rows)
          )
        )
      );
    }

    moreHost.replaceChildren(
      nextCursor
        ? el('button', {
            type: 'button',
            class: 'btn secondary',
            disabled: loadingMore,
            onClick: async () => {
              if (loadingMore || !nextCursor) return;
              loadingMore = true;
              drawList();
              const next = await api.listIncidents({ state: stateFilter, siteId: siteId || '', limit: 50, cursor: nextCursor });
              loadingMore = false;
              if (next.kind === 'ok') {
                incidents.push(...next.data.incidents);
                nextCursor = next.data.next_cursor || null;
              }
              drawList();
            }
          }, loadingMore ? 'Loading…' : 'Load older incidents')
        : ''
    );
  }

  const siteSelect = el('select', {
    id: 'incident-site-filter',
    onChange: ev => {
      window.location.hash = buildHref(stateFilter, ev.target.value);
    }
  },
    el('option', { value: '', selected: !siteId }, 'All sites'),
    ...sites.map(s => el('option', { value: s.site_id, selected: s.site_id === siteId }, `${s.hostname} (${s.state})`))
  );

  const filterCard = el('div', { class: 'card page-header' },
    el('div', { class: 'actions', role: 'group', 'aria-label': 'Filter incidents by state' },
      ...['open', 'resolved', 'all'].map(st => el('a', {
        class: stateFilter === st ? 'btn primary' : 'btn secondary',
        href: buildHref(st, siteId),
        'aria-current': stateFilter === st ? 'true' : null
      }, st[0].toUpperCase() + st.slice(1)))
    ),
    el('div', { class: 'field' },
      el('label', { for: 'incident-site-filter' }, 'Site filter'),
      siteSelect
    )
  );

  drawList();

  let currentRuntimeRes = runtimeRes;
  let rtRaw = runtimeRes.kind === 'ok' ? runtimeRes.data : null;
  const runtimeSlot = el('div', { id: 'incidents-runtime-slot' });
  let stopExpiry = null;

  function renderRuntimeBanner(projectedRt) {
    const res = projectedRt ? { kind: 'ok', data: projectedRt } : currentRuntimeRes;
    runtimeSlot.replaceChildren(runtimeFreshnessBanner(res) || '');
  }
  function resetExpiry(raw) {
    if (stopExpiry) {
      stopExpiry();
      stopExpiry = null;
    }
    if (raw) {
      stopExpiry = watchSnapshotExpiry({ snapshot: raw, signal, onUpdate: projected => renderRuntimeBanner(projected) });
    }
  }
  if (signal) signal.addEventListener('abort', () => resetExpiry(null), { once: true });

  renderRuntimeBanner(rtRaw ? projectRuntime(rtRaw) : null);
  resetExpiry(rtRaw);

  screen.replaceChildren(
    el('div', { class: 'page-header' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Incidents'),
        el('p', { class: 'muted' }, 'Two consecutive failing results open an incident; one OK recovers it. Stopping a site or disabling a check resolves without alerting. Resolved incidents are kept 90 days.')
      ),
      el('div', { class: 'actions' },
        el('a', { class: 'btn secondary', href: '#/notifications' }, 'Notifications')
      )
    ),
    runtimeSlot,
    filterCard,
    listHost,
    moreHost
  );
  announce(`Loaded ${incidents.length} ${stateFilter} incidents.`);

  return {
    initialError: (runtimeRes.kind !== 'ok' && runtimeRes.status !== 404) ? (runtimeRes.message || 'runtime unavailable') : null,
    async refreshInPlace(pollSignal) {
      const [iRes, rRes] = await Promise.all([
        api.listIncidents({ state: stateFilter, siteId: siteId || '', limit: Math.min(200, Math.max(50, incidents.length || 50)) }, pollSignal),
        api.getRuntime(pollSignal)
      ]);
      if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };
      currentRuntimeRes = rRes;
      rtRaw = rRes.kind === 'ok' ? rRes.data : null;
      renderRuntimeBanner(rtRaw ? projectRuntime(rtRaw) : null);
      resetExpiry(rtRaw);
      if (iRes.kind === 'ok') {
        incidents = [...iRes.data.incidents];
        nextCursor = iRes.data.next_cursor || null;
        drawList();
      }
      const failed = iRes.kind !== 'ok' || rRes.kind !== 'ok';
      return { ok: !failed, error: failed ? (rRes.message || iRes.message || 'refresh failed') : null };
    }
  };
}
