// Strict schema & freshness validators for Domain Manager API v1 (P1 + P2a).
// Malformed or mismatched 2xx payloads are rejected so the UI never synthesizes
// healthy state, confirmed delivery, or saved mutations from corrupt responses.

import { isSiteId } from './router.js';

export const CHECK_ORDER = ['dns', 'https', 'tls', 'http', 'mail_dns', 'registration'];

export const CHECK_META = {
  dns: { label: 'DNS', defaultSchedule: '* * * * *', requiredEnabled: false },
  https: { label: 'HTTPS', defaultSchedule: '* * * * *', requiredEnabled: true },
  tls: { label: 'TLS certificate', defaultSchedule: '0 * * * *', requiredEnabled: false },
  http: { label: 'HTTP', defaultSchedule: '15 * * * *', requiredEnabled: false },
  mail_dns: { label: 'Mail DNS', defaultSchedule: '30 * * * *', requiredEnabled: false },
  registration: { label: 'Domain registration', defaultSchedule: '0 9 * * *', requiredEnabled: false }
};

export const CAPABILITY_KEYS = ['monitoring_active', 'delivery', 'hostname_activation', 'purge'];
export const COMPONENT_NAMES = ['scheduler', 'checker', 'delivery'];
export const COMPONENT_STATES = new Set(['alive', 'stale', 'unavailable', 'clock_skew']);
export const CHECK_SUPPORTS = new Set(['implemented', 'unsupported']);
export const CHECK_FRESHNESS = new Set([
  'fresh', 'pending', 'stale', 'future', 'unavailable', 'disabled', 'stopped', 'unsupported'
]);
export const RESULT_OUTCOMES = new Set(['ok', 'fail', 'error', 'unsupported']);
export const INCIDENT_STATES = new Set(['open', 'resolved']);
export const INCIDENT_RESOLUTIONS = new Set(['recovered', 'site_stopped', 'check_disabled']);
export const NOTIFICATION_KINDS = new Set(['incident', 'test']);
export const NOTIFICATION_EVENTS = new Set(['opened', 'recovered', 'test']);
export const NOTIFICATION_STATES = new Set([
  'pending', 'sending', 'sent', 'retrying', 'unknown', 'dead', 'suppressed'
]);

const ASCII_HOST_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;

