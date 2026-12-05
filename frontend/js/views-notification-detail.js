// Notification status badges, state explanations, outbox table/section,
// tracked test-poll card, and detail view (#/notifications/<uuid>).

import { banner, chip, el, fmtTime, kvList } from './dom.js';
import { notificationHref, siteHref } from './router.js';
import { NOTIFICATION_STATES } from './validators.js';

export function notificationStateChip(n) {
  if (!n) return chip('Unknown', 'warn');
  if (n.state === 'pending') return chip('Queued (pending)', 'inactive');
  if (n.state === 'sending') return chip('Sending (in-flight)', 'info');
  if (n.state === 'sent') return chip('Confirmed sent', 'ok');
  if (n.state === 'retrying') return chip('Retrying', 'warn');
  if (n.state === 'unknown') return chip('Unknown (may have been transmitted)', 'warn');
  if (n.state === 'dead') return chip('Refused / exhausted (dead)', 'danger');
  if (n.state === 'suppressed') return chip('Suppressed (never handed off)', 'inactive');
  return chip('Unknown', 'warn');
}

export function notificationStateExplanation(n) {
  if (n.state === 'pending') return 'Queued in the outbox and not yet handed off to the provider. This is NOT a confirmed delivery.';
  if (n.state === 'sending') return 'Claimed by the delivery worker (in-flight). The attempt may already be transmitted; a site stop cannot recall an in-flight message.';
  if (n.state === 'sent') return 'Confirmed by the provider with a valid response matching the bound destination.';
  if (n.state === 'retrying') return 'Previous attempt did not reach the provider or was rate-limited. Retrying with per-channel backoff (up to 6 attempts in 24h).';
  if (n.state === 'unknown') {
    return n.retry_cancelled
      ? 'Outcome unknown: the request may have been transmitted without valid confirmation. Further retry was cancelled (site stopped), but the original message may still have been delivered.'
      : 'Outcome unknown: the request may have been transmitted without valid confirmation. Never treated as "not sent"; at most one possible-duplicate retry may run.';
  }
  if (n.state === 'dead') return 'Delivery stopped after a definitive provider refusal or exhausted retries. Check channel attention status if credentials/destination were refused.';
  if (n.state === 'suppressed') return 'Cancelled before handoff to the provider (site stopped).';
  return 'Delivery state could not be determined.';
}

export function renderTrackedTestBox(trackedNotification, onRefresh) {
  if (!trackedNotification) return null;
  return el('section', { class: 'poll-box', id: 'test-poll-box', role: 'status' },
    el('div', { class: 'page-header' },
      el('div', {},
        el('strong', {}, 'Latest test notification record'),
        el('div', { class: 'chip-row' },
          notificationStateChip(trackedNotification),
          trackedNotification.last_code ? chip(`Code: ${trackedNotification.last_code}`, 'inactive') : null,
          trackedNotification.possible_duplicate ? chip('Possible duplicate', 'warn') : null,
          trackedNotification.retry_cancelled ? chip('Retry cancelled', 'inactive') : null
        )
      ),
      el('div', { class: 'actions' },
        el('button', {
          type: 'button',
          class: 'btn secondary',
          id: 'refresh-test-status-btn',
          onClick: onRefresh
        }, 'Refresh status'),
        el('a', { class: 'btn secondary', href: notificationHref(trackedNotification.notification_id) }, 'Open detail')
      )
    ),
    el('p', { class: 'small' }, notificationStateExplanation(trackedNotification)),
    el('p', { class: 'mono small muted' }, `Notification ID: ${trackedNotification.notification_id} · Destination: ${trackedNotification.destination_masked} · Attempts: ${trackedNotification.attempts}`)
  );
}

export function renderNotificationsTable(notifications) {
  return el('div', { class: 'table-wrap' },
    el('table', {},
      el('caption', { class: 'sr-only' }, 'Notification delivery records'),
      el('thead', {}, el('tr', {},
        el('th', { scope: 'col' }, 'Created'),
        el('th', { scope: 'col' }, 'Kind / Event'),
        el('th', { scope: 'col' }, 'Destination'),
        el('th', { scope: 'col' }, 'Delivery state'),
        el('th', { scope: 'col' }, 'Attempts / Code'),
        el('th', { scope: 'col' }, 'Inspect')
      )),
      el('tbody', {}, ...notifications.map(n => el('tr', {},
        el('td', { class: 'tabular small' }, fmtTime(n.created_at)),
        el('td', {}, `${n.kind} · ${n.event}`),
        el('td', { class: 'mono small' }, n.destination_masked),
        el('td', {},
          el('div', { class: 'chip-row' },
            notificationStateChip(n),
            n.possible_duplicate ? chip('Possible duplicate', 'warn') : null,
            n.retry_cancelled ? chip('Retry cancelled', 'inactive') : null
          )
        ),
        el('td', { class: 'tabular small' }, `${n.attempts} · `, el('code', { class: 'mono' }, n.last_code || '—')),
        el('td', {}, el('a', { class: 'btn secondary', href: notificationHref(n.notification_id) }, 'Detail'))
      )))
    )
  );
}

