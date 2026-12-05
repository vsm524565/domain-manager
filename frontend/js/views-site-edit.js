// Edit site checks & schedules (#/sites/<uuid>/edit).
// Actor-scoped sessions prevent cross-account leakage while preserving same-actor
// uncertain retry recovery. Late responses are guarded by session epoch & route.

import { CHECK_META, CHECK_ORDER, cloneChecks } from './api-client.js';
import { banner, chip, el } from './dom.js';
import {
  attemptBelongsToActor, canRetryExact, createMutationAttempt, describeConflictMessage,
  describeDivergedBanner, describeUncertainBanner, isDraftDiverged, recordAttemptResult
} from './retry-state.js';
import { siteHref } from './router.js';

export function createSiteEditController({ api, getSessionContext, isViewActive, onUpdated, announce }) {
  const sessions = new Map();

  function getSession(actor, siteId) {
    const key = `${actor}\0${siteId}`;
    if (!sessions.has(key)) {
      sessions.set(key, {
        actor,
        siteId,
        loaded: null,
        draft: null,
        attempt: null,
        saving: false,
        topError: null,
        conflictRev: null,
        fieldErrors: {},
        previews: {}
      });
    }
    return sessions.get(key);
  }

  function payloadJson(d) {
    return JSON.stringify({ timezone: d.timezone.trim(), checks: cloneChecks(d.checks) });
  }

  function buildRawBody(requestId, expectedRevision, d) {
    return JSON.stringify({
      request_id: requestId,
      expected_revision: expectedRevision,
      timezone: d.timezone.trim(),
      checks: cloneChecks(d.checks)
    });
  }

  async function loadFresh(s, signal) {
    const res = await api.getSite(s.siteId, signal);
    if (res.kind !== 'ok') {
      s.loaded = null;
      s.topError = res.message || 'Could not load site.';
      return false;
    }
    s.loaded = res.data.site;
    s.draft = { timezone: s.loaded.timezone, checks: cloneChecks(s.loaded.checks) };
    s.conflictRev = null;
    s.fieldErrors = {};
    s.topError = null;
    s.previews = {};
    return true;
  }

  function onDraftEdit(screen, s, ev, mutate) {
    const wasDiverged = isDraftDiverged(s.attempt, payloadJson(s.draft), s.actor);
    mutate();
    const nowDiverged = isDraftDiverged(s.attempt, payloadJson(s.draft), s.actor);
    if (attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved && wasDiverged !== nowDiverged) {
      const id = ev.target.id;
      const pos = ev.target.selectionStart;
      draw(screen, s);
      const next = screen.querySelector(`#${id}`);
      if (next) {
        next.focus();
        if (typeof pos === 'number' && next.setSelectionRange) next.setSelectionRange(pos, pos);
      }
    }
  }

  function draw(screen, s) {
    if (!s.loaded || !s.draft) {
      screen.replaceChildren(
        el('p', {}, el('a', { href: '#/sites' }, '← Back to Sites')),
        el('h1', { id: 'page-title' }, 'Edit schedules'),
        banner({ tone: 'danger', title: 'Could not load site', body: s.topError || 'Site unavailable.' })
      );
      return;
    }

    const site = s.loaded;
    const currentJson = payloadJson(s.draft);
    const unresolved = Boolean(attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved);
    const diverged = isDraftDiverged(s.attempt, currentJson, s.actor);
    const retryable = canRetryExact(s.attempt, currentJson, s.actor);
    const alerts = el('div', { class: 'stack' });

    if (unresolved && diverged) {
      const msg = describeDivergedBanner(s.attempt, 'schedule update');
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
              s.draft = {
                timezone: s.attempt.draftSnapshot.timezone,
                checks: cloneChecks(s.attempt.draftSnapshot.checks)
              };
              s.topError = null;
              s.fieldErrors = {};
              draw(screen, s);
              announce('Restored unconfirmed schedule draft. Retry sends the exact original request.');
            }
          }, 'Restore original draft'),
          el('button', {
            type: 'button',
            class: 'btn danger',
            disabled: s.saving,
            onClick: async () => {
              if (!window.confirm('Abandon the preserved retry binding? The earlier schedule update may already have saved; reloading latest server state.')) return;
              s.attempt = null;
              await loadFresh(s);
              if (isViewActive('site_edit', site.site_id)) draw(screen, s);
              announce('Abandoned retry binding and reloaded latest saved schedules.');
            }
          }, 'Abandon retry binding')
        ]
      }));
    } else if (unresolved) {
      const msg = describeUncertainBanner(s.attempt, 'schedule update');
      alerts.append(banner({
        tone: 'warn',
        title: msg.title,
        body: [msg.body, s.topError ? `Last response: ${s.topError}` : null].filter(Boolean),
        actions: [el('a', { class: 'btn secondary', href: siteHref(site.site_id) }, 'Check site details')]
      }));
    } else if (s.conflictRev !== null) {
      alerts.append(banner({
        tone: 'danger',
        title: 'Revision conflict (stale revision)',
        body: s.topError || describeConflictMessage('stale_revision', s.conflictRev),
        actions: [
          el('button', {
            type: 'button',
            class: 'btn primary',
            disabled: s.saving,
            onClick: async () => {
              s.attempt = null;
              await loadFresh(s);
              if (isViewActive('site_edit', site.site_id)) draw(screen, s);
              announce('Reloaded latest site revision.');
            }
          }, 'Reload latest revision')
        ]
      }));
    } else if (s.topError) {
      alerts.append(banner({ tone: 'danger', title: 'Schedule update not saved', body: s.topError }));
    }

    async function previewCheck(name) {
      const snapCtx = getSessionContext();
      s.previews[name] = { loading: true, runs: null, noRun: false, err: null };
      draw(screen, s);
      const res = await api.previewSchedule(s.draft.timezone.trim(), s.draft.checks[name].schedule, 3);
      s.previews[name] = res.kind === 'ok'
        ? { loading: false, runs: res.data.next_runs || [], noRun: Boolean(res.data.no_run_within_window), err: null }
        : { loading: false, runs: null, noRun: false, err: res.message };
      const nowCtx = getSessionContext();
      if (nowCtx.epoch === snapCtx.epoch && nowCtx.actor === snapCtx.actor && isViewActive('site_edit', site.site_id)) {
        draw(screen, s);
      }
    }

    async function submit(ev) {
      ev.preventDefault();
      const snapCtx = getSessionContext();
      if (!snapCtx.actor || snapCtx.actor !== s.actor || s.saving) return;
      const submitJson = payloadJson(s.draft);
      if (attemptBelongsToActor(s.attempt, s.actor) && s.attempt.unresolved && isDraftDiverged(s.attempt, submitJson, s.actor)) {
        return;
      }

      let activeAttempt = s.attempt;
      if (!canRetryExact(s.attempt, submitJson, s.actor)) {
        const snapshot = { timezone: s.draft.timezone, checks: cloneChecks(s.draft.checks) };
        activeAttempt = createMutationAttempt({
          action: 'update_schedules',
          actor: s.actor,
          siteId: site.site_id,
          baseRevision: site.revision,
          payloadJson: submitJson,
          serializedBody: '',
          draftSnapshot: snapshot
        });
        activeAttempt.serializedBody = buildRawBody(activeAttempt.requestId, site.revision, snapshot);
        s.attempt = activeAttempt;
      }

      s.saving = true;
      s.topError = null;
      s.conflictRev = null;
      s.fieldErrors = {};
      draw(screen, s);

      const res = await api.updateSchedules(site.site_id, activeAttempt.serializedBody, site.hostname);
      recordAttemptResult(activeAttempt, res);
      s.saving = false;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        s.loaded = res.site;
        s.draft = { timezone: res.site.timezone, checks: cloneChecks(res.site.checks) };
        s.attempt = null;
      } else {
        if (res.kind === 'refused' && res.code === 'stale_revision') {
          s.conflictRev = res.currentRevision ?? site.revision;
          s.topError = describeConflictMessage('stale_revision', res.currentRevision);
        } else if (res.kind === 'refused' && res.code === 'request_reused') {
          s.topError = describeConflictMessage('request_reused', null);
        } else if (res.kind === 'refused' && res.code === 'no_changes') {
          s.topError = 'No changes to save: the draft matches the saved schedules and timezone.';
        } else {
          s.topError = res.message || 'Schedule update could not be confirmed.';
        }
        s.fieldErrors = res.fields || {};
      }

      // Guard late response: never mutate UI/navigation if session changed or route changed.
      const nowCtx = getSessionContext();
      if (nowCtx.epoch !== snapCtx.epoch || nowCtx.actor !== snapCtx.actor) return;
      if (!isViewActive('site_edit', site.site_id)) return;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        onUpdated(res.site, res.kind === 'duplicate');
        return;
      }
      draw(screen, s);
      announce(s.topError);
    }

    const tzErrs = s.fieldErrors.timezone || [];
    const checkRows = CHECK_ORDER.map(name => {
      const meta = CHECK_META[name];
      const chk = s.draft.checks[name];
      const errs = s.fieldErrors[`checks.${name}`] || s.fieldErrors[`checks.${name}.schedule`] || [];
      const pv = s.previews[name];
      return el('div', { class: 'check-row' },
        el('label', { class: 'checkbox-label' },
          el('input', {
            type: 'checkbox',
            checked: meta.requiredEnabled ? true : chk.enabled,
            disabled: meta.requiredEnabled || s.saving,
            onChange: ev => { chk.enabled = ev.target.checked; draw(screen, s); }
          }),
          meta.label,
          meta.requiredEnabled ? el('span', { class: 'muted small' }, '(always enabled)') : null
        ),
        el('div', { class: 'field' },
          el('label', { for: `edit-sched-${name}`, class: 'sr-only' }, `${meta.label} cron schedule`),
          el('input', {
            id: `edit-sched-${name}`,
            type: 'text',
            class: 'mono',
            value: chk.schedule,
            disabled: s.saving,
            'aria-invalid': errs.length ? 'true' : null,
            onInput: ev => onDraftEdit(screen, s, ev, () => { chk.schedule = ev.target.value; })
          }),
          errs.length ? el('ul', { class: 'field-error' }, ...errs.map(m => el('li', {}, m))) : null
        ),
        el('div', { class: 'stack-tight' },
          el('button', {
            type: 'button',
            class: 'btn secondary',
            disabled: s.saving || (pv && pv.loading),
            onClick: () => previewCheck(name)
          }, pv && pv.loading ? 'Previewing…' : 'Preview'),
          pv && pv.err ? el('span', { class: 'field-error' }, pv.err) : null,
          pv && pv.runs ? el('span', { class: 'muted small tabular' }, pv.noRun ? 'No run within 8-year preview window' : (pv.runs.join(' · ') || 'No runs')) : null
        )
      );
    });

    const form = el('form', { class: 'card stack', onSubmit: submit },
      el('div', { class: 'two-col' },
        el('div', { class: 'field' },
          el('label', { for: 'edit-hostname' }, 'Hostname (immutable in P1)'),
          el('input', { id: 'edit-hostname', type: 'text', value: site.hostname, disabled: true }),
          el('span', { class: 'field-hint mono' }, `site_id: ${site.site_id}`)
        ),
        el('div', { class: 'field' },
          el('label', { for: 'edit-timezone' }, 'IANA Timezone'),
          el('input', {
            id: 'edit-timezone',
            type: 'text',
            required: true,
            value: s.draft.timezone,
            disabled: s.saving,
            'aria-invalid': tzErrs.length ? 'true' : null,
            onInput: ev => onDraftEdit(screen, s, ev, () => { s.draft.timezone = ev.target.value; })
          }),
          tzErrs.length ? el('ul', { class: 'field-error' }, ...tzErrs.map(m => el('li', {}, m))) : null
        )
      ),
      el('div', {},
        el('h2', {}, 'Checks & schedules'),
        el('p', { class: 'muted small' }, 'Disabling a check preserves its typed schedule. HTTPS must stay enabled. Preview does not save changes.'),
        ...checkRows
      ),
      el('div', { class: 'actions' },
        el('button', {
          type: 'submit',
          class: 'btn primary',
          disabled: s.saving || (unresolved && diverged)
        }, s.saving ? 'Saving…' : (retryable ? 'Retry exact save request' : 'Save schedules')),
        el('a', { class: 'btn secondary', href: siteHref(site.site_id) }, 'Cancel')
      )
    );

    screen.replaceChildren(
      el('p', {}, el('a', { href: siteHref(site.site_id) }, `← Back to ${site.hostname}`)),
      el('div', { class: 'page-header' },
        el('div', {},
          el('h1', { id: 'page-title' }, `Edit schedules · ${site.hostname}`),
          el('div', { class: 'chip-row' },
            chip(site.state === 'stopped' ? 'Stopped (editable)' : 'Active (inventory)', site.state === 'stopped' ? 'inactive' : 'info'),
            chip(`Base revision ${site.revision}`, 'inactive')
          )
        )
      ),
      alerts,
      form
    );
  }

  async function render(screen, siteId, signal) {
    const ctx = getSessionContext();
    if (!ctx.actor) return;
    const s = getSession(ctx.actor, siteId);
    if (!s.loaded || !(attemptBelongsToActor(s.attempt, ctx.actor) && s.attempt.unresolved)) {
      await loadFresh(s, signal);
    }
    const nowCtx = getSessionContext();
    if (nowCtx.epoch !== ctx.epoch || nowCtx.actor !== ctx.actor || !isViewActive('site_edit', siteId)) return;
    draw(screen, s);
  }

  return { render };
}
