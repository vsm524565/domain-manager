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
  const hostObj = data.hostname || {};
  const hostStatus = hostObj.status || 'not_configured';
  const hostMode = hostObj.mode || null;
  const tls = data.tls || {};
  const isProxyManaged = tls.mode === 'proxy_managed' || hostMode === 'manual_reverse_proxy';
  const listen = data.listen || {};
  const listenScheme = listen.scheme || (isProxyManaged ? 'http' : 'https');
  const listenAddr = `${listenScheme}://${listen.address}:${listen.port}`;
  const sans = Array.isArray(tls.subject_alt_names) && tls.subject_alt_names.length
    ? tls.subject_alt_names.join(', ')
    : (isProxyManaged ? 'Unknown (proxy-managed; not inspected by Domain Manager)' : 'None reported');
  const certValidText = tls.not_after
    ? fmtTime(tls.not_after)
    : (isProxyManaged ? 'Unknown (proxy-managed; not validated by Domain Manager)' : '—');
  const fingerprintText = tls.sha256_fingerprint
    ? tls.sha256_fingerprint
    : (isProxyManaged ? 'Unknown (proxy-managed; not inspected by Domain Manager)' : '—');
  const proxies = Array.isArray(data.trusted_proxies) && data.trusted_proxies.length
    ? data.trusted_proxies.join(', ')
    : (isProxyManaged ? 'None (forwarded headers not trusted; strict Host/Origin enforced)' : 'None (direct HTTPS bootstrap)');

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
    isProxyManaged
      ? banner({
          tone: 'info',
          role: 'status',
          title: 'Manual reverse-proxy access mode (proxy-managed TLS)',
          body: [
            'Domain Manager listens on local loopback HTTP behind an external front TLS reverse proxy for the configured public HTTPS origin. No DNS records, reverse-proxy configs, or certificates are modified from this page.',
            'Front TLS certificate validity, SANs, and fingerprint are managed externally by the proxy and are not inspected or validated by Domain Manager. UI-driven hostname setup remains planned.'
          ]
        })
      : banner({
          tone: 'inactive',
          role: 'status',
          title: 'Bootstrap IP access mode (hostname activation not yet active in P1)',
          body: [
            'This server serves only its configured bootstrap HTTPS origin. Custom domain hostname preflight, Nginx/Apache reverse-proxy handoff, and UI activation wizard are not implemented from this page — no DNS records, proxy configs, or certificates are modified here.'
          ]
        }),
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'origin-heading' },
      el('h2', { id: 'origin-heading' }, isProxyManaged ? 'Configured public origin & loopback listener' : 'Current bootstrap origin & TLS'),
      kvList([
        ['Configured canonical origin', el('code', { class: 'mono' }, data.origin)],
        ['Listen address', el('code', { class: 'mono' }, listenAddr)],
        ['TLS mode', tls.mode || '—'],
        ['TLS Subject Alternative Names', el('code', { class: 'mono' }, sans)],
        ['Certificate valid until', certValidText],
        ['SHA-256 fingerprint', el('code', { class: 'mono small' }, fingerprintText)],
        ['Trusted reverse proxies', proxies]
      ])
    ),
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'hostname-heading' },
      el('h2', { id: 'hostname-heading' }, 'Optional panel hostname (Nginx or Apache)'),
      kvList([
        ['Panel hostname status', chip(hostStatus, hostStatus === 'configured' ? 'info' : 'inactive')],
        ...(hostMode ? [['Access mode', el('code', { class: 'mono' }, hostMode)]] : []),
        ['Activation capability', hostnameVal === true
          ? chip(isProxyManaged ? 'Configured (manual reverse proxy; UI wizard planned)' : 'Enabled', 'info')
          : (hostnameVal === false ? chip('Not yet active', 'inactive') : chip('Unknown', 'warn'))]
      ]),
      el('p', { class: 'muted small' },
        'Panel hostname access stays strictly separate from your monitored sites inventory: it never adds the panel hostname as a monitored site, and stopping a monitored site never alters panel access. Automated UI hostname setup remains planned.'
      )
    ),
    el('section', { class: 'card stack-tight', 'aria-labelledby': 'caps-heading' },
      el('h2', { id: 'caps-heading' }, 'Backend capability flags'),
      kvList([
        ['monitoring_active', capChip(caps.monitoring_active)],
        ['delivery', capChip(caps.delivery)],
        ['hostname_activation', capChip(caps.hostname_activation)],
        ['purge', capChip(caps.purge, 'false (not yet active)')]
      ])
    )
  );
  announce('Loaded panel access settings.');
}