function isObj(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

function isNonEmptyStr(v) {
  return typeof v === 'string' && v.length > 0;
}

function isOptStr(v) {
  return v === null || isNonEmptyStr(v);
}

export function sanitizeCapabilities(raw) {
  const out = {};
  for (const key of CAPABILITY_KEYS) {
    out[key] = isObj(raw) && typeof raw[key] === 'boolean' ? raw[key] : null;
  }
  return out;
}

export function validateSiteObject(site, expect = {}) {
  if (!isObj(site)) return false;
  if (!isSiteId(site.site_id)) return false;
  if (typeof site.hostname !== 'string' || site.hostname.length < 3 || site.hostname.length > 253 || !ASCII_HOST_RE.test(site.hostname)) {
    return false;
  }
  if (site.state !== 'active' && site.state !== 'stopped') return false;
  if (!Number.isInteger(site.revision) || site.revision < 1) return false;
  if (!isNonEmptyStr(site.timezone)) return false;
  if (!isNonEmptyStr(site.created_at) || !isNonEmptyStr(site.updated_at)) return false;
  if (site.state === 'active' && site.stopped_at !== null) return false;
  if (site.state === 'stopped' && !isNonEmptyStr(site.stopped_at)) return false;

  if (!isObj(site.checks)) return false;
  for (const name of CHECK_ORDER) {
    const chk = site.checks[name];
    if (!isObj(chk) || typeof chk.enabled !== 'boolean' || !isNonEmptyStr(chk.schedule)) {
      return false;
    }
  }
  if (site.checks.https.enabled !== true) return false;

  if (expect.siteId && site.site_id.toLowerCase() !== String(expect.siteId).toLowerCase()) return false;
  if (expect.hostname && site.hostname !== String(expect.hostname)) return false;
  if (expect.state && site.state !== expect.state) return false;
  return true;
}

// Contract §6.4: component is alive ONLY when heartbeat age is -5..60s inclusive
// and last_beat is present; out-of-range ages downgrade state honestly.
export function evaluateComponentHealth(comp) {
  if (!isObj(comp) || !COMPONENT_STATES.has(comp.state)) {
    return { valid: false, effectiveState: 'unknown', rawState: null, ageSeconds: null, lastBeat: null };
  }
  const hasAge = Number.isInteger(comp.age_seconds);
  const hasBeat = isNonEmptyStr(comp.last_beat);
  if (comp.age_seconds !== null && !hasAge) {
    return { valid: false, effectiveState: 'unknown', rawState: comp.state, ageSeconds: null, lastBeat: null };
  }
  if (!isOptStr(comp.last_beat)) {
    return { valid: false, effectiveState: 'unknown', rawState: comp.state, ageSeconds: null, lastBeat: null };
  }
  let effective = comp.state;
  if (comp.state === 'alive') {
    if (!hasAge || !hasBeat) effective = 'unknown';
    else if (comp.age_seconds < -5) effective = 'clock_skew';
    else if (comp.age_seconds > 60) effective = 'stale';
  }
  return {
    valid: true,
    effectiveState: effective,
    rawState: comp.state,
    ageSeconds: hasAge ? comp.age_seconds : null,
    lastBeat: hasBeat ? comp.last_beat : null
  };
}

export function validateRuntimePayload(data) {
  if (!isObj(data) || typeof data.monitoring_enabled !== 'boolean') return null;
  if (!isObj(data.components) || !isObj(data.checks) || !isObj(data.channels)) return null;

  const components = {};
  for (const name of COMPONENT_NAMES) {
    const info = evaluateComponentHealth(data.components[name]);
    if (!info.valid) return null;
    components[name] = info;
  }

  const checks = {};
  for (const name of CHECK_ORDER) {
    if (!CHECK_SUPPORTS.has(data.checks[name])) return null;
    checks[name] = data.checks[name];
  }

  const ch = data.channels;
  if (
    !Number.isInteger(ch.configured) || ch.configured < 0 ||
    !Number.isInteger(ch.enabled) || ch.enabled < 0 ||
    !Number.isInteger(ch.needs_attention) || ch.needs_attention < 0
  ) {
    return null;
  }

  const capabilities = sanitizeCapabilities(data.capabilities);
  const hasImplemented = CHECK_ORDER.some(name => checks[name] === 'implemented');
  const engineFresh = (
    data.monitoring_enabled === true &&
    components.scheduler.effectiveState === 'alive' &&
    components.checker.effectiveState === 'alive' &&
    hasImplemented
  );
  const deliveryFresh = components.delivery.effectiveState === 'alive';

  return {
    monitoring_enabled: data.monitoring_enabled,
    components,
    checks,
    channels: {
      configured: ch.configured,
      enabled: ch.enabled,
      needs_attention: ch.needs_attention
    },
    capabilities,
    engineFresh,
    deliveryFresh
  };
}

export function validateResultObject(item, expectSiteId = null) {
  if (!isObj(item)) return false;
  if (!Number.isInteger(item.result_id) || item.result_id < 1) return false;
  if (!isSiteId(item.site_id)) return false;
  if (expectSiteId && item.site_id.toLowerCase() !== String(expectSiteId).toLowerCase()) return false;
  if (!CHECK_ORDER.includes(item.check)) return false;
  if (!isNonEmptyStr(item.scheduled_at) || !isNonEmptyStr(item.started_at) || !isNonEmptyStr(item.finished_at)) return false;
  if (!Number.isInteger(item.latency_ms) || item.latency_ms < 0) return false;
  if (!RESULT_OUTCOMES.has(item.outcome)) return false;
  if (!isNonEmptyStr(item.code)) return false;
  if (item.detail !== null && item.detail !== undefined && !isObj(item.detail)) return false;
  return true;
}

export function validateIncidentObject(item, expectSiteId = null) {
  if (!isObj(item)) return false;
  if (!isSiteId(item.incident_id) || !isSiteId(item.site_id)) return false;
  if (expectSiteId && item.site_id.toLowerCase() !== String(expectSiteId).toLowerCase()) return false;
  if (!isNonEmptyStr(item.hostname)) return false;
  if (!CHECK_ORDER.includes(item.check)) return false;
  if (!INCIDENT_STATES.has(item.state)) return false;
  if (!isNonEmptyStr(item.opened_at)) return false;
  if (item.state === 'open' && (item.resolved_at !== null || item.resolution !== null)) return false;
  if (item.state === 'resolved' && (!isNonEmptyStr(item.resolved_at) || !INCIDENT_RESOLUTIONS.has(item.resolution))) {
    return false;
  }
  if (!isNonEmptyStr(item.last_code)) return false;
  return true;
}

export function validateSiteStatusPayload(data, expectSiteId = null) {
  if (!isObj(data) || !isSiteId(data.site_id)) return false;
  if (expectSiteId && data.site_id.toLowerCase() !== String(expectSiteId).toLowerCase()) return false;
  if (data.state !== 'active' && data.state !== 'stopped') return false;
  if (!Number.isInteger(data.generation) || data.generation < 1) return false;
  if (!isObj(data.checks)) return false;
  for (const name of CHECK_ORDER) {
    const chk = data.checks[name];
    if (!isObj(chk) || !CHECK_SUPPORTS.has(chk.support) || typeof chk.enabled !== 'boolean') return false;
    if (!CHECK_FRESHNESS.has(chk.freshness)) return false;
    if (chk.last_result !== null && !validateResultObject(chk.last_result, data.site_id)) return false;
    if (chk.open_incident !== null && !validateIncidentObject(chk.open_incident, data.site_id)) return false;
    if (!isOptStr(chk.next_run)) return false;
    // Contract §6.4: 'fresh' requires an active, enabled, implemented check with a real observation.
    if (chk.freshness === 'fresh' && (data.state !== 'active' || !chk.enabled || chk.support !== 'implemented' || chk.last_result === null)) {
      return false;
    }
  }
  return true;
}

export function validateChannelObject(ch, expect = {}) {
  if (!isObj(ch) || !isSiteId(ch.channel_id)) return false;
  if (!isNonEmptyStr(ch.kind) || !isNonEmptyStr(ch.label)) return false;
  if (!isNonEmptyStr(ch.destination_masked)) return false;
  if (typeof ch.enabled !== 'boolean') return false;
  if (!Number.isInteger(ch.revision) || ch.revision < 1) return false;
  if (typeof ch.needs_attention !== 'boolean') return false;
  if (!isOptStr(ch.backoff_until)) return false;
  if (!isNonEmptyStr(ch.created_at) || !isNonEmptyStr(ch.updated_at)) return false;
  if (expect.channelId && ch.channel_id.toLowerCase() !== String(expect.channelId).toLowerCase()) return false;
  if (typeof expect.enabled === 'boolean' && ch.enabled !== expect.enabled) return false;
  return true;
}

export function validateNotificationObject(n, expect = {}) {
  if (!isObj(n) || !isSiteId(n.notification_id) || !isSiteId(n.channel_id)) return false;
  if (!NOTIFICATION_KINDS.has(n.kind) || !NOTIFICATION_EVENTS.has(n.event)) return false;
  if (n.kind === 'test') {
    if (n.event !== 'test' || n.incident_id !== null || n.site_id !== null) return false;
  } else {
    if (n.event === 'test' || !isSiteId(n.incident_id) || !isSiteId(n.site_id)) return false;
  }
  if (!isNonEmptyStr(n.destination_masked)) return false;
  if (!NOTIFICATION_STATES.has(n.state)) return false;
  if (!Number.isInteger(n.attempts) || n.attempts < 0) return false;
  if (typeof n.possible_duplicate !== 'boolean' || typeof n.retry_cancelled !== 'boolean') return false;
  if (!isNonEmptyStr(n.created_at) || !isOptStr(n.handed_off_at) || !isOptStr(n.finished_at)) return false;
  if (!isOptStr(n.last_code)) return false;
  if (expect.channelId && n.channel_id.toLowerCase() !== String(expect.channelId).toLowerCase()) return false;
  if (expect.kind && n.kind !== expect.kind) return false;
  return true;
}
