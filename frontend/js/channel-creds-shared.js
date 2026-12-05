// Shared write-only credential form helpers: secret wiping and uncertain-retry
// divergence / Restore / confirm-gated Abandon banner.

import { banner, el } from './dom.js';

export function wipeAttempt(attempt) {
  if (!attempt) return;
  attempt.serializedBody = '';
  attempt.payloadJson = '';
  attempt.draftSnapshot = null;
}

export function renderFieldError(errors, key) {
  const list = errors && Array.isArray(errors[key]) ? errors[key] : [];
  return list.length ? el('p', { class: 'field-error', role: 'alert' }, list.join(' ')) : null;
}

export function renderUncertainControls({ st, diverged, idPrefix, onRestore, onAbandon, redraw }) {
  const msg = diverged
    ? 'You edited the form while an earlier save is unconfirmed. New saves are blocked until you restore the original draft to retry the exact request, or explicitly confirm abandoning it.'
    : 'The earlier save could not be confirmed and may have succeeded on the server. Retry sends the exact same request_id and raw bytes without creating duplicates.';

  return banner({
    tone: 'warn',
    role: 'alert',
    title: diverged ? 'Draft changed while an earlier save is unconfirmed' : 'Unconfirmed credential save',
    body: [
      msg,
      el('label', { class: 'check-toggle small' },
        el('input', {
          type: 'checkbox',
          id: `${idPrefix}-abandon-confirm`,
          checked: st.abandonChecked,
          disabled: st.saving,
          onChange: ev => { st.abandonChecked = ev.target.checked; redraw(); }
        }),
        'I confirm discarding the unconfirmed retry (the earlier request may have committed)'
      )
    ],
    actions: [
      diverged
        ? el('button', {
            type: 'button',
            id: `${idPrefix}-restore-btn`,
            class: 'btn primary',
            disabled: st.saving,
            onClick: onRestore
          }, 'Restore original draft')
        : null,
      el('button', {
        type: 'button',
        id: `${idPrefix}-abandon-btn`,
        class: 'btn secondary',
        disabled: st.saving || !st.abandonChecked,
        onClick: onAbandon
      }, 'Abandon unconfirmed request')
    ]
  });
}
