// Contract-agnostic replay-safe mutation state machine.
// Preserves exact serialized request bytes, original expected_revision, and
// server-confirmed actor across uncertain outcomes (network drop, 5xx, malformed
// 2xx, or pre-store refusals on retry) so retries never resend under a different
// actor or falsely claim "nothing changed".

export function newRequestId() {
  const bytes = new Uint8Array(18);
  crypto.getRandomValues(bytes);
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '');
}

export function createMutationAttempt({
  action,
  actor,
  siteId = null,
  baseRevision,
  payloadJson,
  serializedBody,
  draftSnapshot = null
}) {
  return {
    requestId: newRequestId(),
    action,
    actor: typeof actor === 'string' && actor.length > 0 ? actor : null,
    siteId,
    baseRevision,
    payloadJson,
    serializedBody,
    draftSnapshot,
    unresolved: false,
    final: false,
    outcome: null
  };
}

export function attemptBelongsToActor(attempt, actor) {
  return Boolean(attempt && typeof actor === 'string' && actor.length > 0 && attempt.actor === actor);
}

export function isDraftDiverged(attempt, currentPayloadJson, actor) {
  if (!attemptBelongsToActor(attempt, actor) || !attempt.unresolved) return false;
  return attempt.payloadJson !== currentPayloadJson;
}

export function canRetryExact(attempt, currentPayloadJson, actor) {
  if (!attemptBelongsToActor(attempt, actor) || !attempt.unresolved || attempt.final) return false;
  return attempt.payloadJson === currentPayloadJson;
}

// Fresh attempts resolve cleanly on 4xx client/store refusals.
// Once an attempt is ALREADY unresolved (earlier commit may have landed),
// pre-store/gateway/framing/auth/rate-limit refusals (400, 401, 403, 404, 413,
// 415, 429) CANNOT disprove the earlier commit and MUST preserve uncertainty
// and the exact serialized retry bytes.
export const FINAL_HTTP_STATUSES = new Set([400, 401, 403, 404, 409, 413, 415, 422, 429]);
export const PRE_STORE_REFUSAL_STATUSES = new Set([400, 401, 403, 404, 413, 415, 429]);

export function recordAttemptResult(attempt, result) {
  if (!attempt) return;
  const wasUnresolved = attempt.unresolved;
  attempt.outcome = result;

  if (result.kind === 'saved' || result.kind === 'duplicate') {
    attempt.unresolved = false;
    attempt.final = true;
    return;
  }

  if (result.kind === 'refused') {
    if (wasUnresolved && PRE_STORE_REFUSAL_STATUSES.has(result.status)) {
      attempt.unresolved = true;
      attempt.final = false;
      return;
    }
    if (FINAL_HTTP_STATUSES.has(result.status)) {
      attempt.unresolved = false;
      attempt.final = true;
      return;
    }
  }

  // Network error, 5xx, malformed/mismatched 2xx, or invalid response body:
  // the write may have committed on the server. Keep exact retry bytes.
  attempt.unresolved = true;
  attempt.final = false;
}

export function describeUncertainBanner(attempt, actionLabel = 'save') {
  const revText = attempt && attempt.baseRevision !== null && attempt.baseRevision !== undefined
    ? ` (prepared at revision ${attempt.baseRevision})`
    : '';
  return {
    title: `Unconfirmed ${actionLabel}${revText}`,
    body: `The earlier ${actionLabel} could not be confirmed and may already have committed on the server. Retry sends the exact original request safely, or reload/check Sites before starting a new change.`
  };
}

export function describeDivergedBanner(attempt, actionLabel = 'save') {
  const revText = attempt && attempt.baseRevision !== null && attempt.baseRevision !== undefined
    ? ` at revision ${attempt.baseRevision}`
    : '';
  return {
    title: 'Draft changed while an earlier request is unconfirmed',
    body: `You edited this form after an unconfirmed ${actionLabel}${revText}. Restore the original draft to retry the exact preserved request, or abandon the retry binding after checking current saved state.`
  };
}

export function describeConflictMessage(code, currentRevision) {
  if (code === 'stale_revision') {
    const rev = Number.isInteger(currentRevision) ? ` (current revision ${currentRevision})` : '';
    return `This record changed on the server since you opened it${rev}. Reload the latest state and review your change again.`;
  }
  if (code === 'request_reused') {
    return 'This request ID was already used for a different payload. Reload the latest state before submitting a new change.';
  }
  return 'The server reported a conflict. Reload and review the current saved state.';
}
