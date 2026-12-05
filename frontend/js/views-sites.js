// Site inventory (#/sites) and Site detail (#/sites/<uuid>).
// Every route and link uses immutable UUID site_id values; active state never
// shows simulated green health while monitoring_active is false.

import { CHECK_META, CHECK_ORDER } from './api-client.js';
import { banner, chip, el, fmtTime, kvList } from './dom.js';
import { projectRuntime, watchSnapshotExpiry } from './freshness-clock.js';
import { siteHref } from './router.js';
import { checkStatusChip, formatCheckDetail, formatNextRun, runtimeFreshnessBanner } from './views-site-checks.js';

function siteStateChip(state, monitoringActive) {
  if (state === 'stopped') return chip('Stopped', 'inactive');
  return chip(monitoringActive ? 'Active' : 'Active (inventory)', 'info');
}

export async function renderSitesList({ screen, api, stateFilter = 'all', capabilities, flash, announce, signal }) {
  const sites = [];
  let nextCursor = null;
  let searchTerm = '';
  let loadingMore = false;

  const first = await api.listSites({ state: stateFilter, limit: 50 }, signal);
  if (signal && signal.aborted) return null;
  if (first.kind !== 'ok') {
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Sites'),
      banner({ tone: 'danger', title: 'Could not load sites', body: first.message })
    );
    announce('Failed to load sites.');
    return { initialFailed: true, retryable: first.status !== 404, error: first.message || 'Could not load sites' };
  }
  sites.push(...(first.data.sites || []));
  nextCursor = first.data.next_cursor || null;

  const tableHost = el('div', { class: 'stack' });
  const moreSlot = el('div', { class: 'actions' });
  const monitoringOn = Boolean(capabilities && capabilities.monitoring_active);

  function drawTable() {
    const q = searchTerm.trim().toLowerCase();
    const filtered = q
      ? sites.filter(s => s.hostname.toLowerCase().includes(q) || s.site_id.toLowerCase().includes(q))
      : sites;

    if (filtered.length === 0) {
      tableHost.replaceChildren(
        el('div', { class: 'card' },
          el('p', { class: 'muted' }, sites.length === 0
            ? `No ${stateFilter === 'all' ? '' : `${stateFilter} `}sites found.`
            : 'No loaded sites match that filter.')
        )
      );
    } else {
      const rows = filtered.map(s => el('tr', {},
        el('td', {},
          el('a', { href: siteHref(s.site_id) }, s.hostname),
          el('div', { class: 'muted small mono' }, s.site_id)
        ),
        el('td', {},
          siteStateChip(s.state, monitoringOn),
          s.stopped_at ? el('div', { class: 'muted small tabular' }, `Stopped ${fmtTime(s.stopped_at)}`) : null
        ),
        el('td', { class: 'tabular' }, `rev ${s.revision}`),
        el('td', {}, s.timezone),
        el('td', {},
          el('div', { class: 'actions' },
            el('a', { class: 'btn secondary', href: siteHref(s.site_id, 'checks') }, 'Checks'),
            el('a', { class: 'btn secondary', href: siteHref(s.site_id, 'edit') }, 'Edit schedules'),
            s.state === 'active'
              ? el('a', { class: 'btn secondary', href: siteHref(s.site_id, 'stop') }, 'Stop')
              : el('a', { class: 'btn primary', href: siteHref(s.site_id, 'restore') }, 'Restore')
          )
        )
      ));

      tableHost.replaceChildren(
        el('div', { class: 'card table-wrap' },
          el('table', {},
            el('caption', { class: 'sr-only' }, 'Monitored site inventory'),
            el('thead', {}, el('tr', {},
              el('th', { scope: 'col' }, 'Hostname & site UUID'),
              el('th', { scope: 'col' }, 'State'),
              el('th', { scope: 'col' }, 'Revision'),
              el('th', { scope: 'col' }, 'Timezone'),
              el('th', { scope: 'col' }, 'Actions')
            )),
            el('tbody', {}, ...rows)
          )
        )
      );
    }

    moreSlot.replaceChildren(
      nextCursor
        ? el('button', {
            type: 'button',
            class: 'btn secondary',
            disabled: loadingMore,
            onClick: async () => {
              if (loadingMore || !nextCursor) return;
              loadingMore = true;
              drawTable();
              const res = await api.listSites({ state: stateFilter, limit: 50, cursor: nextCursor });
              loadingMore = false;
              if (res.kind === 'ok') {
                sites.push(...(res.data.sites || []));
                nextCursor = res.data.next_cursor || null;
              }
              drawTable();
            }
          }, loadingMore ? 'Loading…' : 'Load more sites')
        : ''
    );
  }

  const filterBar = el('div', { class: 'card page-header' },
    el('div', { class: 'actions', role: 'group', 'aria-label': 'Filter by site state' },
      ...['all', 'active', 'stopped'].map(st => el('a', {
        class: stateFilter === st ? 'btn primary' : 'btn secondary',
        href: `#/sites?state=${st}`,
        'aria-current': stateFilter === st ? 'true' : null
      }, st[0].toUpperCase() + st.slice(1)))
    ),
    el('div', { class: 'field' },
      el('label', { for: 'site-search', class: 'sr-only' }, 'Filter loaded sites'),
      el('input', {
        id: 'site-search',
        type: 'search',
        placeholder: 'Filter by hostname or UUID…',
        onInput: ev => { searchTerm = ev.target.value; drawTable(); }
      })
    )
  );

  drawTable();
  screen.replaceChildren(
    el('div', { class: 'page-header' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Sites'),
        el('p', { class: 'muted' }, 'Monitored website inventory identified by immutable UUID site IDs.')
      ),
      el('div', { class: 'actions' },
        el('a', { class: 'btn primary', href: '#/sites/add' }, 'Add site')
      )
    ),
    flash || '',
    filterBar,
    tableHost,
    moreSlot
  );
  announce(`Loaded ${sites.length} sites.`);

  return {
    async refreshInPlace(pollSignal) {
      const limit = Math.min(200, Math.max(50, sites.length || 50));
      const res = await api.listSites({ state: stateFilter, limit }, pollSignal);
      if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };
      if (res.kind !== 'ok') return { ok: false, error: res.message || 'could not refresh sites' };
      sites.length = 0;
      sites.push(...(res.data.sites || []));
      nextCursor = res.data.next_cursor || null;
      drawTable();
      return { ok: true };
    }
  };
}

