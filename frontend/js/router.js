// Hash router for standalone Domain Manager (P1 + P2a).
// Site, channel, and notification routes are keyed strictly by immutable UUIDs
// so stopping or re-adding a hostname can never retarget an existing record.

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function decodeSegment(seg) {
  try {
    return { ok: true, value: decodeURIComponent(seg) };
  } catch {
    return { ok: false, value: '' };
  }
}

export function isSiteId(value) {
  return typeof value === 'string' && UUID_RE.test(value);
}

export function siteHref(siteId, subroute = '') {
  const id = encodeURIComponent(String(siteId).toLowerCase());
  return subroute ? `#/sites/${id}/${subroute}` : `#/sites/${id}`;
}

export function notificationHref(notificationId) {
  return `#/notifications/${encodeURIComponent(String(notificationId).toLowerCase())}`;
}

export function parseHash(rawHash = window.location.hash) {
  const cleaned = (rawHash || '#/dashboard').replace(/^#/, '');
  const qIdx = cleaned.indexOf('?');
  const pathPart = qIdx === -1 ? cleaned : cleaned.slice(0, qIdx);
  const queryPart = qIdx === -1 ? '' : cleaned.slice(qIdx + 1);
  const rawSegments = pathPart.split('/').filter(Boolean);

  const segments = [];
  for (const seg of rawSegments) {
    const dec = decodeSegment(seg);
    if (!dec.ok) {
      return { view: 'invalid', nav: 'dashboard', message: 'The URL contains malformed encoding.' };
    }
    segments.push(dec.value);
  }

  const params = new URLSearchParams(queryPart);
  const root = segments[0] || 'dashboard';

  if (root === 'dashboard' && segments.length <= 1) {
    return { view: 'dashboard', nav: 'dashboard', params };
  }
  if (root === 'sites' && segments.length === 1) {
    const rawState = params.get('state') || 'all';
    const state = ['active', 'stopped', 'all'].includes(rawState) ? rawState : 'all';
    return { view: 'sites_list', nav: 'sites', state, params };
  }
  if (root === 'sites' && segments.length === 2 && segments[1] === 'add') {
    return { view: 'site_add', nav: 'sites' };
  }
  if (root === 'sites' && segments.length >= 2) {
    const candidateId = segments[1];
    if (!isSiteId(candidateId)) {
      return { view: 'invalid', nav: 'sites', message: 'Site routes require an immutable site UUID.' };
    }
    const siteId = candidateId.toLowerCase();
    if (segments.length === 2) return { view: 'site_detail', nav: 'sites', siteId };
    if (segments.length === 3 && segments[2] === 'edit') return { view: 'site_edit', nav: 'sites', siteId };
    if (segments.length === 3 && segments[2] === 'stop') return { view: 'site_stop', nav: 'sites', siteId };
    if (segments.length === 3 && segments[2] === 'restore') return { view: 'site_restore', nav: 'sites', siteId };
    if (segments.length === 3 && segments[2] === 'checks') {
      const check = params.get('check') || '';
      return { view: 'site_checks', nav: 'sites', siteId, check, params };
    }
    return { view: 'invalid', nav: 'sites', message: 'Unknown site route.' };
  }
  if (root === 'incidents' && segments.length === 1) {
    const rawState = params.get('state') || 'open';
    const state = ['open', 'resolved', 'all'].includes(rawState) ? rawState : 'open';
    const rawSite = params.get('site') || '';
    const siteId = isSiteId(rawSite) ? rawSite.toLowerCase() : null;
    return { view: 'incidents', nav: 'incidents', state, siteId, params };
  }
  if (root === 'notifications' && segments.length === 1) {
    return {
      view: 'notifications',
      nav: 'notifications',
      state: params.get('state') || '',
      kind: params.get('kind') || '',
      channelId: isSiteId(params.get('channel') || '') ? params.get('channel').toLowerCase() : '',
      params
    };
  }
  if (root === 'notifications' && segments.length === 2) {
    const candidateId = segments[1];
    if (!isSiteId(candidateId)) {
      return { view: 'invalid', nav: 'notifications', message: 'Notification routes require an immutable notification UUID.' };
    }
    return { view: 'notification_detail', nav: 'notifications', notificationId: candidateId.toLowerCase() };
  }
  if (root === 'history' && segments.length === 1) {
    const rawSite = params.get('site') || '';
    const siteId = isSiteId(rawSite) ? rawSite.toLowerCase() : null;
    return { view: 'history', nav: 'history', siteId, params };
  }
  if (root === 'settings' && (segments.length === 1 || (segments.length === 2 && segments[1] === 'access'))) {
    return { view: 'settings_access', nav: 'settings' };
  }
  return { view: 'invalid', nav: 'dashboard', message: 'Page not found.' };
}
