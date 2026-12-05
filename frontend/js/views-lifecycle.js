// Site Stop (#/sites/<uuid>/stop) and Restore (#/sites/<uuid>/restore) views.
// Actor-scoped sessions isolate attempts per username while preserving same-actor
// uncertain retry recovery. Late responses are guarded by session epoch & route.

import { banner, chip, el, fmtTime, kvList } from './dom.js';
import {
  attemptBelongsToActor, canRetryExact, createMutationAttempt, describeConflictMessage,
  describeDivergedBanner, describeUncertainBanner, isDraftDiverged, recordAttemptResult
} from './retry-state.js';
import { siteHref } from './router.js';

export function createLifecycleController({ api, getSessionContext, isViewActive, onStopped, onRestored, announce }) {
  const stopSessions = new Map();
  const restoreSessions = new Map();

  function getStopSession(actor, siteId) {
    const key = `${actor}\0${siteId}`;
    if (!stopSessions.has(key)) {
      stopSessions.set(key, {
        actor, siteId, loaded: null, confirmText: '', reason: '', attempt: null,
        saving: false, topError: null, conflictRev: null, validationError: null
      });
    }
    return stopSessions.get(key);
  }

  function getRestoreSession(actor, siteId) {
    const key = `${actor}\0${siteId}`;
    if (!restoreSessions.has(key)) {
      restoreSessions.set(key, {
        actor, siteId, loaded: null, attempt: null, saving: false, topError: null, conflictRev: null
      });
    }
    return restoreSessions.get(key);
  }

  function stopPayloadJson(reason) {
    const trimmed = reason.trim();
    return trimmed ? JSON.stringify({ reason: trimmed }) : '{}';
  }

  function buildStopRawBody(requestId, expectedRevision, reason) {
    const trimmed = reason.trim();
    const obj = { request_id: requestId, expected_revision: expectedRevision };
    if (trimmed) obj.reason = trimmed;
    return JSON.stringify(obj);
  }

  function buildRestoreRawBody(requestId, expectedRevision) {
    return JSON.stringify({ request_id: requestId, expected_revision: expectedRevision });
  }

  async function loadSite(session, signal) {
    const res = await api.getSite(session.siteId, signal);
    if (res.kind !== 'ok') {
      session.loaded = null;
      session.topError = res.message || 'Could not load site.';
      return false;
    }
    session.loaded = res.data.site;
    session.conflictRev = null;
    session.topError = null;
    session.validationError = null;
    return true;
  }

  function drawStop(screen, s) {
    if (!s.loaded) {
      screen.replaceChildren(
        el('p', {}, el('a', { href: '#/sites' }, '← Back to Sites')),
        el('h1', { id: 'page-title' }, 'Stop monitoring'),
        banner({ tone: 'danger', title: 'Could not load site', body: s.topError || 'Site unavailable.' })
      );
      return;
    }

    const site = s.loaded;
    const currentJson = stopPayloadJson(s.reason);
    const unresolved = Boolean(attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved);
    const diverged = isDraftDiverged(s.attempt, currentJson, s.actor);
    const retryable = canRetryExact(s.attempt, currentJson, s.actor);
    const alerts = el('div', { class: 'stack' });

    if (unresolved && diverged) {
      const msg = describeDivergedBanner(s.attempt, 'stop request');
      alerts.append(banner({
        tone: 'warn',
        title: msg.title,
        body: msg.body,
        actions: [
          el('button', {
            type: 'button',
            class: 'btn primary',
            disabled: s.saving,
            onClick: () => {
              s.reason = s.attempt.draftSnapshot.reason;
              s.confirmText = site.hostname;
              s.topError = null;
              drawStop(screen, s);
              announce('Restored original unconfirmed stop request.');
            }
          }, 'Restore original draft'),
          el('button', {
            type: 'button',
            class: 'btn danger',
            disabled: s.saving,
            onClick: async () => {
              if (!window.confirm('Abandon the preserved stop retry binding? The earlier stop may already have committed; reloading latest state.')) return;
              s.attempt = null;
              await loadSite(s);
              if (isViewActive('site_stop', site.site_id)) drawStop(screen, s);
              announce('Abandoned stop retry binding and reloaded site.');
            }
          }, 'Abandon retry binding')
        ]
      }));
    } else if (unresolved) {
      const msg = describeUncertainBanner(s.attempt, 'stop request');
      alerts.append(banner({
        tone: 'warn',
        title: msg.title,
        body: [msg.body, s.topError ? `Last response: ${s.topError}` : null].filter(Boolean),
        actions: [el('a', { class: 'btn secondary', href: siteHref(site.site_id) }, 'Check site details')]
      }));
    } else if (s.conflictRev !== null) {
      alerts.append(banner({
        tone: 'danger',
        title: 'Revision conflict',
        body: s.topError || describeConflictMessage('stale_revision', s.conflictRev),
        actions: [
          el('button', {
            type: 'button',
            class: 'btn primary',
            onClick: async () => { s.attempt = null; await loadSite(s); if (isViewActive('site_stop', site.site_id)) drawStop(screen, s); }
          }, 'Reload latest revision')
        ]
      }));
    } else if (s.topError) {
      alerts.append(banner({ tone: 'danger', title: 'Stop request not completed', body: s.topError }));
    }

    if (site.state === 'stopped' && !unresolved) {
      screen.replaceChildren(
        el('p', {}, el('a', { href: siteHref(site.site_id) }, `← Back to ${site.hostname}`)),
        el('h1', { id: 'page-title' }, `Stop monitoring · ${site.hostname}`),
        banner({
          tone: 'inactive',
          role: 'status',
          title: 'This site is already stopped',
          body: `Stopped at ${fmtTime(site.stopped_at)}. Its UUID, schedules, and audit log remain preserved.`,
          actions: [el('a', { class: 'btn primary', href: siteHref(site.site_id, 'restore') }, 'Restore monitoring')]
        })
      );
      return;
    }

    const hostnameMatches = s.confirmText.trim().toLowerCase() === site.hostname.toLowerCase();

    async function submitStop(ev) {
      ev.preventDefault();
      const snapCtx = getSessionContext();
      if (!snapCtx.actor || snapCtx.actor !== s.actor || s.saving) return;
      const submitJson = stopPayloadJson(s.reason);
      const isUnres = Boolean(attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved);
      const isDiv = isDraftDiverged(s.attempt, submitJson, s.actor);
      const isRetry = canRetryExact(s.attempt, submitJson, s.actor);
      const exactMatch = s.confirmText.trim().toLowerCase() === site.hostname.toLowerCase();
      if (isUnres && isDiv) return;
      if (!isRetry && !exactMatch) {
        s.validationError = `Type the exact hostname "${site.hostname}" to confirm stopping this site.`;
        drawStop(screen, s);
        announce(s.validationError);
        return;
      }

      let activeAttempt = s.attempt;
      if (!isRetry) {
        activeAttempt = createMutationAttempt({
          action: 'stop_site',
          actor: s.actor,
          siteId: site.site_id,
          baseRevision: site.revision,
          payloadJson: submitJson,
          serializedBody: '',
          draftSnapshot: { reason: s.reason }
        });
        activeAttempt.serializedBody = buildStopRawBody(activeAttempt.requestId, site.revision, s.reason);
        s.attempt = activeAttempt;
      }

      s.saving = true;
      s.topError = null;
      s.validationError = null;
      s.conflictRev = null;
      drawStop(screen, s);

      const res = await api.stopSite(site.site_id, activeAttempt.serializedBody, site.hostname);
      recordAttemptResult(activeAttempt, res);
      s.saving = false;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        s.loaded = res.site;
        s.attempt = null;
        s.confirmText = '';
        s.reason = '';
      } else if (res.kind === 'refused' && res.code === 'stale_revision') {
        s.conflictRev = res.currentRevision ?? site.revision;
        s.topError = describeConflictMessage('stale_revision', res.currentRevision);
      } else {
        s.topError = res.message || 'Stop request could not be confirmed.';
      }

      const nowCtx = getSessionContext();
      if (nowCtx.epoch !== snapCtx.epoch || nowCtx.actor !== snapCtx.actor) return;
      if (!isViewActive('site_stop', site.site_id)) return;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        onStopped(res.site, res.kind === 'duplicate');
        return;
      }
      drawStop(screen, s);
      announce(s.topError);
    }

    const form = el('form', { class: 'card card-danger stack', onSubmit: submitStop },
      el('h2', {}, 'What stopping does (and does not do)'),
      el('ul', { class: 'stack-tight' },
        el('li', {}, 'Moves this site from Active inventory to Stopped (historical), clears upcoming scheduled runs, and resolves open incidents as site_stopped without sending a message.'),
        el('li', {}, 'Cancels all future checks and future notification attempts: pending and retrying notifications become suppressed, and any retry of an unknown notification is cancelled while retaining uncertainty about the original message.'),
        el('li', {}, 'A notification already in sending (claimed before the stop commits) may still complete and cannot be recalled from an external provider; it is never retried.'),
        el('li', {}, 'Keeps the immutable site UUID, check schedules, historical results, incidents, and audit log intact (no data purge). Makes no proxy, DNS, or panel-hostname changes.')
      ),
      kvList([
        ['Hostname', el('code', { class: 'mono' }, site.hostname)],
        ['Immutable site UUID', el('code', { class: 'mono' }, site.site_id)],
        ['Current revision', `rev ${site.revision}`]
      ]),
      el('div', { class: 'field' },
        el('label', { for: 'stop-reason' }, 'Reason (optional, max 200 characters)'),
        el('input', {
          id: 'stop-reason',
          type: 'text',
          maxlength: 200,
          value: s.reason,
          disabled: s.saving,
          onInput: ev => {
            const wasDiv = isDraftDiverged(s.attempt, stopPayloadJson(s.reason), s.actor);
            s.reason = ev.target.value;
            const nowDiv = isDraftDiverged(s.attempt, stopPayloadJson(s.reason), s.actor);
            if (attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved && wasDiv !== nowDiv) {
              const pos = ev.target.selectionStart;
              drawStop(screen, s);
              const next = screen.querySelector('#stop-reason');
              if (next) {
                next.focus();
                if (typeof pos === 'number' && next.setSelectionRange) next.setSelectionRange(pos, pos);
              }
            }
          }
        })
      ),
      el('div', { class: 'field' },
        el('label', { for: 'stop-confirm-hostname' }, `Type ${site.hostname} to confirm`),
        el('input', {
          id: 'stop-confirm-hostname',
          type: 'text',
          autocomplete: 'off',
          required: true,
          value: s.confirmText,
          disabled: s.saving || retryable,
          'aria-invalid': s.validationError ? 'true' : null,
          onInput: ev => {
            s.confirmText = ev.target.value;
            s.validationError = null;
            const btn = screen.querySelector('#stop-submit-btn');
            if (btn && !retryable) {
              btn.disabled = s.saving || s.confirmText.trim().toLowerCase() !== site.hostname.toLowerCase();
            }
          }
        }),
        s.validationError ? el('p', { class: 'field-error', role: 'alert' }, s.validationError) : null
      ),
      el('div', { class: 'actions' },
        el('button', {
          id: 'stop-submit-btn',
          type: 'submit',
          class: 'btn danger',
          disabled: s.saving || (unresolved && diverged) || (!retryable && !hostnameMatches)
        }, s.saving ? 'Stopping…' : (retryable ? 'Retry exact stop request' : 'Stop monitoring')),
        el('a', { class: 'btn secondary', href: siteHref(site.site_id) }, 'Cancel')
      )
    );

    screen.replaceChildren(
      el('p', {}, el('a', { href: siteHref(site.site_id) }, `← Back to ${site.hostname}`)),
      el('div', { class: 'page-header' },
        el('div', {},
          el('h1', { id: 'page-title' }, `Stop monitoring · ${site.hostname}`),
          el('div', { class: 'chip-row' }, chip(`Revision ${site.revision}`, 'inactive'))
        )
      ),
      alerts,
      form
    );
  }

  function drawRestore(screen, s) {
    if (!s.loaded) {
      screen.replaceChildren(
        el('p', {}, el('a', { href: '#/history' }, '← Back to History')),
        el('h1', { id: 'page-title' }, 'Restore monitoring'),
        banner({ tone: 'danger', title: 'Could not load site', body: s.topError || 'Site unavailable.' })
      );
      return;
    }

    const site = s.loaded;
    const unresolved = Boolean(attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved);
    const retryable = canRetryExact(s.attempt, '{}', s.actor);
    const alerts = el('div', { class: 'stack' });

    if (unresolved) {
      const msg = describeUncertainBanner(s.attempt, 'restore request');
      alerts.append(banner({
        tone: 'warn',
        title: msg.title,
        body: [msg.body, s.topError ? `Last response: ${s.topError}` : null].filter(Boolean),
        actions: [
          el('a', { class: 'btn secondary', href: siteHref(site.site_id) }, 'Check site details'),
          el('button', {
            type: 'button',
            class: 'btn danger',
            disabled: s.saving,
            onClick: async () => {
              if (!window.confirm('Abandon the preserved restore retry binding and reload current server state?')) return;
              s.attempt = null;
              await loadSite(s);
              if (isViewActive('site_restore', site.site_id)) drawRestore(screen, s);
            }
          }, 'Abandon retry binding')
        ]
      }));
    } else if (s.conflictRev !== null) {
      alerts.append(banner({
        tone: 'danger',
        title: 'Revision conflict',
        body: s.topError || describeConflictMessage('stale_revision', s.conflictRev),
        actions: [
          el('button', {
            type: 'button',
            class: 'btn primary',
            onClick: async () => { s.attempt = null; await loadSite(s); if (isViewActive('site_restore', site.site_id)) drawRestore(screen, s); }
          }, 'Reload latest revision')
        ]
      }));
    } else if (s.topError) {
      alerts.append(banner({ tone: 'danger', title: 'Restore not completed', body: s.topError }));
    }

    if (site.state === 'active' && !unresolved) {
      screen.replaceChildren(
        el('p', {}, el('a', { href: siteHref(site.site_id) }, `← Back to ${site.hostname}`)),
        el('h1', { id: 'page-title' }, `Restore monitoring · ${site.hostname}`),
        banner({
          tone: 'info',
          role: 'status',
          title: 'This site is already active',
          body: 'It is already in the Active inventory.',
          actions: [el('a', { class: 'btn primary', href: siteHref(site.site_id) }, 'Open site')]
        })
      );
      return;
    }

    async function submitRestore(ev) {
      ev.preventDefault();
      const snapCtx = getSessionContext();
      if (!snapCtx.actor || snapCtx.actor !== s.actor || s.saving) return;

      let activeAttempt = s.attempt;
      if (!canRetryExact(s.attempt, '{}', s.actor)) {
        activeAttempt = createMutationAttempt({
          action: 'restore_site',
          actor: s.actor,
          siteId: site.site_id,
          baseRevision: site.revision,
          payloadJson: '{}',
          serializedBody: ''
        });
        activeAttempt.serializedBody = buildRestoreRawBody(activeAttempt.requestId, site.revision);
        s.attempt = activeAttempt;
      }

      s.saving = true;
      s.topError = null;
      s.conflictRev = null;
      drawRestore(screen, s);

      const res = await api.restoreSite(site.site_id, activeAttempt.serializedBody, site.hostname);
      recordAttemptResult(activeAttempt, res);
      s.saving = false;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        s.loaded = res.site;
        s.attempt = null;
      } else if (res.kind === 'refused' && res.code === 'stale_revision') {
        s.conflictRev = res.currentRevision ?? site.revision;
        s.topError = describeConflictMessage('stale_revision', res.currentRevision);
      } else {
        s.topError = res.message || 'Restore request could not be confirmed.';
      }

      const nowCtx = getSessionContext();
      if (nowCtx.epoch !== snapCtx.epoch || nowCtx.actor !== snapCtx.actor) return;
      if (!isViewActive('site_restore', site.site_id)) return;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        onRestored(res.site, res.kind === 'duplicate');
        return;
      }
      drawRestore(screen, s);
      announce(s.topError);
    }

    const form = el('form', { class: 'card stack', onSubmit: submitRestore },
      el('p', {}, 'Restoring returns this site to Active with its preserved immutable UUID, timezone, and check schedules under a new generation. Only fresh runs are scheduled; earlier-generation jobs and suppressed notifications are never resurrected.'),
      kvList([
        ['Hostname', el('code', { class: 'mono' }, site.hostname)],
        ['Immutable site UUID', el('code', { class: 'mono' }, site.site_id)],
        ['Stopped at', fmtTime(site.stopped_at)],
        ['Current revision', `rev ${site.revision}`]
      ]),
      el('div', { class: 'actions' },
        el('button', {
          type: 'submit',
          class: 'btn primary',
          disabled: s.saving
        }, s.saving ? 'Restoring…' : (retryable ? 'Retry exact restore request' : 'Restore monitoring')),
        el('a', { class: 'btn secondary', href: siteHref(site.site_id) }, 'Cancel')
      )
    );

    screen.replaceChildren(
      el('p', {}, el('a', { href: '#/history' }, '← Back to History')),
      el('h1', { id: 'page-title' }, `Restore monitoring · ${site.hostname}`),
      alerts,
      form
    );
  }

  return {
    async renderStop(screen, siteId, signal) {
      const ctx = getSessionContext();
      if (!ctx.actor) return;
      const s = getStopSession(ctx.actor, siteId);
      if (!s.loaded || !(attemptBelongsToActor(s.attempt, ctx.actor) && s.attempt.unresolved)) {
        await loadSite(s, signal);
      }
      const nowCtx = getSessionContext();
      if (nowCtx.epoch !== ctx.epoch || nowCtx.actor !== ctx.actor || !isViewActive('site_stop', siteId)) return;
      drawStop(screen, s);
    },
    async renderRestore(screen, siteId, signal) {
      const ctx = getSessionContext();
      if (!ctx.actor) return;
      const s = getRestoreSession(ctx.actor, siteId);
      if (!s.loaded || !(attemptBelongsToActor(s.attempt, ctx.actor) && s.attempt.unresolved)) {
        await loadSite(s, signal);
      }
      const nowCtx = getSessionContext();
      if (nowCtx.epoch !== ctx.epoch || nowCtx.actor !== ctx.actor || !isViewActive('site_restore', siteId)) return;
      drawRestore(screen, s);
    }
  };
}
