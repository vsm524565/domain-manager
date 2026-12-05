// Per-site P2a Check Status & 30-day Results view (#/sites/<uuid>/checks).
// Enforces §6.4 per-check freshness: ONLY freshness === 'fresh' with a fresh
// runtime engine justifies current healthy/failing target claims. Non-fresh
// last_result values are shown explicitly as historical with timestamp and
// never produce a green current-health chip.

import { CHECK_META, CHECK_ORDER } from './api-client.js';
import { banner, chip, el, fmtTime, kvList } from './dom.js';
import { projectRuntime, watchSnapshotExpiry } from './freshness-clock.js';
import { siteHref } from './router.js';

export function formatCheckDetail(checkName, detail) {
  if (!detail || typeof detail !== 'object') return '—';
  if (checkName === 'dns') {
    const parts = [];
    if (Number.isInteger(detail.a)) parts.push(`A: ${detail.a}`);
    if (Number.isInteger(detail.aaaa)) parts.push(`AAAA: ${detail.aaaa}`);
    return parts.length ? parts.join(' · ') : '—';
  }
  if (checkName === 'https') {
    const parts = [];
    if (Number.isInteger(detail.status)) parts.push(`HTTP ${detail.status}`);
    if (Number.isInteger(detail.redirects)) parts.push(`${detail.redirects} redirect${detail.redirects === 1 ? '' : 's'}`);
    return parts.length ? parts.join(' · ') : '—';
  }
  if (checkName === 'tls') {
    const parts = [];
    if (Number.isInteger(detail.days_left)) parts.push(`${detail.days_left}d remaining`);
    if (detail.warning === true) parts.push('warning (<14d)');
    return parts.length ? parts.join(' · ') : '—';
  }
  if (checkName === 'http') {
    if (Number.isInteger(detail.status)) return `HTTP ${detail.status}`;
    return '—';
  }
  return '—';
}

export function freshnessChip(freshness, engineFresh = true) {
  if (freshness === 'unsupported') return chip('Unsupported (P2b)', 'inactive');
  if (freshness === 'stopped') return chip('Stopped', 'inactive');
  if (freshness === 'disabled') return chip('Disabled', 'inactive');
  if (freshness === 'pending') return chip('Pending (awaiting fresh run)', 'inactive');
  if (freshness === 'stale') return chip('Stale (overdue)', 'warn');
  if (freshness === 'future') return chip('Future (clock skew)', 'warn');
  if (freshness === 'unavailable') return chip('Unavailable (engine/worker down)', 'warn');
  if (freshness === 'fresh') {
    return engineFresh ? chip('Fresh', 'info') : chip('Unavailable (engine not fresh)', 'warn');
  }
  return chip('Unknown', 'warn');
}

// Current target health chip: ONLY fresh observations with a fresh engine may
// display current OK/Fail/Error target claims.
export function checkStatusChip(entry, { engineFresh = true } = {}) {
  if (!entry) return chip('Unknown', 'warn');
  if (entry.support === 'unsupported' || entry.freshness === 'unsupported') {
    return chip('Unsupported (P2b)', 'inactive');
  }
  if (!engineFresh || entry.freshness !== 'fresh') {
    return freshnessChip(entry.freshness, engineFresh);
  }
  const r = entry.last_result;
  if (!r) return chip('Pending (awaiting fresh run)', 'inactive');
  if (r.outcome === 'ok') {
    if (r.check === 'tls' && r.detail && r.detail.warning === true) {
      return chip('OK · TLS warning', 'warn');
    }
    return chip('OK', 'ok');
  }
  if (r.outcome === 'fail') return chip(`Fail (${r.code})`, 'danger');
  if (r.outcome === 'error') return chip(`Error (${r.code})`, 'warn');
  return chip('Unsupported (P2b)', 'inactive');
}

// Historical result row chip for /results (never claims current live target health).
export function historicalResultChip(r) {
  if (!r) return chip('—', 'inactive');
  if (r.outcome === 'ok') {
    if (r.check === 'tls' && r.detail && r.detail.warning === true) return chip('ok · TLS warning', 'warn');
    return chip('ok (recorded)', 'info');
  }
  if (r.outcome === 'fail') return chip(`fail (${r.code})`, 'danger');
  if (r.outcome === 'error') return chip(`error (${r.code})`, 'warn');
  if (r.outcome === 'unsupported') return chip('unsupported', 'inactive');
  return chip('unknown', 'warn');
}

export function formatNextRun(entry, siteState) {
  if (!entry) return '—';
  if (entry.support === 'unsupported' || entry.freshness === 'unsupported') return 'Not scheduled (unsupported in P2a)';
  if (siteState === 'stopped' || entry.freshness === 'stopped') return 'Stopped (no scheduled runs)';
  if (!entry.enabled || entry.freshness === 'disabled') return 'Disabled';
  if (entry.next_run) return fmtTime(entry.next_run);
  if (entry.freshness === 'unavailable') return 'Unavailable (paused / worker down)';
  return '—';
}