export async function renderSiteDetail({ screen, api, siteId, capabilities, flash, announce, signal }) {
  const [siteRes, schedRes, auditRes, statusRes, runtimeRes] = await Promise.all([
    api.getSite(siteId, signal),
    api.getSiteSchedules(siteId, 3, signal),
    api.getSiteAudit(siteId, { limit: 20 }, signal),
    api.getSiteStatus(siteId, signal),
    api.getRuntime(signal)
  ]);

  if (signal && signal.aborted) return null;

  if (siteRes.kind !== 'ok') {
    screen.replaceChildren(
      el('p', {}, el('a', { href: '#/sites' }, '← Back to Sites')),
      el('h1', { id: 'page-title' }, 'Site unavailable'),
      banner({ tone: 'danger', title: siteRes.code === 'site_not_found' ? 'Site not found' : 'Could not load site', body: siteRes.message })
    );
    announce('Failed to load site.');
    return { initialFailed: true, retryable: siteRes.status !== 404, error: siteRes.message || 'Could not load site' };
  }

  const site = siteRes.data.site;
  const sched = schedRes.kind === 'ok' ? schedRes.data : null;
  const events = auditRes.kind === 'ok' ? [...(auditRes.data.events || [])] : [];
  let auditCursor = auditRes.kind === 'ok' ? auditRes.data.next_cursor : null;
  const monitoringOn = Boolean(capabilities && capabilities.monitoring_active);
  let currentRuntimeRes = runtimeRes;
  let currentStatusRes = statusRes;
  let rtRaw = runtimeRes.kind === 'ok' ? runtimeRes.data : null;
  let statusData = statusRes.kind === 'ok' ? statusRes.data : null;
  let statusLive = statusRes.kind === 'ok';
  const statusSlot = el('div', { id: 'site-detail-status-slot', class: 'stack' });
  let stopExpiry = null;

  function resetExpiry(raw) {
    if (stopExpiry) {
      stopExpiry();
      stopExpiry = null;
    }
    if (raw && statusData && statusLive) {
      stopExpiry = watchSnapshotExpiry({ snapshot: raw, signal, onUpdate: projected => renderStatusSummary(projected) });
    }
  }
  if (signal) signal.addEventListener('abort', () => resetExpiry(null), { once: true });

  function renderStatusSummary(projectedRt) {
    const isP1 = currentRuntimeRes.kind === 'refused' && currentRuntimeRes.status === 404;
    if (!statusData) {
      if (!isP1 && currentStatusRes.kind !== 'ok' && currentStatusRes.status !== 404) {
        statusSlot.replaceChildren(
          banner({
            tone: 'warn',
            role: 'alert',
            title: 'Site check status unavailable — live health claims withdrawn',
            body: currentStatusRes.message || 'Could not load /sites/<id>/status. Retrying automatically on next refresh.'
          })
        );
        return;
      }
      statusSlot.replaceChildren();
      return;
    }
    const engineFresh = Boolean(projectedRt && projectedRt.engineFresh === true);
    const canClaimCurrent = engineFresh && statusLive;
    const rtBanner = projectedRt && !engineFresh
      ? runtimeFreshnessBanner({ kind: 'ok', data: projectedRt })
      : (currentRuntimeRes.kind !== 'ok' && currentRuntimeRes.status !== 404 ? runtimeFreshnessBanner(currentRuntimeRes) : null);
    const statusErrBanner = !statusLive
      ? banner({
          tone: 'warn',
          role: 'alert',
          title: 'Site check status refresh failed — live health claims withdrawn',
          body: `${currentStatusRes.message || 'Could not refresh site check status.'} Last recorded observations below are historical only until the next successful poll.`
        })
      : null;

    statusSlot.replaceChildren(
      rtBanner || '',
      statusErrBanner || '',
      el('section', { class: 'card stack-tight' },
        el('div', { class: 'page-header' },
          el('div', {},
            el('h2', {}, 'Latest check observations'),
            el('p', { class: 'muted small' }, statusLive
              ? `Generation ${statusData.generation}. Mail DNS and Registration are explicitly unsupported in P2a.`
              : `Generation ${statusData.generation} (historical snapshot — current site status refresh failed).`)
          ),
          el('a', { class: 'btn secondary', href: siteHref(site.site_id, 'checks') }, 'Full checks & results')
        ),
        el('div', { class: 'table-wrap' },
          el('table', {},
            el('thead', {}, el('tr', {},
              el('th', { scope: 'col' }, 'Check'),
              el('th', { scope: 'col' }, 'Freshness'),
              el('th', { scope: 'col' }, 'Current status'),
              el('th', { scope: 'col' }, 'Last recorded'),
              el('th', { scope: 'col' }, 'Next due')
            )),
            el('tbody', {}, ...CHECK_ORDER.map(name => {
              const entry = statusData.checks[name];
              const unsup = entry.support === 'unsupported' || entry.freshness === 'unsupported';
              const staticOff = unsup || entry.freshness === 'disabled' || entry.freshness === 'stopped';
              const last = entry.last_result;
              const recText = unsup
                ? '—'
                : (last ? `${last.outcome} (${last.code}) · ${formatCheckDetail(name, last.detail)} · ${fmtTime(last.finished_at)}` : '—');
              const shownFresh = staticOff
                ? entry.freshness
                : (!statusLive ? 'unavailable' : (!engineFresh && entry.freshness === 'fresh' ? 'expired' : entry.freshness));
              const currentChip = !statusLive && !staticOff
                ? chip('Status unavailable (historical only)', 'warn')
                : checkStatusChip(entry, { engineFresh: canClaimCurrent });
              const nextDueText = !statusLive && !staticOff
                ? 'Unavailable (status refresh failed)'
                : formatNextRun(entry, site.state);
              return el('tr', {},
                el('td', {}, CHECK_META[name].label),
                el('td', {}, chip(shownFresh, unsup || shownFresh === 'disabled' || shownFresh === 'stopped' || shownFresh === 'pending' ? 'inactive' : (shownFresh === 'fresh' && canClaimCurrent ? 'info' : 'warn'))),
                el('td', {}, currentChip),
                el('td', { class: 'small muted' }, recText),
                el('td', { class: 'tabular small muted' }, nextDueText)
              );
            }))
          )
        )
      )
    );
  }

  renderStatusSummary(rtRaw ? projectRuntime(rtRaw) : null);
  resetExpiry(rtRaw);

  const schedRows = CHECK_ORDER.map(name => {
    const chk = (sched && sched.checks && sched.checks[name]) || site.checks[name];
    const runs = chk && Array.isArray(chk.next_runs) ? chk.next_runs : [];
    const runText = site.state === 'stopped'
      ? 'No next runs while site is stopped'
      : (!chk.enabled ? 'Disabled (schedule preserved)' : (chk.no_run_within_window ? 'No run within 8-year preview window' : (runs.length ? runs.join(' · ') : '—')));
    return el('tr', {},
      el('td', {}, CHECK_META[name].label),
      el('td', {}, chip(chk.enabled ? 'Enabled' : 'Disabled', chk.enabled ? 'info' : 'inactive')),
      el('td', { class: 'mono' }, chk.schedule),
      el('td', { class: 'tabular small muted' }, runText)
    );
  });

  const auditHost = el('div', { class: 'stack-tight' });
  function drawAudit() {
    if (events.length === 0) {
      auditHost.replaceChildren(el('p', { class: 'muted' }, 'No audit events recorded.'));
      return;
    }
    const rows = events.map(ev => el('tr', {},
      el('td', { class: 'tabular small' }, fmtTime(ev.at)),
      el('td', {}, el('code', { class: 'mono' }, ev.op)),
      el('td', {}, ev.actor),
      el('td', { class: 'tabular small' }, `${ev.from_revision ?? '—'} → ${ev.to_revision ?? '—'}`),
      el('td', { class: 'mono small muted' }, ev.request_id)
    ));
    auditHost.replaceChildren(
      el('div', { class: 'table-wrap' },
        el('table', {},
          el('thead', {}, el('tr', {},
            el('th', { scope: 'col' }, 'Time'),
            el('th', { scope: 'col' }, 'Operation'),
            el('th', { scope: 'col' }, 'Actor'),
            el('th', { scope: 'col' }, 'Revision'),
            el('th', { scope: 'col' }, 'Request ID')
          )),
          el('tbody', {}, ...rows)
        )
      ),
      auditCursor
        ? el('div', { class: 'actions' },
            el('button', {
              type: 'button',
              class: 'btn secondary',
              onClick: async () => {
                const next = await api.getSiteAudit(siteId, { limit: 20, cursor: auditCursor });
                if (next.kind === 'ok') {
                  events.push(...(next.data.events || []));
                  auditCursor = next.data.next_cursor || null;
                  drawAudit();
                }
              }
            }, 'Load older audit events')
          )
        : null
    );
  }
  drawAudit();

  screen.replaceChildren(
    el('p', {}, el('a', { href: '#/sites' }, '← Back to Sites')),
    el('div', { class: 'page-header' },
      el('div', {},
        el('h1', { id: 'page-title' }, site.hostname),
        el('div', { class: 'chip-row' },
          siteStateChip(site.state, monitoringOn),
          chip(`Revision ${site.revision}`, 'inactive'),
          !monitoringOn ? chip('Monitoring runner: not yet active', 'inactive') : null
        )
      ),
      el('div', { class: 'actions' },
        el('a', { class: 'btn secondary', href: siteHref(site.site_id, 'checks') }, 'Checks & results'),
        el('a', { class: 'btn primary', href: siteHref(site.site_id, 'edit') }, 'Edit schedules'),
        site.state === 'active'
          ? el('a', { class: 'btn danger', href: siteHref(site.site_id, 'stop') }, 'Stop monitoring')
          : el('a', { class: 'btn primary', href: siteHref(site.site_id, 'restore') }, 'Restore monitoring')
      )
    ),
    flash || '',
    site.state === 'stopped'
      ? banner({
          tone: 'inactive',
          role: 'status',
          title: 'This site is stopped (historical read-only schedule state)',
          body: `Stopped at ${fmtTime(site.stopped_at)}. Immutable site UUID, schedules, and audit history are retained. Restore to return this site to Active inventory.`
        })
      : '',
    el('section', { class: 'card' },
      el('h2', {}, 'Site identity'),
      kvList([
        ['Immutable site UUID', el('code', { class: 'mono' }, site.site_id)],
        ['Normalized hostname', el('code', { class: 'mono' }, site.hostname)],
        ['Timezone', site.timezone],
        ['Created', fmtTime(site.created_at)],
        ['Last updated', fmtTime(site.updated_at)],
        ['Stopped at', fmtTime(site.stopped_at)]
      ])
    ),
    statusSlot,
    el('section', { class: 'card stack-tight' },
      el('h2', {}, 'Check schedules & next runs'),
      !monitoringOn
        ? el('p', { class: 'muted small' }, 'Next-run times are previewed from the schedule definition; monitoring runner is not yet active in P1.')
        : null,
      el('div', { class: 'table-wrap' },
        el('table', {},
          el('thead', {}, el('tr', {},
            el('th', { scope: 'col' }, 'Check'),
            el('th', { scope: 'col' }, 'Enabled'),
            el('th', { scope: 'col' }, 'Cron schedule'),
            el('th', { scope: 'col' }, 'Next runs')
          )),
          el('tbody', {}, ...schedRows)
        )
      )
    ),
    el('section', { class: 'card stack-tight' },
      el('h2', {}, 'Audit history'),
      auditHost
    )
  );
  announce(`Loaded site ${site.hostname}.`);

  const initIsP1 = runtimeRes.kind === 'refused' && runtimeRes.status === 404;
  const initialError = (!initIsP1 && runtimeRes.kind !== 'ok')
    ? (runtimeRes.message || 'runtime unavailable')
    : ((!initIsP1 && statusRes.kind !== 'ok' && statusRes.status !== 404) ? (statusRes.message || 'site status unavailable') : null);

  return {
    initialError,
    async refreshInPlace(pollSignal) {
      const [sRes, rRes] = await Promise.all([
        api.getSiteStatus(siteId, pollSignal),
        api.getRuntime(pollSignal)
      ]);
      if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };
      currentRuntimeRes = rRes;
      currentStatusRes = sRes;
      rtRaw = rRes.kind === 'ok' ? rRes.data : null;
      statusLive = sRes.kind === 'ok';
      if (sRes.kind === 'ok') statusData = sRes.data;
      renderStatusSummary(rtRaw ? projectRuntime(rtRaw) : null);
      resetExpiry(statusLive ? rtRaw : null);
      const isP1 = rRes.kind === 'refused' && rRes.status === 404;
      const failed = (!isP1 && rRes.kind !== 'ok') || (!isP1 && sRes.kind !== 'ok');
      return { ok: !failed, error: failed ? (rRes.message || sRes.message || 'status unavailable') : null };
    }
  };
}
