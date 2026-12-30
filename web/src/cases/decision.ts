// The decision panel's state machine, pure so every transition is unit-tested. The server
// enforces everything; this only keeps the UI honest about what it knows. An uncertain
// outcome keeps the exact body and key until a same-key retry or a moved readback
// resolves it, and an operation is never carried to another account or tenant. The same
// machine serves duplicate decisions and screening decisions; only the body differs.

export type DecisionCode = 'NOT_DUPLICATE' | 'CREDIT_CLEARED' | 'DUPLICATE_RECOVERY_REQUESTED' | 'BUDGET_HOLDER_QUERY'

export const DECISION_CODES: readonly DecisionCode[] = [
  'NOT_DUPLICATE', 'CREDIT_CLEARED', 'DUPLICATE_RECOVERY_REQUESTED', 'BUDGET_HOLDER_QUERY',
]

/** A request body that quotes what the person saw; screening cases have no revision. */
export type Versioned = { expected_version: number; revision_no?: number }
export type DuplicateBody = { decision: DecisionCode; expected_version: number; revision_no: number }

export type PendingOperation<B extends Versioned = DuplicateBody> = {
  /** The session epoch, account and tenant it was made in; it is never sent outside them. */
  epoch: number
  account: string
  tenant: string
  caseId: string
  body: B
  key: string
}

export type DecisionState<B extends Versioned = DuplicateBody> =
  | { kind: 'idle' }
  | { kind: 'submitting'; op: PendingOperation<B> }
  | { kind: 'needs-step-up'; op: PendingOperation<B>; nonce?: string; cancelled?: true }
  | { kind: 'recorded'; replayed: boolean }
  | { kind: 'changed' }
  | { kind: 'refused'; code: string }
  | { kind: 'unknown'; op: PendingOperation<B> }

export type DecisionEvent<B extends Versioned = DuplicateBody> =
  | { type: 'submit'; op: PendingOperation<B> }
  | { type: 'recorded'; replayed: boolean }
  | { type: 'error'; code: string; status?: number }
  | { type: 'challenge'; nonce: string }
  | { type: 'cancelled' }
  | { type: 'stepped-up' }
  | { type: 'retry' }
  | { type: 'readback'; version: number; revision_no?: number }
  | { type: 'session'; account: string | null; tenant: string | null }
  | { type: 'reset' }

// Answers that say the case moved under the person: reload and let them choose again.
const CHANGED = new Set(['conflict_version', 'not_decidable'])
// Answers that leave the outcome unknown: the request may or may not have committed.
const UNKNOWN = new Set(['network', 'unexpected', 'service_unavailable', 'retry_later', 'reauth_required', 'rate_limited'])

const opOf = <B extends Versioned>(s: DecisionState<B>): PendingOperation<B> | null =>
  s.kind === 'submitting' || s.kind === 'needs-step-up' || s.kind === 'unknown' ? s.op : null

/** Apply one event. */
export function reduce<B extends Versioned = DuplicateBody>(state: DecisionState<B>, event: DecisionEvent<B>): DecisionState<B> {
  const op = opOf(state)
  switch (event.type) {
    case 'submit':
      return op === null ? { kind: 'submitting', op: event.op } : state
    case 'session':
      if (op !== null && (op.account !== event.account || op.tenant !== event.tenant)) return { kind: 'idle' }
      return state
    case 'reset':
      return op === null ? { kind: 'idle' } : state
  }
  if (state.kind === 'submitting') {
    if (event.type === 'recorded') return { kind: 'recorded', replayed: event.replayed }
    if (event.type === 'error') {
      if (event.code === 'step_up_required') return { kind: 'needs-step-up', op: state.op }
      if (CHANGED.has(event.code)) return { kind: 'changed' }
      if (UNKNOWN.has(event.code) || (event.status ?? 0) >= 500) return { kind: 'unknown', op: state.op }
      return { kind: 'refused', code: event.code }
    }
    return state
  }
  if (state.kind === 'needs-step-up') {
    if (event.type === 'challenge') return { kind: 'needs-step-up', op: state.op, nonce: event.nonce }
    if (event.type === 'cancelled') return { kind: 'needs-step-up', op: state.op, cancelled: true }
    if (event.type === 'stepped-up') return { kind: 'submitting', op: state.op }
    return state
  }
  if (state.kind === 'unknown') {
    if (event.type === 'retry') return { kind: 'submitting', op: state.op }
    if (event.type === 'readback') {
      const { expected_version, revision_no } = state.op.body
      return event.version !== expected_version || event.revision_no !== revision_no ? { kind: 'changed' } : state
    }
  }
  return state
}

/** Whether the person may pick a different decision now. */
export const canChooseAnother = <B extends Versioned>(state: DecisionState<B>): boolean => opOf(state) === null
