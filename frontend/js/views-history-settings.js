// History view (#/history) and Settings -> Access view (#/settings/access).
// History clearly separates stopped/historical sites and immutable per-site audit logs.
// Settings -> Access keeps panel hostname/TLS strictly separate from monitored sites
// and truthfully reports P1 hostname_activation: false with zero activation claims.

import { banner, chip, el, fmtTime, kvList } from './dom.js';
import { siteHref } from './router.js';

export async function renderHistory({ screen, api, selectedSiteId, flash, announce, signal }) {
  const [stoppedRes, allRes] = await Promise.all([
    api.listSites({ state: 'stopped', limit: 100 }, signal),
    api.listSites({ state: 'all', limit: 200 }, signal)
  ]);

  if (stoppedRes.kind !== 'ok' || allRes.kind !== 'ok') {
    const err = stoppedRes.kind !== 'ok' ? stoppedRes : allRes;
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'History & Stopped sites'),
      banner({ tone: 'danger', title: 'Could not load history', body: err.message })
    );
    announce('Failed to load history.');
    return;
  }

  const stoppedSites = stoppedRes.data.sites || [];
  const allSites = allRes.data.sites || [];
  let activeAuditSiteId = selectedSiteId || (stoppedSites[0] && stoppedSites[0].site_id) || (allSites[0] && allSites[0].site_id) || null;
  let auditEvents = [];
  let auditCursor = null;
  let auditError = null;
  let loadingAudit = false;

  const auditHost = el('div', { class: 'stack-tight' });

  async function loadAudit(siteId, append = false) {
    if (!siteId) {
      auditEvents = [];
      auditCursor = null;
      auditError = null;
      drawAudit();
      return;
    }
    loadingAudit = true;
    auditError = null;
    drawAudit();
    const res = await api.getSiteAudit(siteId, { limit: 30, cursor: append ? auditCursor : null });
    loadingAudit = false;
    if (res.kind === 'ok') {
      if (append) auditEvents.push(...(res.data.events || []));
      else auditEvents = [...(res.data.events || [])];
      auditCursor = res.data.next_cursor || null;
    } else {
      auditError = res.message || 'Could not load audit trail.';
    }
    drawAudit();
  }

  function drawAudit() {
    if (!activeAuditSiteId) {
      auditHost.replaceChildren(el('p', { class: 'muted' }, 'No sites available to inspect.'));
      return;
    }
    if (auditError) {
      auditHost.replaceChildren(banner({ tone: 'danger', title: 'Audit unavailable', body: auditError }));
      return;
    }
    if (loadingAudit && auditEvents.length === 0) {
      auditHost.replaceChildren(el('p', { class: 'muted' }, 'Loading audit events…'));
      return;
    }
    if (auditEvents.length === 0) {
      auditHost.replaceChildren(el('p', { class: 'muted' }, 'No audit events recorded for this site.'));
      return;
    }

    const rows = auditEvents.map(ev => el('tr', {},
      el('td', { class: 'tabular small' }, fmtTime(ev.at)),
      el('td', {}, el('code', { class: 'mono' }, ev.op)),
      el('td', {}, ev.actor),
      el('td', { class: 'tabular small' }, `${ev.from_revision ?? '—'} → ${ev.to_revision ?? '—'}`),
      el('td', { class: 'mono small muted' }, ev.request_id),
      el('td', { class: 'small muted' }, ev.summary ? JSON.stringify(ev.summary) : '—')
    ));

    auditHost.replaceChildren(
      el('div', { class: 'table-wrap' },
        el('table', {},
          el('thead', {}, el('tr', {},
            el('th', { scope: 'col' }, 'Time'),
            el('th', { scope: 'col' }, 'Operation'),
            el('th', { scope: 'col' }, 'Server actor'),
            el('th', { scope: 'col' }, 'Revision'),
            el('th', { scope: 'col' }, 'Request ID'),
            el('th', { scope: 'col' }, 'Summary')
          )),
          el('tbody', {}, ...rows)
        )
      ),
      auditCursor
        ? el('div', { class: 'actions' },
            el('button', {
              type: 'button',
              class: 'btn secondary',
              disabled: loadingAudit,
              onClick: () => loadAudit(activeAuditSiteId, true)
            }, loadingAudit ? 'Loading…' : 'Load older events')
          )
        : null
    );
  }

  const stoppedSection = el('section', { class: 'card stack-tight', 'aria-labelledby': 'stopped-heading' },
    el('h2', { id: 'stopped-heading' }, `Stopped sites (${stoppedSites.length})`),
    el('p', { class: 'muted small' },
      'Stopped sites are separated from active monitoring. Immutable UUIDs, check schedules, and audit records stay readable here; purge is not available in P1.'
    ),
    stoppedSites.length === 0
      ? el('p', { class: 'muted' }, 'No stopped sites.')
      : el('div', { class: 'table-wrap' },
          el('table', {},
            el('thead', {}, el('tr', {},
              el('th', { scope: 'col' }, 'Hostname & immutable UUID'),
              el('th', { scope: 'col' }, 'Stopped at'),
              el('th', { scope: 'col' }, 'Revision'),
              el('th', { scope: 'col' }, 'Actions')
            )),
            el('tbody', {}, ...stoppedSites.map(s => el('tr', {},
              el('td', {},
                el('a', { href: siteHref(s.site_id) }, s.hostname),
                el('div', { class: 'muted small mono' }, s.site_id)
              ),
              el('td', { class: 'tabular small' }, fmtTime(s.stopped_at)),
              el('td', { class: 'tabular' }, `rev ${s.revision}`),
              el('td', {}, el('div', { class: 'actions' },
                el('a', { class: 'btn primary', href: siteHref(s.site_id, 'restore') }, 'Restore'),
                el('button', {
                  type: 'button',
                  class: 'btn secondary',
                  onClick: () => { activeAuditSiteId = s.site_id; siteSelect.value = s.site_id; loadAudit(s.site_id, false); }
                }, 'Inspect audit')
              ))
            )))
          )
        )
  );

  const siteSelect = el('select', {
    id: 'audit-site-select',
    onChange: ev => {
      activeAuditSiteId = ev.target.value || null;
      loadAudit(activeAuditSiteId, false);
    }
  },
    ...allSites.map(s => el('option', {
      value: s.site_id,
      selected: s.site_id === activeAuditSiteId
    }, `${s.hostname} (${s.state}) · ${s.site_id.slice(0, 8)}`))
  );

  const auditSection = el('section', { class: 'card stack-tight', 'aria-labelledby': 'audit-heading' },
    el('div', { class: 'page-header' },
      el('div', {},
        el('h2', { id: 'audit-heading' }, 'Per-site audit log'),
        el('p', { class: 'muted small' }, 'Immutable mutation history bound by server actor and site UUID.')
      ),
      allSites.length
        ? el('div', { class: 'field' },
            el('label', { for: 'audit-site-select' }, 'Site'),
            siteSelect
          )
        : null
    ),
    auditHost
  );

  screen.replaceChildren(
    el('h1', { id: 'page-title' }, 'History & Stopped sites'),
    flash || '',
    stoppedSection,
    auditSection
  );

  if (activeAuditSiteId) {
    await loadAudit(activeAuditSiteId, false);
  } else {
    drawAudit();
  }
  announce(`History loaded: ${stoppedSites.length} stopped sites.`);
}

