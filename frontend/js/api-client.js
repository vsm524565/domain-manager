// Exact docs/api-contract.md v1 (P1 + P2a) JSON client for standalone Domain Manager.
// Holds csrfToken strictly in module-private memory (never browser storage or DOM).
// Validates canonical schemas on 2xx answers; malformed/mismatched 2xx stays
// uncertain and is never claimed saved, healthy, or confirmed sent.

import { safeText } from './dom.js';
import { attachReceiptTimestamp } from './freshness-clock.js';
import {
  CAPABILITY_KEYS,
  CHECK_META,
  CHECK_ORDER,
  sanitizeCapabilities,
  validateChannelObject,
  validateIncidentObject,
  validateNotificationObject,
  validateResultObject,
  validateRuntimePayload,
  validateSiteObject,
  validateSiteStatusPayload
} from './validators.js';

export { CAPABILITY_KEYS, CHECK_META, CHECK_ORDER, sanitizeCapabilities, validateSiteObject };

export const API_BASE = '/api/v1';

export function defaultChecks() {
  const out = {};
  for (const name of CHECK_ORDER) {
    out[name] = { enabled: true, schedule: CHECK_META[name].defaultSchedule };
  }
  return out;
}

export function cloneChecks(checks) {
  const out = {};
  for (const name of CHECK_ORDER) {
    const src = checks && checks[name] ? checks[name] : null;
    out[name] = {
      enabled: name === 'https' ? true : Boolean(src ? src.enabled : true),
      schedule: String(src ? src.schedule : CHECK_META[name].defaultSchedule)
    };
  }
  return out;
}

function parseErrorBody(status, body, retryAfterHeader) {
  const err = body && typeof body === 'object' && body.error && typeof body.error === 'object'
    ? body.error
    : null;
  const fields = {};
  if (err && err.fields && typeof err.fields === 'object') {
    for (const [k, v] of Object.entries(err.fields)) {
      if (Array.isArray(v)) fields[safeText(k, 80)] = v.slice(0, 10).map(item => safeText(item, 240));
    }
  }
  const retryAfter = retryAfterHeader ? Number.parseInt(retryAfterHeader, 10) : null;
  return {
    kind: 'refused',
    status,
    code: err && typeof err.code === 'string' ? safeText(err.code, 64) : `http_${status}`,
    message: err && typeof err.message === 'string' ? safeText(err.message, 320) : `Request failed (HTTP ${status}).`,
    fields,
    currentRevision: err && Number.isInteger(err.current_revision) ? err.current_revision : null,
    retryAfter: Number.isInteger(retryAfter) && retryAfter > 0 ? retryAfter : null
  };
}

function invalidPayload(status, code, message) {
  return { kind: 'uncertain', status, code, message };
}

