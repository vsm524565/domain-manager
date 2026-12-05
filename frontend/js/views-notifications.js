// Channels & Notifications list controller (#/notifications) for Domain Manager (P2a).
// Separates persistent credential form slots (Add / Rotate / Test) from in-place
// status slots (delivery worker banner, channel chips, tracked test box, outbox
// table) so auto-refresh NEVER replaces open credential forms, focus, or retries.

import { banner, el } from './dom.js';
import { projectRuntime, watchSnapshotExpiry } from './freshness-clock.js';
import {
  attemptBelongsToActor,
  canRetryExact,
  createMutationAttempt,
  describeConflictMessage,
  recordAttemptResult
} from './retry-state.js';
import { NOTIFICATION_STATES } from './validators.js';
import { createChannelAddController } from './views-channel-add.js';
import {
  buildChannelTestBody,
  buildChannelToggleBody,
  renderChannelStatusSlot,
  renderChannelTestSlot
} from './views-channel-card.js';
import { createChannelRotateController } from './views-channel-rotate.js';
import {
  notificationStateChip,
  renderNotificationDetailView,
  renderNotificationsTable,
  renderTrackedTestBox
} from './views-notification-detail.js';

export { notificationStateChip };

export function createNotificationsController({ api, getSessionContext, isViewActive, announce, onChannelChanged = null }) {
  const toggleAttempts = new Map();
  const testAttempts = new Map();
  const addCtrl = createChannelAddController({ api, getSessionContext, isViewActive, announce });
  const rotateCtrl = createChannelRotateController({ api, getSessionContext, isViewActive, announce });
  let activePollTimer = null;
  let listGen = 0;

  function stopPolling() {
    if (activePollTimer !== null) {
      window.clearTimeout(activePollTimer);
      activePollTimer = null;
    }
  }

  function clearSecrets() {
    stopPolling();
    addCtrl.clearSecrets();
    rotateCtrl.clearSecrets();
  }

  function actorKey(actor, channelId) {
    return `${actor}::${String(channelId).toLowerCase()}`;
  }

  async function renderList({ screen, stateFilter = '', kindFilter = '', channelFilter = '', signal }) {
    stopPolling();
    listGen += 1;
    const snapListGen = listGen;
    const ctx = getSessionContext();
    const actor = ctx.actor;
    const snapEpoch = ctx.epoch;

    function isStillActive() {
      const now = getSessionContext();
      return (!signal || !signal.aborted) && listGen === snapListGen && now.epoch === snapEpoch && now.actor === actor && isViewActive('notifications');
    }

    const [rtRes, chRes, notifRes] = await Promise.all([
      api.getRuntime(signal),
      api.listChannels(signal),
      api.listNotifications({ state: stateFilter, kind: kindFilter, channelId: channelFilter, limit: 50 }, signal)
    ]);

    if (!isStillActive()) return null;

    if (chRes.kind !== 'ok' && chRes.status === 404) {
      screen.replaceChildren(
        el('h1', { id: 'page-title' }, 'Notifications & Channels'),
        banner({
          tone: 'inactive', role: 'status',
          title: 'Notifications not available on this server',
          body: 'This server does not expose P2a channel or notification endpoints yet.'
        })
      );
      announce('Notifications endpoint not available.');
      return null;
    }

    let currentRtRes = rtRes;
    let channels = chRes.kind === 'ok' ? [...chRes.data.channels] : [];
    let chError = chRes.kind === 'ok' ? null : (chRes.message || 'Could not load channels.');
    let notifications = notifRes.kind === 'ok' ? [...notifRes.data.notifications] : [];
    let notifCursor = notifRes.kind === 'ok' ? (notifRes.data.next_cursor || null) : null;
    let notifError = notifRes.kind === 'ok' ? null : (notifRes.message || 'Could not load notifications.');
    let loadingMore = false;

    let openTestChannelId = null;
    let testConfirmedCheck = false;
    let busyChannelId = null;
    let channelNotice = null;
    let trackedNotification = null;
    let pollCount = 0;
    let stopExpiry = null;

    function resetExpiry(raw) {
      if (stopExpiry) { stopExpiry(); stopExpiry = null; }
      if (raw) {
        stopExpiry = watchSnapshotExpiry({
          snapshot: raw, signal,
          onUpdate: projected => { if (isStillActive()) renderDeliveryBanner(projected); }
        });
      }
    }

    if (signal) signal.addEventListener('abort', () => { resetExpiry(null); clearSecrets(); }, { once: true });

    const noticeSlot = el('div', { id: 'notif-notice-slot' });
    const deliveryBannerSlot = el('div', { id: 'notif-delivery-banner-slot' });
    const trackedSlot = el('div', { id: 'notif-tracked-slot' });
    const channelsHeading = el('h2', { id: 'channels-h' }, `Notification channels (${channels.length})`);
    const addFormSlot = el('div', { id: 'notif-add-form-slot' });
    const channelsErrSlot = el('div', { id: 'notif-channels-err-slot' });
    const channelsListSlot = el('div', { id: 'notif-channels-list-slot', class: 'stack-tight' });
    const outboxBodySlot = el('div', { id: 'notif-outbox-body-slot', class: 'stack-tight' });
    const channelDomMap = new Map();

    function renderNotice() {
      noticeSlot.replaceChildren(
        channelNotice ? banner({ tone: channelNotice.tone, title: channelNotice.title, body: channelNotice.body }) : ''
      );
    }

    function renderDeliveryBanner(projectedRt) {
      if (projectedRt) {
        const deliveryState = projectedRt.components.delivery.effectiveState;
        if (deliveryState === 'alive') { deliveryBannerSlot.replaceChildren(); return; }
        deliveryBannerSlot.replaceChildren(banner({
          tone: 'warn', role: 'alert',
          title: projectedRt.snapshotExpired
            ? 'Delivery worker heartbeat snapshot expired — status unknown'
            : `Delivery worker heartbeat is ${deliveryState}`,
          body: 'Queued notifications may remain pending until the delivery worker heartbeat is confirmed fresh (-5..60s inclusive). Enabled channels do not guarantee confirmed delivery.'
        }));
      } else if (currentRtRes.kind !== 'ok' && currentRtRes.status !== 404) {
        deliveryBannerSlot.replaceChildren(banner({
          tone: 'warn', role: 'alert',
          title: 'Delivery worker heartbeat is unknown',
          body: `${currentRtRes.message || 'Could not validate /api/v1/runtime.'} Do not assume queued notifications are being delivered.`
        }));
      } else {
        deliveryBannerSlot.replaceChildren();
      }
    }

    function renderTracked() {
      trackedSlot.replaceChildren(
        renderTrackedTestBox(trackedNotification, () => pollTrackedNotification(trackedNotification.notification_id, true)) || ''
      );
    }

    function renderAddForm() {
      addFormSlot.replaceChildren(
        addCtrl.render({
          actor, snapEpoch, signal, redraw: renderAddForm,
          onSaved: (created, isDup) => {
            const exists = channels.some(item => item.channel_id === created.channel_id);
            channels = exists ? channels.map(item => (item.channel_id === created.channel_id ? created : item)) : [...channels, created];
            if (onChannelChanged) onChannelChanged();
            channelNotice = {
              tone: 'info',
              title: isDup ? `Channel ${created.label} was already created (disabled, rev ${created.revision})` : `Added disabled channel ${created.label} (rev ${created.revision})`,
              body: `Saved destination ${created.destination_masked} with zero outbound sends. Explicitly enable the channel and queue a test notification when ready.`
            };
            renderNotice();
            renderAddForm();
            syncChannelCards(true);
            announce(channelNotice.title);
          }
        }) || ''
      );
    }

    function drawChannelStatus(ch, entry) {
      const key = actorKey(actor, ch.channel_id);
      const testAtt = testAttempts.get(key) || null;
      const testUnres = Boolean(attemptBelongsToActor(testAtt, actor) && testAtt.unresolved);
      renderChannelStatusSlot({
        ch, entry, actor,
        toggleAttempt: toggleAttempts.get(key) || null,
        testAttempt: testAtt,
        isBusy: busyChannelId === ch.channel_id,
        testOpen: openTestChannelId === ch.channel_id || testUnres,
        onToggle: submitToggle,
        onAbandonToggle: () => { toggleAttempts.delete(key); reloadChannelsOnly(); },
        onOpenRotate: () => rotateCtrl.toggle(actor, ch, () => drawChannelRotate(ch, entry)),
        onToggleTest: shouldClose => {
          openTestChannelId = shouldClose ? null : ch.channel_id;
          testConfirmedCheck = false;
          drawChannelStatus(ch, entry);
          drawChannelTest(ch, entry);
        }
      });
    }

    function drawChannelRotate(ch, entry) {
      entry.rotateSlot.replaceChildren(
        rotateCtrl.render({
          ch, actor, snapEpoch, signal, onReloadChannels: reloadChannelsOnly,
          redraw: () => drawChannelRotate(channels.find(c => c.channel_id === ch.channel_id) || ch, entry),
          onRotated: (updated, isDup) => {
            channels = channels.map(item => (item.channel_id === updated.channel_id ? updated : item));
            if (onChannelChanged) onChannelChanged();
            channelNotice = {
              tone: 'info',
              title: isDup ? `Credentials already rotated for ${updated.label} (rev ${updated.revision})` : `Replaced credentials for ${updated.label} (rev ${updated.revision})`,
              body: `Masked destination is ${updated.destination_masked}. Enabled state retained; needs_attention and backoff cleared. No message was sent.`
            };
            renderNotice();
            drawChannelStatus(updated, entry);
            drawChannelRotate(updated, entry);
            announce(channelNotice.title);
          }
        }) || ''
      );
    }

    function drawChannelTest(ch, entry) {
      const key = actorKey(actor, ch.channel_id);
      const testAtt = testAttempts.get(key) || null;
      const testUnres = Boolean(attemptBelongsToActor(testAtt, actor) && testAtt.unresolved);
      renderChannelTestSlot({
        ch, entry, actor, testAttempt: testAtt,
        isBusy: busyChannelId === ch.channel_id,
        testOpen: openTestChannelId === ch.channel_id || testUnres,
        testConfirmedCheck,
        onConfirmChange: checked => { testConfirmedCheck = checked; drawChannelTest(ch, entry); },
        onSubmitTest: () => submitTestSend(ch),
        onCancelTest: () => {
          testAttempts.delete(key);
          openTestChannelId = null;
          testConfirmedCheck = false;
          drawChannelStatus(ch, entry);
          drawChannelTest(ch, entry);
        }
      });
    }

    function syncChannelCards(includeForms = false) {
      channelsHeading.textContent = `Notification channels (${channels.length})`;
      channelsErrSlot.replaceChildren(chError ? banner({ tone: 'danger', title: 'Could not load channels', body: chError }) : '');
      if (chError) return;
      if (channels.length === 0) {
        channelDomMap.clear();
        channelsListSlot.replaceChildren(el('p', { class: 'muted' }, 'No notification channels configured yet. Use Add Telegram channel above to create a disabled channel, then enable and test it explicitly.'));
        return;
      }
      const emptyP = channelsListSlot.querySelector(':scope > p.muted');
      if (emptyP) emptyP.remove();

      const seen = new Set();
      for (const ch of channels) {
        seen.add(ch.channel_id);
        let entry = channelDomMap.get(ch.channel_id);
        const createdNew = !entry;
        if (!entry) {
          const statusSlot = el('div', { class: 'stack-tight', 'data-channel-status': ch.channel_id });
          const rotateSlot = el('div', { 'data-rotate-slot': ch.channel_id });
          const testSlot = el('div', { 'data-test-slot': ch.channel_id });
          const article = el('article', { class: 'channel-card', 'data-channel-id': ch.channel_id }, statusSlot, rotateSlot, testSlot);
          entry = { article, statusSlot, rotateSlot, testSlot };
          channelDomMap.set(ch.channel_id, entry);
          channelsListSlot.append(article);
        }
        drawChannelStatus(ch, entry);
        if (createdNew || includeForms) {
          drawChannelRotate(ch, entry);
          drawChannelTest(ch, entry);
        }
      }
      for (const [cid, entry] of Array.from(channelDomMap.entries())) {
        if (!seen.has(cid)) { entry.article.remove(); channelDomMap.delete(cid); }
      }
    }

    function renderOutboxBody() {
      outboxBodySlot.replaceChildren(
        notifError
          ? banner({ tone: 'danger', title: 'Could not load notifications', body: notifError })
          : (notifications.length === 0 ? el('p', { class: 'muted' }, 'No notification records match this filter.') : renderNotificationsTable(notifications)),
        notifCursor
          ? el('div', { class: 'actions' },
              el('button', {
                type: 'button', class: 'btn secondary', disabled: loadingMore,
                onClick: async () => {
                  if (loadingMore || !notifCursor) return;
                  loadingMore = true;
                  renderOutboxBody();
                  const next = await api.listNotifications({ state: stateFilter, kind: kindFilter, channelId: channelFilter, limit: 50, cursor: notifCursor });
                  loadingMore = false;
                  if (next.kind === 'ok') {
                    notifications.push(...next.data.notifications);
                    notifCursor = next.data.next_cursor || null;
                  }
                  if (isStillActive()) renderOutboxBody();
                }
              }, loadingMore ? 'Loading…' : 'Load older notifications')
            )
          : null
      );
    }

    async function reloadChannelsOnly() {
      const res = await api.listChannels();
      if (!isStillActive()) return;
      if (res.kind === 'ok') { channels = [...res.data.channels]; chError = null; }
      else chError = res.message || 'Could not refresh channels.';
      syncChannelCards(true);
    }

    async function pollTrackedNotification(notificationId, manual = false) {
      stopPolling();
      if (!isStillActive()) return;
      const res = await api.getNotification(notificationId);
      if (!isStillActive()) return;
      if (res.kind === 'ok') {
        trackedNotification = res.data.notification;
        const idx = notifications.findIndex(x => x.notification_id === trackedNotification.notification_id);
        if (idx >= 0) notifications[idx] = trackedNotification;
        else notifications = [trackedNotification, ...notifications];
        renderTracked();
        renderOutboxBody();
        const terminal = (
          trackedNotification.state === 'sent' || trackedNotification.state === 'dead' ||
          trackedNotification.state === 'suppressed' || (trackedNotification.state === 'unknown' && trackedNotification.retry_cancelled)
        );
        if (!terminal && !manual && pollCount < 15) {
          pollCount += 1;
          activePollTimer = window.setTimeout(() => pollTrackedNotification(notificationId, false), 800);
        }
      } else {
        channelNotice = { tone: 'warn', title: 'Could not refresh test notification status', body: res.message || 'Polling failed; use Refresh status or open the notification detail page.' };
        renderNotice();
      }
    }

    async function submitToggle(ch, targetEnabled) {
      if (busyChannelId || !isStillActive()) return;
      const key = actorKey(actor, ch.channel_id);
      const payloadJson = JSON.stringify({ enabled: Boolean(targetEnabled) });
      const existing = toggleAttempts.get(key) || null;
      let attempt = existing;
      if (!canRetryExact(existing, payloadJson, actor)) {
        attempt = createMutationAttempt({
          action: 'update_channel', actor, siteId: ch.channel_id, baseRevision: ch.revision,
          payloadJson, serializedBody: '', draftSnapshot: { enabled: Boolean(targetEnabled) }
        });
        attempt.serializedBody = buildChannelToggleBody(attempt.requestId, ch.revision, targetEnabled);
        toggleAttempts.set(key, attempt);
      }
      busyChannelId = ch.channel_id;
      channelNotice = null;
      renderNotice();
      syncChannelCards(false);

      const res = await api.updateChannel(ch.channel_id, attempt.serializedBody, Boolean(targetEnabled));
      recordAttemptResult(attempt, res);
      busyChannelId = null;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        toggleAttempts.delete(key);
        channels = channels.map(item => (item.channel_id === res.channel.channel_id ? res.channel : item));
        if (onChannelChanged) onChannelChanged();
        channelNotice = {
          tone: 'info',
          title: res.kind === 'duplicate' ? `Channel ${res.channel.label} change was already saved (rev ${res.channel.revision})` : `Channel ${res.channel.label} ${res.channel.enabled ? 'enabled' : 'disabled'} (rev ${res.channel.revision})`,
          body: 'Channel enablement reflects delivery eligibility only; it does not mean a message has been confirmed sent.'
        };
      } else if (res.kind === 'refused' && res.code === 'stale_revision') {
        toggleAttempts.delete(key);
        channelNotice = { tone: 'warn', title: 'Revision conflict on channel', body: describeConflictMessage('stale_revision', res.currentRevision) };
      } else if (res.kind === 'refused' && !attempt.unresolved) {
        toggleAttempts.delete(key);
        channelNotice = { tone: 'danger', title: res.code === 'no_changes' ? 'No channel changes to save' : 'Channel update refused', body: res.message };
      } else {
        channelNotice = { tone: 'warn', title: 'Unconfirmed channel update', body: `${res.message || 'Outcome could not be confirmed.'} The change may already have committed. Use Retry exact toggle to resend the same request_id and bytes, or reload channels.` };
      }
      if (!isStillActive()) return;
      renderNotice();
      syncChannelCards(false);
      announce(channelNotice.title);
    }

    async function submitTestSend(ch) {
      if (busyChannelId || !isStillActive()) return;
      const key = actorKey(actor, ch.channel_id);
      const payloadJson = JSON.stringify({ confirm: 'send_test', revision: ch.revision });
      const existing = testAttempts.get(key) || null;
      const retryable = canRetryExact(existing, payloadJson, actor);
      const entry = channelDomMap.get(ch.channel_id);
      if (!retryable && !testConfirmedCheck) {
        channelNotice = { tone: 'warn', title: 'Explicit confirmation required', body: 'Confirm that you want to queue a test notification to this channel before sending.' };
        renderNotice();
        return;
      }
      let attempt = existing;
      if (!retryable) {
        attempt = createMutationAttempt({
          action: 'test_channel', actor, siteId: ch.channel_id, baseRevision: ch.revision,
          payloadJson, serializedBody: '', draftSnapshot: { confirm: 'send_test' }
        });
        attempt.serializedBody = buildChannelTestBody(attempt.requestId, ch.revision);
        testAttempts.set(key, attempt);
      }
      busyChannelId = ch.channel_id;
      channelNotice = null;
      renderNotice();
      if (entry) { drawChannelStatus(ch, entry); drawChannelTest(ch, entry); }

      const res = await api.testChannel(ch.channel_id, attempt.serializedBody);
      recordAttemptResult(attempt, res);
      busyChannelId = null;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        testAttempts.delete(key);
        openTestChannelId = null;
        testConfirmedCheck = false;
        trackedNotification = res.notification;
        pollCount = 0;
        const idx = notifications.findIndex(x => x.notification_id === trackedNotification.notification_id);
        if (idx >= 0) notifications[idx] = trackedNotification;
        else notifications = [trackedNotification, ...notifications];
        channelNotice = {
          tone: 'info',
          title: res.kind === 'duplicate' ? 'Test notification was already queued' : 'Test notification queued (202 · pending)',
          body: 'HTTP 202 means the test notification was queued in the outbox — NOT yet confirmed delivered. Polling the canonical notification record below for the real outcome.'
        };
      } else if (res.kind === 'refused' && !attempt.unresolved) {
        testAttempts.delete(key);
        channelNotice = { tone: res.code === 'stale_revision' ? 'warn' : 'danger', title: res.code === 'channel_disabled' ? 'Channel is disabled' : 'Test notification refused', body: res.code === 'stale_revision' ? describeConflictMessage('stale_revision', res.currentRevision) : res.message };
      } else {
        channelNotice = { tone: 'warn', title: 'Unconfirmed test notification request', body: `${res.message || 'Response could not be confirmed.'} The test notification may already have been queued. Retry the exact request (same request_id and raw bytes) or inspect the outbox below.` };
      }
      if (!isStillActive()) return;
      renderNotice();
      renderTracked();
      renderOutboxBody();
      if (entry) { drawChannelStatus(ch, entry); drawChannelTest(ch, entry); }
      announce(channelNotice.title);
      if (res.kind === 'saved' || res.kind === 'duplicate') {
        activePollTimer = window.setTimeout(() => pollTrackedNotification(res.notification.notification_id, false), 500);
      }
    }

    function buildFilterHref(nextState, nextKind) {
      const q = new URLSearchParams();
      if (nextState) q.set('state', nextState);
      if (nextKind) q.set('kind', nextKind);
      if (channelFilter) q.set('channel', channelFilter);
      const qs = q.toString();
      return qs ? `#/notifications?${qs}` : '#/notifications';
    }

    const stateSelect = el('select', { id: 'notif-state-filter', onChange: ev => { window.location.hash = buildFilterHref(ev.target.value, kindFilter); } },
      el('option', { value: '', selected: stateFilter === '' }, 'All states'),
      ...Array.from(NOTIFICATION_STATES).map(st => el('option', { value: st, selected: stateFilter === st }, st))
    );
    const kindSelect = el('select', { id: 'notif-kind-filter', onChange: ev => { window.location.hash = buildFilterHref(stateFilter, ev.target.value); } },
      el('option', { value: '', selected: kindFilter === '' }, 'All kinds'),
      el('option', { value: 'incident', selected: kindFilter === 'incident' }, 'incident'),
      el('option', { value: 'test', selected: kindFilter === 'test' }, 'test')
    );

    const channelsSection = el('section', { class: 'card stack-tight', 'aria-labelledby': 'channels-h' },
      el('div', { class: 'page-header' },
        el('div', {}, channelsHeading, el('p', { class: 'muted small' }, 'Add or rotate Telegram channels below (or via the host CLI). Bot tokens and full chat IDs are write-only and never returned to the browser; saving sends no message.')),
        el('div', { class: 'actions' },
          el('button', { type: 'button', id: 'open-add-channel-btn', class: 'btn primary', onClick: () => addCtrl.open(actor, renderAddForm) }, 'Add Telegram channel'),
          el('button', { type: 'button', class: 'btn secondary', onClick: () => reloadChannelsOnly() }, 'Reload channels')
        )
      ),
      addFormSlot, channelsErrSlot, channelsListSlot
    );

    const outboxSection = el('section', { class: 'card stack-tight', 'aria-labelledby': 'outbox-h' },
      el('div', { class: 'page-header' },
        el('div', {}, el('h2', { id: 'outbox-h' }, 'Notification delivery outbox'), el('p', { class: 'muted small' }, 'Newest first. Distinguishes queued (pending), in-flight (sending), confirmed (sent), retrying, unknown (may have sent), dead, and suppressed.')),
        el('div', { class: 'filter-row' },
          el('div', { class: 'field' }, el('label', { for: 'notif-state-filter' }, 'State'), stateSelect),
          el('div', { class: 'field' }, el('label', { for: 'notif-kind-filter' }, 'Kind'), kindSelect)
        )
      ),
      outboxBodySlot
    );

    const rtRaw = rtRes.kind === 'ok' ? rtRes.data : null;
    renderNotice();
    renderDeliveryBanner(rtRaw ? projectRuntime(rtRaw) : null);
    resetExpiry(rtRaw);
    renderTracked();
    renderAddForm();
    syncChannelCards(true);
    renderOutboxBody();

    screen.replaceChildren(
      el('div', { class: 'page-header' },
        el('div', {}, el('h1', { id: 'page-title' }, 'Notifications & Channels'), el('p', { class: 'muted' }, 'Telegram channel setup, credential rotation, explicit test queueing, and durable outbox outcomes.')),
        el('div', { class: 'actions' }, el('a', { class: 'btn secondary', href: '#/incidents' }, 'Incidents'))
      ),
      noticeSlot, deliveryBannerSlot, trackedSlot, channelsSection, outboxSection
    );
    announce(`Loaded ${channels.length} channels and ${notifications.length} notifications.`);

    const initErr = (rtRes.kind !== 'ok' || chRes.kind !== 'ok' || notifRes.kind !== 'ok')
      ? (rtRes.message || chRes.message || notifRes.message || 'status unavailable')
      : null;

    return {
      initialError: initErr,
      async refreshInPlace(pollSignal) {
        const calls = [
          api.getRuntime(pollSignal),
          api.listChannels(pollSignal),
          api.listNotifications({ state: stateFilter, kind: kindFilter, channelId: channelFilter, limit: Math.min(200, Math.max(50, notifications.length || 50)) }, pollSignal)
        ];
        if (trackedNotification) calls.push(api.getNotification(trackedNotification.notification_id, pollSignal));
        const [rRes, cRes, nRes, tRes] = await Promise.all(calls);
        if (!isStillActive() || (pollSignal && pollSignal.aborted)) return { ok: true };

        currentRtRes = rRes;
        const nextRtRaw = rRes.kind === 'ok' ? rRes.data : null;
        renderDeliveryBanner(nextRtRaw ? projectRuntime(nextRtRaw) : null);
        resetExpiry(nextRtRaw);

        if (cRes.kind === 'ok') { channels = [...cRes.data.channels]; chError = null; }
        else chError = cRes.message || 'Could not refresh channels.';
        syncChannelCards(false); // Strictly preserves open Add / Rotate / Test forms & focus!

        if (nRes.kind === 'ok') {
          notifications = [...nRes.data.notifications];
          notifCursor = nRes.data.next_cursor || null;
          notifError = null;
        } else if (notifications.length === 0) {
          notifError = nRes.message || 'Could not refresh notifications.';
        }
        if (tRes && tRes.kind === 'ok') { trackedNotification = tRes.data.notification; renderTracked(); }
        renderOutboxBody();

        const failed = rRes.kind !== 'ok' || cRes.kind !== 'ok' || nRes.kind !== 'ok';
        return { ok: !failed, error: failed ? (rRes.message || cRes.message || nRes.message || 'refresh failed') : null };
      }
    };
  }

  async function renderDetail({ screen, notificationId, signal }) {
    stopPolling();
    return renderNotificationDetailView({ screen, api, notificationId, announce, signal });
  }

  return { renderList, renderDetail, stopPolling, clearSecrets };
}