export function runtimeFreshnessBanner(runtimeRes) {
  if (!runtimeRes) return null;
  if (runtimeRes.kind === 'refused' && runtimeRes.status === 404) {
    return banner({
      tone: 'inactive',
      role: 'status',
      title: 'Monitoring runtime endpoint not active on this server',
      body: 'Live check execution is not available on this backend version.'
    });
  }
  if (runtimeRes.kind !== 'ok') {
    return banner({
      tone: 'warn',
      role: 'alert',
      title: 'Runtime health unknown — live health claims withdrawn',
      body: `${runtimeRes.message || 'Could not validate /api/v1/runtime.'} Past observations below are historical records only; do not assume checks are currently running.`
    });
  }
  const rt = runtimeRes.data;
  if (!rt.monitoring_enabled) {
    return banner({
      tone: 'inactive',
      role: 'status',
      title: 'Monitoring is currently disabled on this host',
      body: 'Enable monitoring via the host CLI (domain-manager monitoring enable) and restart serve. Past results below are historical only.'
    });
  }
  if (!rt.engineFresh) {
    const sched = rt.components.scheduler.effectiveState;
    const chk = rt.components.checker.effectiveState;
    return banner({
      tone: 'warn',
      role: 'alert',
      title: rt.snapshotExpired
        ? 'Runtime snapshot expired — current health unknown'
        : 'Monitoring engine heartbeat not fresh — current health unknown',
      body: `Scheduler: ${sched}, Checker: ${chk} (freshness window is -5..60s inclusive). Last recorded observations remain visible below as historical records only.`
    });
  }
  return null;
}

