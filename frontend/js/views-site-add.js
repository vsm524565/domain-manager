// Add monitored site view (#/sites/add).
// Actor-scoped sessions prevent cross-account draft/retry leakage while preserving
// same-actor uncertain retry recovery. Guards late responses by session epoch & route.

import { CHECK_META, CHECK_ORDER, cloneChecks, defaultChecks } from './api-client.js';
import { banner, el } from './dom.js';
import {
  attemptBelongsToActor, canRetryExact, createMutationAttempt,
  describeDivergedBanner, describeUncertainBanner, isDraftDiverged, recordAttemptResult
} from './retry-state.js';

export function createSiteAddController({ api, getSessionContext, isViewActive, onCreated, announce }) {
  const byActor = new Map();

  function getActorState(actor) {
    if (!byActor.has(actor)) {
      byActor.set(actor, {
        draft: { hostname: '', timezone: 'UTC', checks: defaultChecks() },
        attempt: null,
        saving: false,
        fieldErrors: {},
        topError: null,
        previews: {}
      });
    }
    return byActor.get(actor);
  }

  function canonicalPayload(d) {
    return JSON.stringify({
      hostname: d.hostname.trim(),
      timezone: d.timezone.trim() || 'UTC',
      checks: cloneChecks(d.checks)
    });
  }

  function buildRawBody(requestId, d) {
    return JSON.stringify({
      request_id: requestId,
      hostname: d.hostname.trim(),
      timezone: d.timezone.trim() || 'UTC',
      checks: cloneChecks(d.checks)
    });
  }

  function redrawKeepingFocus(screen, inputId, pos) {
    render(screen);
    const next = screen.querySelector(`#${inputId}`);
    if (next) {
      next.focus();
      if (typeof pos === 'number' && next.setSelectionRange) next.setSelectionRange(pos, pos);
    }
  }

  function onFieldEdit(screen, actor, st, ev, mutate) {
    const wasDiverged = isDraftDiverged(st.attempt, canonicalPayload(st.draft), actor);
    mutate();
    const nowDiverged = isDraftDiverged(st.attempt, canonicalPayload(st.draft), actor);
    if (attemptBelongsToActor(st.attempt, actor) && st.attempt.unresolved && wasDiverged !== nowDiverged) {
      redrawKeepingFocus(screen, ev.target.id, ev.target.selectionStart);
    }
  }

  function render(screen) {
    const ctx = getSessionContext();
    if (!ctx.actor) return;
    const actor = ctx.actor;
    const st = getActorState(actor);
    const payloadJson = canonicalPayload(st.draft);
    const unresolved = Boolean(attemptBelongsToActor(st.attempt, actor) && st.attempt.unresolved);
    const diverged = isDraftDiverged(st.attempt, payloadJson, actor);
    const retryable = canRetryExact(st.attempt, payloadJson, actor);

    const statusSlot = el('div', { class: 'stack' });
    if (unresolved && diverged) {
      const msg = describeDivergedBanner(st.attempt, 'site creation');
      statusSlot.append(banner({
        tone: 'warn',
        title: msg.title,
        body: msg.body,
        actions: [
          el('button', {
            type: 'button',
            class: 'btn primary',
            disabled: st.saving,
            onClick: () => {
              st.draft = {
                hostname: st.attempt.draftSnapshot.hostname,
                timezone: st.attempt.draftSnapshot.timezone,
                checks: cloneChecks(st.attempt.draftSnapshot.checks)
              };
              st.topError = null;
              st.fieldErrors = {};
              render(screen);
              announce('Restored original unconfirmed site draft.');
            }
          }, 'Restore original draft'),
          el('button', {
            type: 'button',
            class: 'btn danger',
            disabled: st.saving,
            onClick: () => {
              if (!window.confirm('Abandon the preserved retry request? The earlier create may already have committed; check Sites before creating again.')) return;
              st.attempt = null;
              st.topError = null;
              render(screen);
              announce('Abandoned preserved retry binding.');
            }
          }, 'Abandon retry binding')
        ]
      }));
    } else if (unresolved) {
      const msg = describeUncertainBanner(st.attempt, 'site creation');
      statusSlot.append(banner({
        tone: 'warn',
        title: msg.title,
        body: [msg.body, st.topError ? `Last response: ${st.topError}` : null].filter(Boolean),
        actions: [el('a', { class: 'btn secondary', href: '#/sites' }, 'Check Sites')]
      }));
    } else if (st.topError) {
      statusSlot.append(banner({ tone: 'danger', title: 'Could not create site', body: st.topError }));
    }

    async function runPreview(name) {
      const snapCtx = getSessionContext();
      st.previews[name] = { loading: true, runs: null, noRun: false, err: null };
      render(screen);
      const res = await api.previewSchedule(st.draft.timezone.trim() || 'UTC', st.draft.checks[name].schedule, 3);
      st.previews[name] = res.kind === 'ok'
        ? { loading: false, runs: res.data.next_runs || [], noRun: Boolean(res.data.no_run_within_window), err: null }
        : { loading: false, runs: null, noRun: false, err: res.message };
      const nowCtx = getSessionContext();
      if (nowCtx.epoch === snapCtx.epoch && nowCtx.actor === snapCtx.actor && isViewActive('site_add')) {
        render(screen);
      }
    }

    async function submit(ev) {
      ev.preventDefault();
      const snapCtx = getSessionContext();
      if (!snapCtx.actor || st.saving) return;
      const submitJson = canonicalPayload(st.draft);
      if (attemptBelongsToActor(st.attempt, snapCtx.actor) && st.attempt.unresolved && isDraftDiverged(st.attempt, submitJson, snapCtx.actor)) {
        return;
      }

      let activeAttempt = st.attempt;
      if (!canRetryExact(st.attempt, submitJson, snapCtx.actor)) {
        const snapshot = { hostname: st.draft.hostname, timezone: st.draft.timezone, checks: cloneChecks(st.draft.checks) };
        activeAttempt = createMutationAttempt({
          action: 'create_site',
          actor: snapCtx.actor,
          baseRevision: null,
          payloadJson: submitJson,
          serializedBody: '',
          draftSnapshot: snapshot
        });
        activeAttempt.serializedBody = buildRawBody(activeAttempt.requestId, snapshot);
        st.attempt = activeAttempt;
      }

      st.saving = true;
      st.topError = null;
      st.fieldErrors = {};
      render(screen);

      const res = await api.createSite(activeAttempt.serializedBody);
      recordAttemptResult(activeAttempt, res);
      st.saving = false;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        st.attempt = null;
        st.draft = { hostname: '', timezone: 'UTC', checks: defaultChecks() };
      } else {
        st.topError = res.message || 'The create request could not be confirmed.';
        st.fieldErrors = res.fields || {};
      }

      // Guard late response: never mutate UI/navigation if session changed or view left.
      const nowCtx = getSessionContext();
      if (nowCtx.epoch !== snapCtx.epoch || nowCtx.actor !== snapCtx.actor) return;
      if (!isViewActive('site_add')) return;

      if (res.kind === 'saved' || res.kind === 'duplicate') {
        onCreated(res.site, res.kind === 'duplicate');
        return;
      }
      render(screen);
      announce(st.topError);
    }

    const hostErrs = st.fieldErrors.hostname || [];
    const tzErrs = st.fieldErrors.timezone || [];

    const checkNodes = CHECK_ORDER.map(name => {
      const meta = CHECK_META[name];
      const chk = st.draft.checks[name];
      const errs = st.fieldErrors[`checks.${name}`] || st.fieldErrors[`checks.${name}.schedule`] || [];
      const pv = st.previews[name];
      return el('div', { class: 'check-row' },
        el('label', { class: 'checkbox-label' },
          el('input', {
            type: 'checkbox',
            checked: meta.requiredEnabled ? true : chk.enabled,
            disabled: meta.requiredEnabled || st.saving,
            onChange: ev => { chk.enabled = ev.target.checked; render(screen); }
          }),
          meta.label,
          meta.requiredEnabled ? el('span', { class: 'muted small' }, '(required)') : null
        ),
        el('div', { class: 'field' },
          el('label', { for: `add-sched-${name}`, class: 'sr-only' }, `${meta.label} cron schedule`),
          el('input', {
            id: `add-sched-${name}`,
            type: 'text',
            class: 'mono',
            value: chk.schedule,
            disabled: st.saving,
            'aria-invalid': errs.length ? 'true' : null,
            onInput: ev => onFieldEdit(screen, actor, st, ev, () => { chk.schedule = ev.target.value; })
          }),
          errs.length ? el('ul', { class: 'field-error' }, ...errs.map(m => el('li', {}, m))) : null
        ),
        el('div', { class: 'stack-tight' },
          el('button', {
            type: 'button',
            class: 'btn secondary',
            disabled: st.saving || (pv && pv.loading),
            onClick: () => runPreview(name)
          }, pv && pv.loading ? 'Previewing…' : 'Preview next runs'),
          pv && pv.err ? el('span', { class: 'field-error' }, pv.err) : null,
          pv && pv.runs ? el('span', { class: 'muted small tabular' }, pv.noRun ? 'No run within 8-year preview window' : (pv.runs.join(' · ') || 'No runs')) : null
        )
      );
    });

    const form = el('form', { class: 'card stack', onSubmit: submit },
      el('div', { class: 'two-col' },
        el('div', { class: 'field' },
          el('label', { for: 'add-hostname' }, 'Hostname'),
          el('input', {
            id: 'add-hostname',
            type: 'text',
            required: true,
            placeholder: 'example.com',
            value: st.draft.hostname,
            disabled: st.saving,
            'aria-invalid': hostErrs.length ? 'true' : null,
            onInput: ev => onFieldEdit(screen, actor, st, ev, () => { st.draft.hostname = ev.target.value; })
          }),
          el('span', { class: 'field-hint' }, 'Normalized FQDN (no IP literals, no localhost or reserved test TLDs).'),
          hostErrs.length ? el('ul', { class: 'field-error' }, ...hostErrs.map(m => el('li', {}, m))) : null
        ),
        el('div', { class: 'field' },
          el('label', { for: 'add-timezone' }, 'IANA Timezone'),
          el('input', {
            id: 'add-timezone',
            type: 'text',
            required: true,
            value: st.draft.timezone,
            disabled: st.saving,
            'aria-invalid': tzErrs.length ? 'true' : null,
            onInput: ev => onFieldEdit(screen, actor, st, ev, () => { st.draft.timezone = ev.target.value; })
          }),
          el('span', { class: 'field-hint' }, 'For example UTC, Europe/London, America/New_York.'),
          tzErrs.length ? el('ul', { class: 'field-error' }, ...tzErrs.map(m => el('li', {}, m))) : null
        )
      ),
      el('div', {},
        el('h2', {}, 'Check schedules'),
        el('p', { class: 'muted small' }, 'Five-field cron syntax. HTTPS stays enabled; schedules for disabled checks are preserved.'),
        ...checkNodes
      ),
      el('div', { class: 'actions' },
        el('button', {
          type: 'submit',
          class: 'btn primary',
          disabled: st.saving || (unresolved && diverged)
        }, st.saving ? 'Saving…' : (retryable ? 'Retry exact create request' : 'Create site')),
        el('a', { class: 'btn secondary', href: '#/sites' }, 'Cancel')
      )
    );

    screen.replaceChildren(
      el('p', {}, el('a', { href: '#/sites' }, '← Back to Sites')),
      el('h1', { id: 'page-title' }, 'Add monitored site'),
      statusSlot,
      form
    );
  }

  return { render };
}
