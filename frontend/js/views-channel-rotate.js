// Replace Telegram credentials form controller (POST /api/v1/channels/<uuid>/credentials).
// Retains enabled state, clears needs_attention and backoff, sends zero messages,
// pins expected_revision on unresolved retries across Reload channels, fences
// late responses after leave+return via per-form lifetime generation + AbortSignal,
// and wipes secrets on success, cancel, leave, or logout.

import { banner, el } from './dom.js';
import { renderFieldError, renderUncertainControls, wipeAttempt } from './channel-creds-shared.js';
import {
  attemptBelongsToActor,
  canRetryExact,
  createMutationAttempt,
  describeConflictMessage,
  isDraftDiverged,
  recordAttemptResult
} from './retry-state.js';

function payloadJson(revision, token, chatId) {
  return JSON.stringify({ expected_revision: revision, token: token.trim(), chat_id: chatId.trim() });
}

function buildBody(requestId, expectedRevision, token, chatId) {
  return JSON.stringify({
    request_id: requestId,
    expected_revision: expectedRevision,
    token: token.trim(),
    chat_id: chatId.trim()
  });
}

export function createChannelRotateController({ api, getSessionContext, isViewActive, announce }) {
  const states = new Map(); // `${actor}::${channelId}` -> state
  let lifetimeGen = 0;

  function keyFor(actor, channelId) {
    return `${actor}::${String(channelId).toLowerCase()}`;
  }

  function clearKey(key) {
    lifetimeGen += 1;
    const s = states.get(key);
    if (s) {
      wipeAttempt(s.attempt);
      s.token = '';
      s.chatId = '';
      states.delete(key);
    }
  }

  function clearSecrets() {
    lifetimeGen += 1;
    for (const key of Array.from(states.keys())) clearKey(key);
  }

  function toggle(actor, ch, redraw) {
    const key = keyFor(actor, ch.channel_id);
    const existing = states.get(key);
    if (existing) {
      if (existing.attempt && existing.attempt.unresolved) existing.open = true;
      else clearKey(key);
    } else {
      states.set(key, {
        actor, channelId: ch.channel_id, open: true, expectedRevision: ch.revision,
        token: '', chatId: '', saving: false, attempt: null,
        fieldErrors: {}, topError: null, conflictRev: null, abandonChecked: false
      });
    }
    redraw();
  }

  function render({ ch, actor, snapEpoch, signal, onRotated, onReloadChannels, redraw }) {
    const key = keyFor(actor, ch.channel_id);
    const s = states.get(key);
    if (!s || (!s.open && !(s.attempt && s.attempt.unresolved))) return null;

    const unresolved = Boolean(attemptBelongsToActor(s.attempt, actor) && s.attempt.unresolved);
    // Keep original expected_revision pinned while an attempt is unresolved so
    // Reload channels observing rev+1 never blocks or silently mutates the retry.
    if (!unresolved) s.expectedRevision = ch.revision;
    const activeRev = unresolved && s.attempt ? s.attempt.baseRevision : s.expectedRevision;
    const currentJson = payloadJson(s.expectedRevision, s.token, s.chatId);
    const diverged = isDraftDiverged(s.attempt, currentJson, actor);
    const retryable = canRetryExact(s.attempt, currentJson, actor);

    async function handleRotate(ev) {
      ev.preventDefault();
      const nowCtx = getSessionContext();
      if ((signal && signal.aborted) || !nowCtx.actor || nowCtx.actor !== actor || nowCtx.epoch !== snapEpoch || s.saving) return;
      const submitJson = payloadJson(s.expectedRevision, s.token, s.chatId);
      const isUnres = Boolean(attemptBelongsToActor(s.attempt, actor) && s.attempt.unresolved);
      if (isUnres && isDraftDiverged(s.attempt, submitJson, actor)) return;

      let activeAttempt = s.attempt;
      if (!canRetryExact(s.attempt, submitJson, actor)) {
        activeAttempt = createMutationAttempt({
          action: 'rotate_credentials',
          actor,
          siteId: ch.channel_id,
          baseRevision: s.expectedRevision,
          payloadJson: submitJson,
          serializedBody: '',
          draftSnapshot: { expectedRevision: s.expectedRevision, token: s.token, chatId: s.chatId }
        });
        activeAttempt.serializedBody = buildBody(activeAttempt.requestId, s.expectedRevision, s.token, s.chatId);
        s.attempt = activeAttempt;
      }

      const snapGen = lifetimeGen;
      const snapState = s;
      const snapAttempt = activeAttempt;
      s.saving = true;
      s.topError = null;
      s.fieldErrors = {};
      s.conflictRev = null;
      redraw();

      const res = await api.rotateChannelCredentials(ch.channel_id, snapAttempt.serializedBody);
      recordAttemptResult(snapAttempt, res);

      const afterCtx = getSessionContext();
      const stale = (
        (signal && signal.aborted) ||
        lifetimeGen !== snapGen ||
        states.get(key) !== snapState ||
        snapState.attempt !== snapAttempt ||
        afterCtx.epoch !== snapEpoch ||
        afterCtx.actor !== actor ||
        !isViewActive('notifications')
      );
      if (stale) {
        wipeAttempt(snapAttempt);
        return;
      }

      s.saving = false;
      if (res.kind === 'saved' || res.kind === 'duplicate') {
        clearKey(key);
        onRotated(res.channel, res.kind === 'duplicate');
        return;
      }

      if (res.kind === 'refused' && !snapAttempt.unresolved) {
        wipeAttempt(snapAttempt);
        s.attempt = null;
        s.fieldErrors = res.fields || {};
        if (res.code === 'stale_revision') {
          s.conflictRev = res.currentRevision ?? ch.revision;
          s.topError = describeConflictMessage('stale_revision', res.currentRevision);
        } else {
          s.topError = res.message || 'Could not replace credentials.';
        }
      } else {
        s.topError = res.code === 'credentials_unavailable'
          ? 'The private credential store is unavailable (503). Retry the exact request once resolved, or abandon after reloading.'
          : (res.message || 'Credential replacement could not be confirmed.');
      }
      redraw();
      announce(s.topError);
    }

    function onInput(field, val) {
      const wasDiv = isDraftDiverged(s.attempt, payloadJson(s.expectedRevision, s.token, s.chatId), actor);
      s[field] = val;
      const nowDiv = isDraftDiverged(s.attempt, payloadJson(s.expectedRevision, s.token, s.chatId), actor);
      if (attemptBelongsToActor(s.attempt, actor) && s.attempt.unresolved && wasDiv !== nowDiv) redraw();
    }

    const prefix = `rotate-${ch.channel_id}`;
    const revTitle = unresolved && activeRev !== ch.revision
      ? `Replace credentials for ${ch.label} (retrying rev ${activeRev}; channel now rev ${ch.revision})`
      : `Replace credentials for ${ch.label} (rev ${activeRev})`;

    return el('div', { class: 'test-confirm-box', 'data-rotate-box': ch.channel_id },
      el('div', { class: 'page-header' },
        el('strong', {}, revTitle),
        !unresolved
          ? el('button', { type: 'button', class: 'btn secondary', disabled: s.saving, onClick: () => { clearKey(key); redraw(); } }, 'Cancel')
          : null
      ),
      el('p', { class: 'small muted' }, 'Retains enabled/disabled state, clears needs_attention and backoff, and sends no Telegram message. Queued messages keep their previously bound credentials.'),
      unresolved
        ? renderUncertainControls({
            st: s,
            diverged,
            idPrefix: prefix,
            onRestore: () => {
              const snap = s.attempt && s.attempt.draftSnapshot;
              if (snap) {
                s.expectedRevision = snap.expectedRevision;
                s.token = snap.token;
                s.chatId = snap.chatId;
                s.abandonChecked = false;
              }
              redraw();
            },
            onAbandon: () => {
              if (!s.abandonChecked) return;
              clearKey(key);
              redraw();
            },
            redraw
          })
        : null,
      s.topError
        ? banner({
            tone: unresolved || s.conflictRev ? 'warn' : 'danger',
            role: 'alert',
            title: s.conflictRev ? 'Revision conflict on channel' : (unresolved ? 'Rotation uncertain' : 'Could not replace credentials'),
            body: s.topError,
            actions: stConflictActions(s.conflictRev, () => { clearKey(key); onReloadChannels(); })
          })
        : null,
      el('form', { class: 'stack-tight', 'data-rotate-form': ch.channel_id, onSubmit: handleRotate },
        el('div', { class: 'field' },
          el('label', { for: `${prefix}-token` }, 'New Telegram bot token (write-only)'),
          el('input', {
            id: `${prefix}-token`, type: 'password', autocomplete: 'off', required: true,
            value: s.token, disabled: s.saving, onInput: ev => onInput('token', ev.target.value)
          }),
          renderFieldError(s.fieldErrors, 'token')
        ),
        el('div', { class: 'field' },
          el('label', { for: `${prefix}-chat-id` }, 'New Telegram chat ID (write-only)'),
          el('input', {
            id: `${prefix}-chat-id`, type: 'password', autocomplete: 'off', required: true,
            value: s.chatId, disabled: s.saving, onInput: ev => onInput('chatId', ev.target.value)
          }),
          renderFieldError(s.fieldErrors, 'chat_id')
        ),
        el('div', { class: 'actions' },
          el('button', {
            type: 'submit', id: `${prefix}-submit-btn`, class: 'btn primary',
            disabled: s.saving || (unresolved && diverged)
          }, s.saving ? 'Replacing…' : (retryable ? 'Retry exact credential update' : 'Save replacement credentials'))
        )
      )
    );
  }

  return { clearSecrets, toggle, render };
}

function stConflictActions(conflictRev, onReload) {
  return conflictRev ? [el('button', { type: 'button', class: 'btn secondary', onClick: onReload }, 'Reload channels')] : [];
}