export function createApiClient({ baseUrl = '' } = {}) {
  let csrfToken = null;

  function setCsrf(token) {
    csrfToken = typeof token === 'string' && token.length > 0 ? token : null;
  }

  function clearCsrf() {
    csrfToken = null;
  }

  async function requestJson(path, { method = 'GET', rawBody = null, needsCsrf = false, signal = undefined } = {}) {
    const headers = { Accept: 'application/json' };
    if (rawBody !== null) headers['Content-Type'] = 'application/json';
    if (needsCsrf && csrfToken) headers['X-CSRF-Token'] = csrfToken;

    let response;
    try {
      response = await fetch(`${baseUrl}${API_BASE}${path}`, {
        method,
        mode: 'same-origin',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers,
        body: rawBody,
        signal
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      return { kind: 'uncertain', status: 0, code: 'network_error', message: 'Network error communicating with Domain Manager.' };
    }

    const replay = (response.headers.get('Idempotent-Replay') || '').toLowerCase() === 'true';
    const retryAfter = response.headers.get('Retry-After');

    if (response.status === 204) {
      return { kind: 'ok', status: 204, data: null, replay };
    }

    let body = null;
    try {
      body = await response.json();
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      return invalidPayload(
        response.status,
        'invalid_response',
        `The server returned an unreadable response (HTTP ${response.status}).`
      );
    }

    if (response.status >= 200 && response.status < 300) {
      return { kind: 'ok', status: response.status, data: body, replay };
    }
    if (response.status >= 500) {
      return {
        kind: 'uncertain',
        status: response.status,
        code: (body && body.error && body.error.code) || 'server_error',
        message: (body && body.error && body.error.message) || `Server error (HTTP ${response.status}).`
      };
    }
    return parseErrorBody(response.status, body, retryAfter);
  }

  function toMutationResult(res, expectedStatusList, expect = {}) {
    if (res.kind !== 'ok') return res;
    if (!expectedStatusList.includes(res.status) || !res.data || !validateSiteObject(res.data.site, expect)) {
      return invalidPayload(
        res.status,
        'invalid_site_response',
        `The server returned a malformed or mismatched site payload (HTTP ${res.status}); the change could not be confirmed.`
      );
    }
    return {
      kind: res.replay ? 'duplicate' : 'saved',
      status: res.status,
      site: res.data.site,
      replay: res.replay
    };
  }

  return {
    clearCsrf,

    async authMe(signal) {
      const res = await requestJson('/auth/me', { method: 'GET', signal });
      if (res.kind === 'ok') {
        const user = res.data && res.data.user;
        const username = user && typeof user.username === 'string' ? user.username.trim() : '';
        const token = res.data && typeof res.data.csrf_token === 'string' ? res.data.csrf_token.trim() : '';
        if (!username || !token) {
          clearCsrf();
          return invalidPayload(res.status, 'invalid_auth_response', 'The server returned a malformed session response.');
        }
        setCsrf(token);
        return { kind: 'ok', user: { username }, capabilities: sanitizeCapabilities(res.data.capabilities) };
      }
      if (res.kind === 'refused' && res.status === 401) clearCsrf();
      return res;
    },

    async login(username, password) {
      const rawBody = JSON.stringify({ username, password });
      const res = await requestJson('/auth/login', { method: 'POST', rawBody, needsCsrf: false });
      if (res.kind === 'ok') {
        const user = res.data && res.data.user;
        const gotUser = user && typeof user.username === 'string' ? user.username.trim() : '';
        const token = res.data && typeof res.data.csrf_token === 'string' ? res.data.csrf_token.trim() : '';
        if (!gotUser || !token) {
          clearCsrf();
          return invalidPayload(res.status, 'invalid_auth_response', 'The server returned a malformed sign-in response.');
        }
        setCsrf(token);
        return { kind: 'ok', user: { username: gotUser } };
      }
      return res;
    },

    async logout() {
      const res = await requestJson('/auth/logout', { method: 'POST', rawBody: '{}', needsCsrf: true });
      if (res.kind === 'ok' && res.status === 204) {
        clearCsrf();
        return { kind: 'ok', status: 204, confirmed: true };
      }
      if (res.kind === 'refused' && res.status === 401) {
        clearCsrf();
        return { kind: 'ok', status: 401, confirmed: true };
      }
      return {
        kind: 'uncertain',
        status: res.status || 0,
        code: res.code || 'logout_unconfirmed',
        message: res.message || 'Sign-out could not be confirmed; your server session may still be active.'
      };
    },

    listSites({ state = 'all', limit = 50, cursor = null } = {}, signal) {
      const q = new URLSearchParams({ state, limit: String(limit) });
      if (cursor) q.set('cursor', cursor);
      return requestJson(`/sites?${q.toString()}`, { method: 'GET', signal });
    },

    getSite(siteId, signal) {
      return requestJson(`/sites/${encodeURIComponent(siteId)}`, { method: 'GET', signal });
    },

    getSiteSchedules(siteId, count = 3, signal) {
      const q = new URLSearchParams({ count: String(count) });
      return requestJson(`/sites/${encodeURIComponent(siteId)}/schedules?${q.toString()}`, { method: 'GET', signal });
    },

    previewSchedule(timezone, schedule, count = 3, signal) {
      const rawBody = JSON.stringify({ timezone, schedule, count });
      return requestJson('/schedules/preview', { method: 'POST', rawBody, needsCsrf: true, signal });
    },

    getSiteAudit(siteId, { limit = 50, cursor = null } = {}, signal) {
      const q = new URLSearchParams({ limit: String(limit) });
      if (cursor) q.set('cursor', cursor);
      return requestJson(`/sites/${encodeURIComponent(siteId)}/audit?${q.toString()}`, { method: 'GET', signal });
    },

    async getAccessSettings(signal) {
      const res = await requestJson('/settings/access', { method: 'GET', signal });
      if (res.kind === 'ok' && res.data && typeof res.data === 'object') {
        return { ...res, data: { ...res.data, capabilities: sanitizeCapabilities(res.data.capabilities) } };
      }
      return res;
    },

    async createSite(rawBody) {
      const res = await requestJson('/sites', { method: 'POST', rawBody, needsCsrf: true });
      return toMutationResult(res, [201], { state: 'active' });
    },

    async updateSchedules(siteId, rawBody, expectHostname = null) {
      const res = await requestJson(`/sites/${encodeURIComponent(siteId)}/schedules`, {
        method: 'PUT', rawBody, needsCsrf: true
      });
      return toMutationResult(res, [200], { siteId, hostname: expectHostname });
    },

    async stopSite(siteId, rawBody, expectHostname = null) {
      const res = await requestJson(`/sites/${encodeURIComponent(siteId)}/stop`, {
        method: 'POST', rawBody, needsCsrf: true
      });
      return toMutationResult(res, [200], { siteId, hostname: expectHostname, state: 'stopped' });
    },

    async restoreSite(siteId, rawBody, expectHostname = null) {
      const res = await requestJson(`/sites/${encodeURIComponent(siteId)}/restore`, {
        method: 'POST', rawBody, needsCsrf: true
      });
      return toMutationResult(res, [200], { siteId, hostname: expectHostname, state: 'active' });
    },

    // --- P2a Monitoring, Incidents, Channels & Notifications ---

    async getRuntime(signal) {
      const res = await requestJson('/runtime', { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      const receivedAtMs = typeof performance !== 'undefined' && typeof performance.now === 'function'
        ? performance.now()
        : Date.now();
      const parsed = validateRuntimePayload(res.data);
      if (!parsed) {
        return invalidPayload(res.status, 'invalid_runtime_response', 'The server returned a malformed runtime status payload.');
      }
      return { kind: 'ok', status: res.status, data: attachReceiptTimestamp(parsed, receivedAtMs) };
    },

    async getSiteStatus(siteId, signal) {
      const res = await requestJson(`/sites/${encodeURIComponent(siteId)}/status`, { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      if (!validateSiteStatusPayload(res.data, siteId)) {
        return invalidPayload(res.status, 'invalid_status_response', 'The server returned a malformed site status payload.');
      }
      return res;
    },

    async getSiteResults(siteId, { check = '', limit = 50, cursor = null } = {}, signal) {
      const q = new URLSearchParams({ limit: String(limit) });
      if (check) q.set('check', check);
      if (cursor) q.set('cursor', cursor);
      const res = await requestJson(`/sites/${encodeURIComponent(siteId)}/results?${q.toString()}`, { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      if (!res.data || !Array.isArray(res.data.results) || !res.data.results.every(r => validateResultObject(r, siteId))) {
        return invalidPayload(res.status, 'invalid_results_response', 'The server returned malformed check result records.');
      }
      return res;
    },

    async listIncidents({ state = 'all', siteId = '', limit = 50, cursor = null } = {}, signal) {
      const q = new URLSearchParams({ state, limit: String(limit) });
      if (siteId) q.set('site_id', siteId);
      if (cursor) q.set('cursor', cursor);
      const res = await requestJson(`/incidents?${q.toString()}`, { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      if (!res.data || !Array.isArray(res.data.incidents) || !res.data.incidents.every(i => validateIncidentObject(i, siteId || null))) {
        return invalidPayload(res.status, 'invalid_incidents_response', 'The server returned malformed incident records.');
      }
      return res;
    },

    async listChannels(signal) {
      const res = await requestJson('/channels', { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      if (!res.data || !Array.isArray(res.data.channels) || !res.data.channels.every(c => validateChannelObject(c))) {
        return invalidPayload(res.status, 'invalid_channels_response', 'The server returned malformed channel records.');
      }
      return res;
    },

    async createChannel(rawBody) {
      const res = await requestJson('/channels', { method: 'POST', rawBody, needsCsrf: true });
      if (res.kind !== 'ok') return res;
      if (res.status !== 201 || !res.data || !validateChannelObject(res.data.channel, { enabled: false })) {
        return invalidPayload(
          res.status,
          'invalid_channel_response',
          `The server returned a malformed or mismatched channel payload (HTTP ${res.status}); channel creation could not be confirmed.`
        );
      }
      return { kind: res.replay ? 'duplicate' : 'saved', status: res.status, channel: res.data.channel, replay: res.replay };
    },

    async rotateChannelCredentials(channelId, rawBody) {
      const res = await requestJson(`/channels/${encodeURIComponent(channelId)}/credentials`, {
        method: 'POST', rawBody, needsCsrf: true
      });
      if (res.kind !== 'ok') return res;
      if (res.status !== 200 || !res.data || !validateChannelObject(res.data.channel, { channelId })) {
        return invalidPayload(
          res.status,
          'invalid_channel_response',
          `The server returned a malformed or mismatched channel payload (HTTP ${res.status}); credential rotation could not be confirmed.`
        );
      }
      return { kind: res.replay ? 'duplicate' : 'saved', status: res.status, channel: res.data.channel, replay: res.replay };
    },

    async updateChannel(channelId, rawBody, expectEnabled = undefined) {
      const res = await requestJson(`/channels/${encodeURIComponent(channelId)}`, {
        method: 'PUT', rawBody, needsCsrf: true
      });
      if (res.kind !== 'ok') return res;
      const expect = { channelId };
      if (typeof expectEnabled === 'boolean') expect.enabled = expectEnabled;
      if (res.status !== 200 || !res.data || !validateChannelObject(res.data.channel, expect)) {
        return invalidPayload(
          res.status,
          'invalid_channel_response',
          `The server returned a malformed or mismatched channel payload (HTTP ${res.status}); the change could not be confirmed.`
        );
      }
      return { kind: res.replay ? 'duplicate' : 'saved', status: res.status, channel: res.data.channel, replay: res.replay };
    },

    async testChannel(channelId, rawBody) {
      const res = await requestJson(`/channels/${encodeURIComponent(channelId)}/test`, {
        method: 'POST', rawBody, needsCsrf: true
      });
      if (res.kind !== 'ok') return res;
      if (res.status !== 202 || !res.data || !validateNotificationObject(res.data.notification, { channelId, kind: 'test' })) {
        return invalidPayload(
          res.status,
          'invalid_notification_response',
          `The server returned an unexpected test-notification payload (HTTP ${res.status}); queueing could not be confirmed.`
        );
      }
      return { kind: res.replay ? 'duplicate' : 'saved', status: res.status, notification: res.data.notification, replay: res.replay };
    },

    async listNotifications({ state = '', channelId = '', kind = '', limit = 50, cursor = null } = {}, signal) {
      const q = new URLSearchParams({ limit: String(limit) });
      if (state) q.set('state', state);
      if (channelId) q.set('channel_id', channelId);
      if (kind) q.set('kind', kind);
      if (cursor) q.set('cursor', cursor);
      const res = await requestJson(`/notifications?${q.toString()}`, { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      if (!res.data || !Array.isArray(res.data.notifications) || !res.data.notifications.every(n => validateNotificationObject(n))) {
        return invalidPayload(res.status, 'invalid_notifications_response', 'The server returned malformed notification records.');
      }
      return res;
    },

    async getNotification(notificationId, signal) {
      const res = await requestJson(`/notifications/${encodeURIComponent(notificationId)}`, { method: 'GET', signal });
      if (res.kind !== 'ok') return res;
      if (!res.data || !validateNotificationObject(res.data.notification) || res.data.notification.notification_id.toLowerCase() !== String(notificationId).toLowerCase()) {
        return invalidPayload(res.status, 'invalid_notification_response', 'The server returned a malformed notification detail payload.');
      }
      return res;
    }
  };
}