export async function renderAccessSettings({ screen, api, announce, signal }) {
  const res = await api.getAccessSettings(signal);
  if (res.kind !== 'ok') {
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Access settings'),
      banner({ tone: 'danger', title: 'Could not load access settings', body: res.message })
    );
    announce('Failed to load access settings.');
    return;
  }

  const data = res.data;
  const caps = data.capabilities || {};
  const capChip = (val, offText = 'false (not yet active)') => (
    val === true ? chip('true', 'info') : (val === false ? chip(offText, 'inactive') : chip('unknown', 'warn'))
  );
  const hostnameVal = typeof caps.hostname_activation === 'boolean' ? caps.hostname_activation : null;
  const tls = data.tls || {};
  const sans = Array.isArray(tls.subject_alt_names) && tls.subject_alt_names.length
    ? tls.subject_alt_names.join(', ')
    : 'None reported';
  const proxies = Array.isArray(data.trusted_proxies) && data.trusted_proxies.length
    ? data.trusted_proxies.join(', ')
    : 'None (direct HTTPS bootstrap)';

  screen.replaceChildren(
    el('div', { class: 'page-header' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Settings · Panel access'),
        el('p', { class: 'muted' }, 'Panel access origin and TLS configuration are strictly separate from monitored sites.')
      ),
      el('div', { class: 'chip-row' },
        hostnameVal === true
          ? chip('Hostname activation: active', 'info')
          : (hostnameVal === false ? chip('Hostname activation: not yet active', 'inactive') : chip('Hostname activation: unknown', 'warn'))
      )
    ),
    banner({
      tone: 'inactive',
      role: 'status',
      title: 'Bootstrap IP access mode (hostname activation not yet active in P1)',
      body: [
        'This Phase 1 server serves only its configured bootstrap HTTPS origin. Custom domain hostname preflight, Nginx/Apache reverse-proxy handoff, and activation are not implemented in P1 — no DNS records, proxy configs, or certificates are modified from this page.'
      ]
    }),
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'origin-heading' },
      el('h2', { id: 'origin-heading' }, 'Current bootstrap origin & TLS'),
      kvList([
        ['Configured canonical origin', el('code', { class: 'mono' }, data.origin)],
        ['Listen address', el('code', { class: 'mono' }, `${data.listen.address}:${data.listen.port}`)],
        ['TLS mode', tls.mode || '—'],
        ['TLS Subject Alternative Names', el('code', { class: 'mono' }, sans)],
        ['Certificate valid until', fmtTime(tls.not_after)],
        ['SHA-256 fingerprint', el('code', { class: 'mono small' }, tls.sha256_fingerprint || '—')],
        ['Trusted reverse proxies', proxies]
      ])
    ),
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'hostname-heading' },
      el('h2', { id: 'hostname-heading' }, 'Optional panel hostname (Nginx or Apache)'),
      kvList([
        ['Panel hostname status', chip((data.hostname && data.hostname.status) || 'not_configured', 'inactive')],
        ['Activation capability', hostnameVal === true ? chip('Enabled', 'info') : (hostnameVal === false ? chip('Not yet active', 'inactive') : chip('Unknown', 'warn'))]
      ]),
      el('p', { class: 'muted small' },
        'Configuring a panel hostname in a future phase will stay strictly separate from your monitored sites inventory: it will never add the panel hostname as a monitored site, and stopping a monitored site will never alter panel access.'
      )
    ),
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'caps-heading' },
      el('h2', { id: 'caps-heading' }, 'Backend capability flags (P1)'),
      kvList([
        ['monitoring_active', capChip(caps.monitoring_active)],
        ['delivery', capChip(caps.delivery)],
        ['hostname_activation', capChip(caps.hostname_activation)],
        ['purge', capChip(caps.purge, 'false (not in P1)')]
      ])
    )
  );
  announce('Loaded panel access settings.');
}