export function renderOutboxSection({ notifications, notifError, notifCursor, loadingMore, stateFilter, kindFilter, onFilterChange, onLoadMore }) {
  const stateSelect = el('select', {
    id: 'notif-state-filter',
    onChange: ev => onFilterChange(ev.target.value, kindFilter)
  },
    el('option', { value: '', selected: stateFilter === '' }, 'All states'),
    ...Array.from(NOTIFICATION_STATES).map(st => el('option', { value: st, selected: stateFilter === st }, st))
  );

  const kindSelect = el('select', {
    id: 'notif-kind-filter',
    onChange: ev => onFilterChange(stateFilter, ev.target.value)
  },
    el('option', { value: '', selected: kindFilter === '' }, 'All kinds'),
    el('option', { value: 'incident', selected: kindFilter === 'incident' }, 'incident'),
    el('option', { value: 'test', selected: kindFilter === 'test' }, 'test')
  );

  return el('section', { class: 'card stack-tight', 'aria-labelledby': 'outbox-h' },
    el('div', { class: 'page-header' },
      el('div', {},
        el('h2', { id: 'outbox-h' }, 'Notification delivery outbox'),
        el('p', { class: 'muted small' }, 'Newest first. Distinguishes queued (pending), in-flight (sending), confirmed (sent), retrying, unknown (may have sent), dead, and suppressed.')
      ),
      el('div', { class: 'filter-row' },
        el('div', { class: 'field' }, el('label', { for: 'notif-state-filter' }, 'State'), stateSelect),
        el('div', { class: 'field' }, el('label', { for: 'notif-kind-filter' }, 'Kind'), kindSelect)
      )
    ),
    notifError
      ? banner({ tone: 'danger', title: 'Could not load notifications', body: notifError })
      : (notifications.length === 0
          ? el('p', { class: 'muted' }, 'No notification records match this filter.')
          : renderNotificationsTable(notifications)),
    notifCursor
      ? el('div', { class: 'actions' },
          el('button', { type: 'button', class: 'btn secondary', disabled: loadingMore, onClick: onLoadMore },
            loadingMore ? 'Loading…' : 'Load older notifications')
        )
      : null
  );
}

export async function renderNotificationDetailView({ screen, api, notificationId, announce, signal }) {
  const res = await api.getNotification(notificationId, signal);
  if (signal && signal.aborted) return null;
  if (res.kind !== 'ok') {
    screen.replaceChildren(
      el('p', {}, el('a', { href: '#/notifications' }, '← Back to Notifications')),
      el('h1', { id: 'page-title' }, 'Notification unavailable'),
      banner({ tone: 'danger', title: res.code === 'notification_not_found' ? 'Notification not found' : 'Could not load notification', body: res.message })
    );
    announce('Failed to load notification detail.');
    return { initialFailed: true, retryable: res.status !== 404, error: res.message || 'Could not load notification' };
  }

  const detailSlot = el('div', { id: 'notif-detail-slot', class: 'stack' });

  function drawDetail(n, errBanner = null) {
    detailSlot.replaceChildren(
      errBanner || '',
      el('div', { class: 'page-header' },
        el('div', {},
          el('h1', { id: 'page-title' }, `Notification · ${n.kind} (${n.event})`),
          el('div', { class: 'chip-row' },
            notificationStateChip(n),
            n.possible_duplicate ? chip('Possible duplicate', 'warn') : null,
            n.retry_cancelled ? chip('Retry cancelled', 'inactive') : null
          )
        ),
        el('div', { class: 'actions' },
          el('button', { type: 'button', class: 'btn secondary', onClick: () => refreshDetail() }, 'Refresh status'),
          n.site_id ? el('a', { class: 'btn secondary', href: siteHref(n.site_id, 'checks') }, 'View site checks') : null
        )
      ),
      banner({
        tone: n.state === 'sent' ? 'ok' : (n.state === 'dead' ? 'danger' : (n.state === 'unknown' || n.state === 'retrying' ? 'warn' : 'info')),
        role: 'status',
        title: `Current state: ${n.state}`,
        body: notificationStateExplanation(n)
      }),
      el('section', { class: 'card' },
        el('h2', {}, 'Delivery record'),
        kvList([
          ['Notification UUID', el('code', { class: 'mono' }, n.notification_id)],
          ['Channel UUID', el('code', { class: 'mono' }, n.channel_id)],
          ['Masked destination', el('code', { class: 'mono' }, n.destination_masked)],
          ['Kind / Event', `${n.kind} / ${n.event}`],
          ['Incident UUID', n.incident_id ? el('code', { class: 'mono' }, n.incident_id) : '— (test notification)'],
          ['Site UUID', n.site_id ? el('a', { href: siteHref(n.site_id) }, n.site_id) : '—'],
          ['Attempts', String(n.attempts)],
          ['Last code', el('code', { class: 'mono' }, n.last_code || '—')],
          ['Possible duplicate', n.possible_duplicate ? 'Yes (retried after unknown outcome)' : 'No'],
          ['Retry cancelled', n.retry_cancelled ? 'Yes (cancelled by stop)' : 'No'],
          ['Created', fmtTime(n.created_at)],
          ['Handed off', fmtTime(n.handed_off_at)],
          ['Finished', fmtTime(n.finished_at)]
        ])
      )
    );
  }

  let latest = res.data.notification;
  async function refreshDetail(pollSignal) {
    const next = await api.getNotification(notificationId, pollSignal);
    if ((signal && signal.aborted) || (pollSignal && pollSignal.aborted)) return { ok: true };
    if (next.kind === 'ok') {
      latest = next.data.notification;
      drawDetail(latest);
      return { ok: true };
    }
    drawDetail(latest, banner({ tone: 'warn', title: 'Could not refresh notification status', body: next.message || 'Status refresh failed; showing last loaded record.' }));
    return { ok: false, error: next.message || 'refresh failed' };
  }

  drawDetail(latest);
  screen.replaceChildren(
    el('p', {}, el('a', { href: '#/notifications' }, '← Back to Notifications')),
    detailSlot
  );
  announce(`Loaded notification ${latest.notification_id}: state ${latest.state}.`);
  return { refreshInPlace: refreshDetail };
}
