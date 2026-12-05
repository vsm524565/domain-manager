// Channel card status header and explicit test-send box renderers (P2a).
// Kept separate from views-notifications.js so every frontend module stays ~400 lines.

import { chip, el, fmtTime } from './dom.js';
import { attemptBelongsToActor } from './retry-state.js';

export function buildChannelToggleBody(requestId, expectedRevision, enabled) {
  return JSON.stringify({ request_id: requestId, expected_revision: expectedRevision, enabled: Boolean(enabled) });
}

export function buildChannelTestBody(requestId, expectedRevision) {
  return JSON.stringify({ request_id: requestId, expected_revision: expectedRevision, confirm: 'send_test' });
}

export function renderChannelStatusSlot({
  ch, entry, actor, toggleAttempt, testAttempt, isBusy, testOpen,
  onToggle, onAbandonToggle, onOpenRotate, onToggleTest
}) {
  const toggleUnres = Boolean(attemptBelongsToActor(toggleAttempt, actor) && toggleAttempt.unresolved);
  const testUnres = Boolean(attemptBelongsToActor(testAttempt, actor) && testAttempt.unresolved);
  const targetEnabled = toggleUnres && toggleAttempt.draftSnapshot ? toggleAttempt.draftSnapshot.enabled : !ch.enabled;

  entry.article.className = `channel-card${ch.needs_attention ? ' needs-attention' : ''}`;
  entry.statusSlot.replaceChildren(
    el('div', { class: 'page-header' },
      el('div', {},
        el('h3', {}, `${ch.label} (${ch.kind})`),
        el('div', { class: 'chip-row' },
          chip(ch.enabled ? 'Enabled' : 'Disabled', ch.enabled ? 'info' : 'inactive'),
          chip(`Destination: ${ch.destination_masked}`, 'inactive'),
          chip(`rev ${ch.revision}`, 'inactive'),
          ch.needs_attention ? chip('Needs attention (replace credentials)', 'danger') : null,
          ch.backoff_until ? chip(`Backoff until ${fmtTime(ch.backoff_until)}`, 'warn') : null
        )
      ),
      el('div', { class: 'actions' },
        el('button', {
          type: 'button', class: 'btn secondary', disabled: isBusy, 'data-action': 'toggle-channel',
          onClick: () => onToggle(ch, targetEnabled)
        }, isBusy ? 'Working…' : (toggleUnres ? `Retry exact ${targetEnabled ? 'enable' : 'disable'}` : (ch.enabled ? 'Disable channel' : 'Enable channel'))),
        toggleUnres
          ? el('button', { type: 'button', class: 'btn secondary', disabled: isBusy, onClick: onAbandonToggle }, 'Abandon & reload')
          : null,
        el('button', {
          type: 'button', class: 'btn secondary', disabled: isBusy, 'data-action': 'open-rotate-panel',
          onClick: onOpenRotate
        }, 'Replace credentials'),
        el('button', {
          type: 'button', class: 'btn primary', disabled: isBusy || (!ch.enabled && !testUnres), 'data-action': 'open-test-panel',
          onClick: () => onToggleTest(testOpen && !testUnres)
        }, testUnres ? 'Test send unconfirmed' : 'Prepare test send')
      )
    ),
    ch.needs_attention
      ? el('p', { class: 'field-error' }, 'Provider refused credentials or destination. Use Replace credentials below (or host CLI channel-rotate) to clear needs_attention and backoff.')
      : null,
    !ch.enabled
      ? el('p', { class: 'muted small' }, 'Channel is disabled. Enable this channel before queuing an explicit test notification.')
      : null
  );
}

export function renderChannelTestSlot({
  ch, entry, actor, testAttempt, isBusy, testOpen, testConfirmedCheck,
  onConfirmChange, onSubmitTest, onCancelTest
}) {
  const testUnres = Boolean(attemptBelongsToActor(testAttempt, actor) && testAttempt.unresolved);
  entry.testSlot.replaceChildren(
    testOpen
      ? el('div', { class: 'test-confirm-box', 'data-test-box': ch.channel_id },
          el('strong', {}, `Explicit test notification for ${ch.label} (${ch.destination_masked})`),
          el('p', { class: 'small muted' }, 'Queuing a test notification returns HTTP 202 (pending / queued — not confirmed sent). After queuing, check the canonical notification record for confirmed sent, unknown, or dead status.'),
          !testUnres
            ? el('label', { class: 'check-toggle' },
                el('input', {
                  type: 'checkbox', id: `confirm-test-${ch.channel_id}`, checked: testConfirmedCheck, disabled: isBusy,
                  onChange: ev => onConfirmChange(ev.target.checked)
                }),
                `I explicitly confirm queuing a test notification to ${ch.destination_masked}`
              )
            : el('p', { class: 'field-error' }, 'An earlier test-send request is unconfirmed. Retry exact request to reuse the same request_id and raw bytes without double-queuing.'),
          el('div', { class: 'actions' },
            el('button', {
              type: 'button', class: 'btn primary', id: `submit-test-${ch.channel_id}`,
              disabled: isBusy || (!testUnres && !testConfirmedCheck), onClick: onSubmitTest
            }, isBusy ? 'Queuing…' : (testUnres ? 'Retry exact test request' : 'Queue test notification')),
            el('button', {
              type: 'button', class: 'btn secondary', disabled: isBusy, onClick: onCancelTest
            }, testUnres ? 'Abandon unconfirmed test' : 'Cancel')
          )
        )
      : ''
  );
}
