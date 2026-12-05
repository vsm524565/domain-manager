// Add Telegram channel form controller (POST /api/v1/channels).
// Creates disabled channels without sending messages; write-only password inputs
// with autocomplete="off", exact-byte retry, divergence block, per-form lifetime
// fencing against late responses after leave+return, and secret wiping.

import { banner, el } from './dom.js';
import { renderFieldError, renderUncertainControls, wipeAttempt } from './channel-creds-shared.js';
import {
  attemptBelongsToActor,
  canRetryExact,
  createMutationAttempt,
  isDraftDiverged,
  recordAttemptResult
} from './retry-state.js';

function payloadJson(label, token, chatId) {
  return JSON.stringify({ label: label.trim(), token: token.trim(), chat_id: chatId.trim() });
}

function buildBody(requestId, label, token, chatId) {
  return JSON.stringify({
    request_id: requestId,
    label: label.trim(),
    token: token.trim(),
    chat_id: chatId.trim()
  });
}

export function createChannelAddController({ api, getSessionContext, isViewActive, announce }) {
  let st = null;
  let lifetimeGen = 0;

  function clearSecrets() {
    lifetimeGen += 1;
    if (st) {
      wipeAttempt(st.attempt);
      st.label = '';
      st.token = '';
      st.chatId = '';
    }
    st = null;
  }

  function ensure(actor) {
    if (!st || st.actor !== actor) {
      clearSecrets();
      st = {
        actor, open: false, label: '', token: '', chatId: '',
        saving: false, attempt: null, fieldErrors: {}, topError: null, abandonChecked: false
      };
    }
    return st;
  }

  function open(actor, redraw) {
    ensure(actor).open = true;
    redraw();
  }

  function render({ actor, snapEpoch, signal, onSaved, redraw }) {
    const s = ensure(actor);
    if (!s.open && !(s.attempt && s.attempt.unresolved)) return null;

    const currentJson = payloadJson(s.label, s.token, s.chatId);
    const unresolved = Boolean(attemptBelongsToActor(s.attempt, actor) && s.attempt.unresolved);
    const diverged = isDraftDiverged(s.attempt, currentJson, actor);
    const retryable = canRetryExact(s.attempt, currentJson, actor);

    async function handleSubmit(ev) {
      ev.preventDefault();
      const nowCtx = getSessionContext();
      if ((signal && signal.aborted) || !nowCtx.actor || nowCtx.actor !== actor || nowCtx.epoch !== snapEpoch || s.saving) return;
      const submitJson = payloadJson(s.label, s.token, s.chatId);
      const isUnres = Boolean(attemptBelongsToActor(s.attempt, actor) && s.attempt.unresolved);
      if (isUnres && isDraftDiverged(s.attempt, submitJson, actor)) return;

      let activeAttempt = s.attempt;
      if (!canRetryExact(s.attempt, submitJson, actor)) {
        activeAttempt = createMutationAttempt({
          action: 'create_channel',
          actor,
          siteId: null,
          baseRevision: null,
          payloadJson: submitJson,
          serializedBody: '',
          draftSnapshot: { label: s.label, token: s.token, chatId: s.chatId }
        });
        activeAttempt.serializedBody = buildBody(activeAttempt.requestId, s.label, s.token, s.chatId);
        s.attempt = activeAttempt;
      }

      const snapGen = lifetimeGen;
      const snapState = s;
      const snapAttempt = activeAttempt;
      s.saving = true;
      s.topError = null;
      s.fieldErrors = {};
      redraw();

      const res = await api.createChannel(snapAttempt.serializedBody);
      recordAttemptResult(snapAttempt, res);

      const afterCtx = getSessionContext();
      const stale = (
        (signal && signal.aborted) ||
        lifetimeGen !== snapGen ||
        st !== snapState ||
        snapState.attempt !== snapAttempt ||
        afterCtx.epoch !== snapEpoch ||
        afterCtx.actor !== actor ||
        !isViewActive('notifications')
      );
      if (stale) {
        // Fence late completion: wipe ONLY this old attempt, never any newly opened form.
        wipeAttempt(snapAttempt);
        return;
      }

      s.saving = false;
      if (res.kind === 'saved' || res.kind === 'duplicate') {
        clearSecrets();
        onSaved(res.channel, res.kind === 'duplicate');
        return;
      }

      if (res.kind === 'refused' && !snapAttempt.unresolved) {
        wipeAttempt(snapAttempt);
        s.attempt = null;
        s.fieldErrors = res.fields || {};
        s.topError = res.message || 'Could not create Telegram channel.';
      } else {
        s.topError = res.code === 'credentials_unavailable'
          ? 'The private credential store is unavailable (503). Retry the exact request once resolved, or abandon after checking channels.'
          : (res.message || 'Channel creation could not be confirmed.');
      }
      redraw();
      announce(s.topError);
    }

    function onInput(field, val) {
      const wasDiv = isDraftDiverged(s.attempt, payloadJson(s.label, s.token, s.chatId), actor);
      s[field] = val;
      const nowDiv = isDraftDiverged(s.attempt, payloadJson(s.label, s.token, s.chatId), actor);
      if (attemptBelongsToActor(s.attempt, actor) && s.attempt.unresolved && wasDiv !== nowDiv) redraw();
    }

    return el('section', { class: 'test-confirm-box', id: 'add-channel-panel', 'aria-labelledby': 'add-ch-h' },
      el('div', { class: 'page-header' },
        el('div', {},
          el('h3', { id: 'add-ch-h' }, 'Add Telegram channel'),
          el('p', { class: 'small muted' }, 'Creates a disabled Telegram channel without sending any message. Bot tokens and full chat IDs are write-only and never displayed as text.')
        ),
        !unresolved
          ? el('button', { type: 'button', class: 'btn secondary', disabled: s.saving, onClick: () => { clearSecrets(); redraw(); } }, 'Cancel')
          : null
      ),
      unresolved
        ? renderUncertainControls({
            st: s,
            diverged,
            idPrefix: 'add-channel',
            onRestore: () => {
              const snap = s.attempt && s.attempt.draftSnapshot;
              if (snap) {
                s.label = snap.label;
                s.token = snap.token;
                s.chatId = snap.chatId;
                s.abandonChecked = false;
              }
              redraw();
            },
            onAbandon: () => {
              if (!s.abandonChecked) return;
              clearSecrets();
              redraw();
            },
            redraw
          })
        : null,
      s.topError ? banner({ tone: unresolved ? 'warn' : 'danger', role: 'alert', title: unresolved ? 'Submission uncertain' : 'Could not save channel', body: s.topError }) : null,
      el('form', { id: 'add-channel-form', class: 'stack-tight', onSubmit: handleSubmit },
        el('div', { class: 'field' },
          el('label', { for: 'add-channel-label' }, 'Channel label'),
          el('input', {
            id: 'add-channel-label', type: 'text', autocomplete: 'off', maxlength: 40, required: true,
            value: s.label, disabled: s.saving, placeholder: 'Ops Telegram',
            onInput: ev => onInput('label', ev.target.value)
          }),
          renderFieldError(s.fieldErrors, 'label')
        ),
        el('div', { class: 'field' },
          el('label', { for: 'add-channel-token' }, 'Telegram bot token (write-only)'),
          el('input', {
            id: 'add-channel-token', type: 'password', autocomplete: 'off', required: true,
            value: s.token, disabled: s.saving, onInput: ev => onInput('token', ev.target.value)
          }),
          renderFieldError(s.fieldErrors, 'token')
        ),
        el('div', { class: 'field' },
          el('label', { for: 'add-channel-chat-id' }, 'Telegram chat ID (write-only)'),
          el('input', {
            id: 'add-channel-chat-id', type: 'password', autocomplete: 'off', required: true,
            value: s.chatId, disabled: s.saving, onInput: ev => onInput('chatId', ev.target.value)
          }),
          renderFieldError(s.fieldErrors, 'chat_id')
        ),
        el('div', { class: 'actions' },
          el('button', {
            type: 'submit', id: 'add-channel-submit-btn', class: 'btn primary',
            disabled: s.saving || (unresolved && diverged)
          }, s.saving ? 'Saving…' : (retryable ? 'Retry exact create request' : 'Save disabled channel'))
        )
      )
    );
  }

  return { clearSecrets, open, render };
}