export async function renderSiteChecks({ screen, api, siteId, checkFilter = '', announce, signal }) {
  let activeCheck = CHECK_ORDER.includes(checkFilter) ? checkFilter : '';

  const [siteRes, statusRes, runtimeRes, resultsRes] = await Promise.all([
    api.getSite(siteId, signal),
    api.getSiteStatus(siteId, signal),
    api.getRuntime(signal),
    api.getSiteResults(siteId, { check: activeCheck, limit: 30 }, signal)
  ]);

  if (signal && signal.aborted) return null;

  if (siteRes.kind !== 'ok') {
    screen.replaceChildren(
      el('p', {}, el('a', { href: '#/sites' }, '← Back to Sites')),
      el('h1', { id: 'page-title' }, 'Site checks unavailable'),
      banner({ tone: 'danger', title: 'Could not load site', body: siteRes.message })
    );
    announce('Failed to load site checks.');
    return { initialFailed: true, retryable: siteRes.status !== 404, error: siteRes.message || 'Could not load site' };
  }

  const site = siteRes.data.site;
  let currentRuntimeRes = runtimeRes;
  let currentStatusRes = statusRes;
  let rtRaw = runtimeRes.kind === 'ok' ? runtimeRes.data : null;
  let statusData = statusRes.kind === 'ok' ? statusRes.data : null;

  let results = resultsRes.kind === 'ok' ? [...resultsRes.data.results] : [];
  let resultsCursor = resultsRes.kind === 'ok' ? (resultsRes.data.next_cursor || null) : null;
  let resultsErr = resultsRes.kind === 'ok' ? null : (resultsRes.message || 'Could not load check results.');
  let loadingResults = false;

  const liveStatusSlot = el('div', { id: 'checks-live-slot', class: 'stack' });
  let stopExpiry = null;

  function resetExpiry(raw) {
    if (stopExpiry) {
      stopExpiry();
      stopExpiry = null;
    }
    if (raw) {
      stopExpiry = watchSnapshotExpiry({ snapshot: raw, signal, onUpdate: projected => renderLiveBoard(projected) });
    }
  }
  if (signal) signal.addEventListener('abort', () => resetExpiry(null), { once: true });

  function renderLiveBoard(projectedRt) {
    const effectiveRuntimeRes = projectedRt ? { kind: 'ok', data: projectedRt } : currentRuntimeRes;
    const engineFresh = Boolean(projectedRt && projectedRt.engineFresh === true);
    const statusSection = (() => {
      if (!statusData) {
        return banner({
          tone: currentStatusRes.status === 404 ? 'inactive' : 'warn',
          title: currentStatusRes.status === 404 ? 'Check status not available on this server' : 'Site check status unreadable or unavailable',
          body: currentStatusRes.message || 'No live per-check status could be validated.'
        });
      }
      const cards = CHECK_ORDER.map(name => {
        const entry = statusData.checks[name];
        const unsupported = entry.support === 'unsupported' || entry.freshness === 'unsupported';
        const isFreshLive = engineFresh && entry.freshness === 'fresh';
        const last = entry.last_result;
        const inc = entry.open_incident;

        const obsLabel = isFreshLive ? 'Current observation' : 'Historical last result (not current)';
        const obsSummary = last
          ? `${last.outcome} (${last.code}) · ${fmtTime(last.finished_at)}`
          : 'None recorded for current generation';

        return el('article', { class: `check-card${unsupported ? ' unsupported' : ''}`, 'data-check': name, 'data-freshness': entry.freshness },
          el('div', { class: 'check-card-head' },
            el('h3', {}, CHECK_META[name].label),
            el('div', { class: 'chip-row' },
              unsupported ? chip('Unsupported (P2b)', 'inactive') : chip(entry.enabled ? 'Enabled' : 'Disabled', entry.enabled ? 'info' : 'inactive'),
              !unsupported ? checkStatusChip(entry, { engineFresh }) : null
            )
          ),
          unsupported
            ? el('p', { class: 'muted small' }, 'Explicitly unsupported in P2a (planned for P2b). Never scheduled, never opens incidents, and never reports synthetic health.')
            : kvList([
                ['Freshness', isFreshLive ? entry.freshness : (entry.freshness === 'fresh' ? 'expired' : entry.freshness)],
                [obsLabel, obsSummary],
                ['Detail', last ? formatCheckDetail(name, last.detail) : '—'],
                ['Latency', last ? `${last.latency_ms} ms` : '—'],
                ['Next due', formatNextRun(entry, site.state)]
              ]),
          inc
            ? banner({
                tone: 'danger',
                role: 'status',
                title: `Open incident (${inc.last_code})`,
                body: `Opened ${fmtTime(inc.opened_at)}.`,
                actions: [el('a', { class: 'btn secondary', href: `#/incidents?state=open&site=${encodeURIComponent(site.site_id)}` }, 'View incidents')]
              })
            : null
        );
      });

      return el('section', { class: 'card stack-tight', 'aria-labelledby': 'checks-board-h' },
        el('div', { class: 'page-header' },
          el('div', {},
            el('h2', { id: 'checks-board-h' }, 'Per-check status'),
            el('p', { class: 'muted small' }, `Site generation ${statusData.generation}. Only "fresh" observations with a fresh engine justify current target health. Restored generations and re-enabled checks stay pending until a fresh run completes.`)
          )
        ),
        el('div', { class: 'check-status-grid' }, ...cards)
      );
    })();

    liveStatusSlot.replaceChildren(
      runtimeFreshnessBanner(effectiveRuntimeRes) || '',
      site.state === 'stopped'
        ? banner({
            tone: 'inactive',
            role: 'status',
            title: 'Site is stopped — historical observations only',
            body: `Stopped at ${fmtTime(site.stopped_at)}. Future checks and unsent alerts are suppressed. Restoring starts fresh-generation checks only.`
          })
        : '',
      statusSection
    );
  }

  renderLiveBoard(rtRaw ? projectRuntime(rtRaw) : null);
  resetExpiry(rtRaw);

  const resultsHost = el('div', { class: 'stack-tight' });

  async function loadResults(checkName, append = false) {
    loadingResults = true;
    resultsErr = null;
    drawResults();
    const res = await api.getSiteResults(siteId, { check: checkName, limit: 30, cursor: append ? resultsCursor : null });
    loadingResults = false;
    if (res.kind === 'ok') {
      if (append) results.push(...res.data.results);
      else results = [...res.data.results];
      resultsCursor = res.data.next_cursor || null;
    } else {
      resultsErr = res.message || 'Could not load check results.';
    }
    drawResults();
  }

  function drawResults() {
    if (resultsErr) {
      resultsHost.replaceChildren(banner({ tone: 'warn', title: 'Check results unavailable', body: resultsErr }));
      return;
    }
    if (loadingResults && results.length === 0) {
      resultsHost.replaceChildren(el('p', { class: 'muted' }, 'Loading check results…'));
      return;
    }
    if (results.length === 0) {
      resultsHost.replaceChildren(el('p', { class: 'muted' }, 'No check results recorded for this filter yet (results are retained for 30 days).'));
      return;
    }
    const rows = results.map(r => el('tr', {},
      el('td', { class: 'tabular small' }, fmtTime(r.finished_at)),
      el('td', {}, CHECK_META[r.check] ? CHECK_META[r.check].label : r.check),
      el('td', {}, historicalResultChip(r)),
      el('td', {}, el('code', { class: 'mono small' }, r.code)),
      el('td', { class: 'small' }, formatCheckDetail(r.check, r.detail)),
      el('td', { class: 'tabular small' }, `${r.latency_ms} ms`),
      el('td', { class: 'tabular small muted' }, fmtTime(r.scheduled_at))
    ));
    resultsHost.replaceChildren(
      el('div', { class: 'table-wrap' },
        el('table', {},
          el('caption', { class: 'sr-only' }, 'Recorded check results'),
          el('thead', {}, el('tr', {},
            el('th', { scope: 'col' }, 'Finished'),
            el('th', { scope: 'col' }, 'Check'),
            el('th', { scope: 'col' }, 'Recorded outcome'),
            el('th', { scope: 'col' }, 'Code'),
            el('th', { scope: 'col' }, 'Detail'),
            el('th', { scope: 'col' }, 'Latency'),
            el('th', { scope: 'col' }, 'Scheduled')
          )),
          el('tbody', {}, ...rows)
        )
      ),
      resultsCursor
        ? el('div', { class: 'actions' },
            el('button', {
              type: 'button',
              class: 'btn secondary',
              disabled: loadingResults,
              onClick: () => loadResults(activeCheck, true)
            }, loadingResults ? 'Loading…' : 'Load older results')
          )
        : null
    );
  }

  const checkSelect = el('select', {
    id: 'results-check-filter',
    onChange: ev => {
      activeCheck = ev.target.value;
      loadResults(activeCheck, false);
    }
  },
    el('option', { value: '', selected: activeCheck === '' }, 'All checks'),
    ...CHECK_ORDER.map(name => el('option', { value: name, selected: activeCheck === name }, CHECK_META[name].label))
  );

  drawResults();

  screen.replaceChildren(
    el('p', {}, el('a', { href: siteHref(site.site_id) }, `← Back to ${site.hostname}`)),
    el('div', { class: 'page-header' },
      el('div', {},
        el('h1', { id: 'page-title' }, `Checks & results · ${site.hostname}`),
        el('div', { class: 'chip-row' },
          chip(site.state === 'stopped' ? 'Stopped (historical)' : 'Active', site.state === 'stopped' ? 'inactive' : 'info'),
          chip(`Revision ${site.revision}`, 'inactive')
        )
      ),
      el('div', { class: 'actions' },
        el('a', { class: 'btn secondary', href: `#/incidents?state=all&site=${encodeURIComponent(site.site_id)}` }, 'Site incidents'),
        el('a', { class: 'btn secondary', href: siteHref(site.site_id, 'edit') }, 'Edit schedules')
      )
    ),
    liveStatusSlot,
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'results-history-h' },
      el('div', { class: 'page-header' },
        el('div', {},
          el('h2', { id: 'results-history-h' }, 'Historical check results (30-day retention)'),
          el('p', { class: 'muted small' }, 'Newest first across generations. Historical records alone do not claim current target health.')
        ),
        el('div', { class: 'field' },
          el('label', { for: 'results-check-filter' }, 'Check'),
          checkSelect
        )
      ),
      resultsHost
    )
  );
  announce(`Loaded checks and results for ${site.hostname}.`);

  const initErr = (runtimeRes.kind !== 'ok' && runtimeRes.status !== 404)
    ? (runtimeRes.message || 'runtime unavailable')
    : ((statusRes.kind !== 'ok' && statusRes.status !== 404)
        ? (statusRes.message || 'site status unavailable')
        : ((resultsRes.kind !== 'ok' && resultsRes.status !== 404) ? (resultsRes.message || 'results unavailable') : null));

  return {
    initialError: initErr,
    async refreshInPlace(pollSignal) {
      const [sRes, rRes, resList] = await Promise.all([
        api.getSiteStatus(siteId, pollSignal),
        api.getRuntime(pollSignal),
        api.getSiteResults(siteId, { check: activeCheck, limit: Math.min(200, Math.max(30, results.length || 30)) }, pollSignal)
      ]);
      if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };

      currentStatusRes = sRes;
      currentRuntimeRes = rRes;
      rtRaw = rRes.kind === 'ok' ? rRes.data : null;
      statusData = sRes.kind === 'ok' ? sRes.data : null;
      renderLiveBoard(rtRaw ? projectRuntime(rtRaw) : null);
      resetExpiry(rtRaw);

      if (resList.kind === 'ok') {
        results = [...resList.data.results];
        resultsCursor = resList.data.next_cursor || null;
        resultsErr = null;
      } else if (results.length === 0) {
        resultsErr = resList.message || 'Could not refresh check results.';
      }
      drawResults();

      const failed = rRes.kind !== 'ok' || sRes.kind !== 'ok' || resList.kind !== 'ok';
      return { ok: !failed, error: failed ? (rRes.message || sRes.message || resList.message || 'refresh failed') : null };
    }
  };
}
