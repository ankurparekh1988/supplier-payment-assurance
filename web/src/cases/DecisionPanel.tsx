// The decision form. The server decides everything (role, freshness, version, evidence,
// idempotency); this keeps the person's request exact. One key per attempt; an uncertain
// outcome keeps the same body and key until a same-key retry or a moved readback says what
// happened; a fresh sign-in opens from the click itself, before any await.
import { useEffect, useReducer, useRef, useState } from 'react'
import { ApiError, type ApiClient, type Scope } from '../api/client'
import type { CaseDetail, Me } from '../api/contracts'
import { SignInRequired, type TokenSource } from '../auth/session'
import { formatMoment, label } from '../format'
import Button from '@mui/material/Button'
import Radio from '@mui/material/Radio'
import { canChooseAnother, DECISION_CODES, type DecisionCode, type DuplicateBody, type PendingOperation, reduce } from './decision'

// Both dismissals close the case; what they record differs: a false alarm, or a real
// duplicate already repaid (which still counts as one in the control's figures).
const EFFECT: Record<DecisionCode, string> = {
  NOT_DUPLICATE: 'separate payments; dismisses the case',
  CREDIT_CLEARED: 'was a duplicate, already refunded; dismisses the case',
  DUPLICATE_RECOVERY_REQUESTED: 'confirms the case',
  BUDGET_HOLDER_QUERY: 'keeps the case open',
}

// The server authorizes decisions for 15 minutes after a fresh sign-in; a challenge lives 5.
const FRESH_MS = 15 * 60_000
const CHALLENGE_REFRESH_MS = 4 * 60_000

const REFUSED: Record<string, string> = {
  evidence_not_current: "This case's evidence isn't current.",
  forbidden: 'Your role no longer allows this.',
  invalid_request: "The decision couldn't be recorded.",
  idempotency_conflict: "The decision couldn't be recorded (internal error). Reload the case and try again.",
}

// `moved`: an unconfirmed decision whose readback found the case changed (design §15.3).
export type Outcome = { kind: 'recorded'; text: string } | { kind: 'changed' } | { kind: 'moved' }

type Props = {
  client: ApiClient
  source: TokenSource
  account: string
  me: Me
  detail: CaseDetail
  /** Called once the decision is recorded or the case changed underneath; the page reloads. */
  onOutcome: (outcome: Outcome) => void
  /** Tell an outcome that leaves the case as it was: a refusal or a cancelled sign-in. */
  onNotice: (message: string, tone: 'warning' | 'error') => void
}

// Refusals that onOutcome already tells as a changed case.
const CHANGED = new Set(['conflict_version', 'not_decidable'])

const scopeOf = (op: PendingOperation): Scope => ({ epoch: op.epoch, account: op.account, tenant: op.tenant })

const isFresh = (me: Me): boolean => me.fresh_auth_at !== null && Date.now() - Date.parse(me.fresh_auth_at) < FRESH_MS

export function DecisionPanel({ client, source, account, me, detail, onOutcome, onNotice }: Props) {
  const [state, dispatch] = useReducer(reduce<DuplicateBody>, { kind: 'idle' })
  const [choice, setChoice] = useState<DecisionCode | null>(null)
  const [fresh, setFresh] = useState(() => isFresh(me))
  const [nonce, setNonce] = useState<{ value: string; at: number } | null>(null)
  const [sessionEnded, setSessionEnded] = useState(false)
  const live = useRef(true)

  useEffect(() => {
    live.current = true
    return () => {
      live.current = false
    }
  }, [])

  // The operation belongs to this account and tenant only.
  useEffect(() => dispatch({ type: 'session', account, tenant: me.tenant_id }), [account, me.tenant_id])

  // Each refusal or cancelled sign-in is told once, as it happens: a new callback from a
  // page render must not tell it again.
  const notice = useRef(onNotice)
  notice.current = onNotice
  useEffect(() => {
    if (state.kind === 'refused' && !CHANGED.has(state.code)) notice.current(REFUSED[state.code] ?? "The decision couldn't be recorded.", 'error')
    if (state.kind === 'needs-step-up' && state.cancelled) notice.current("Fresh sign-in was cancelled; the decision wasn't recorded.", 'warning')
  }, [state])

  const needsSignIn = !fresh || state.kind === 'needs-step-up' || sessionEnded

  // Fetch the challenge before the click, and keep it younger than its 5-minute life.
  useEffect(() => {
    if (!needsSignIn) return
    let stopped = false
    const fetchNonce = (): void => {
      client.challenge().then(
        (c) => !stopped && setNonce({ value: c.nonce, at: Date.now() }),
        () => !stopped && setNonce(null),
      )
    }
    fetchNonce()
    const timer = setInterval(fetchNonce, CHALLENGE_REFRESH_MS)
    return () => {
      stopped = true
      clearInterval(timer)
    }
  }, [client, needsSignIn])

  const send = async (op: PendingOperation): Promise<void> => {
    try {
      const result = await client.decide(op.caseId, op.body, op.key, scopeOf(op))
      if (!live.current) return
      dispatch({ type: 'recorded', replayed: result.replayed })
      onOutcome({
        kind: 'recorded',
        text: result.replayed && state.kind === 'unknown'
          ? `Recorded (confirmed on retry): ${label('decision', result.decision)}`
          : `Decision recorded: ${label('decision', result.decision)}`,
      })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      const status = error instanceof ApiError ? error.status : 0
      // Another account, tenant or epoch: the page is being replaced; nothing was sent.
      if (code === 'stale' || code === 'scope_changed' || !live.current) return
      if (code === 'reauth_required') setSessionEnded(true)
      dispatch({ type: 'error', code, status })
      if (code === 'conflict_version' || code === 'not_decidable') onOutcome({ kind: 'changed' })
      if (code === 'network' || code === 'unexpected' || status >= 500) {
        // An authoritative readback: a moved version resolves it; an unchanged one doesn't.
        client.detail(op.caseId).then(
          (d) => {
            if (!live.current) return
            dispatch({ type: 'readback', version: d.case.version, revision_no: d.case.revision_no })
            // Moved: show the current case and its history, without claiming success.
            if (d.case.version !== op.body.expected_version || d.case.revision_no !== op.body.revision_no) onOutcome({ kind: 'moved' })
          },
          () => {},
        )
      }
    }
  }

  const opFor = (decision: DecisionCode): PendingOperation => ({
    epoch: client.scope().epoch,
    account,
    tenant: me.tenant_id,
    caseId: detail.case.id,
    body: { decision, expected_version: detail.case.version, revision_no: detail.case.revision_no },
    key: crypto.randomUUID(),
  })

  // A fresh sign-in, opened synchronously from the click, then the same operation.
  const stepUpThen = (op: PendingOperation, resubmit: boolean): void => {
    if (nonce === null) return
    const popup = source.stepUp(nonce.value)
    setNonce(null)
    popup
      // Completed only for the account, tenant and epoch the operation was made in.
      .then(({ accessToken, idToken }) => client.complete(idToken, accessToken, scopeOf(op)))
      .then(() => {
        if (!live.current) return
        setFresh(true)
        setSessionEnded(false)
        if (resubmit) {
          dispatch({ type: 'stepped-up' })
          void send(op)
        }
      })
      .catch((error: unknown) => {
        if (!live.current || (error instanceof ApiError && error.code === 'scope_changed')) return
        if (error instanceof SignInRequired) dispatch({ type: 'cancelled' })
        // A cancelled or failed sign-in keeps the same operation; ready a new challenge.
        setFresh(false)
        client.challenge().then(
          (c) => live.current && setNonce({ value: c.nonce, at: Date.now() }),
          () => {},
        )
      })
  }

  const onSubmit = (event: React.FormEvent): void => {
    event.preventDefault()
    if (state.kind === 'needs-step-up') return stepUpThen(state.op, true)
    if (!canChooseAnother(state) || choice === null) return
    const op = opFor(choice)
    if (!fresh) {
      dispatch({ type: 'submit', op })
      dispatch({ type: 'error', code: 'step_up_required' })
      return stepUpThen(op, true)
    }
    dispatch({ type: 'submit', op })
    void send(op)
  }

  const retry = (): void => {
    if (state.kind !== 'unknown') return
    if (sessionEnded) return stepUpThen(state.op, false)
    dispatch({ type: 'retry' })
    void send(state.op)
  }

  // The history is newest first; the server allows repeat queries, so say when the last was
  // and how many there are: all of them, or how many among the latest decisions loaded.
  const queries = detail.decisions.filter((d) => d.decision === 'BUDGET_HOLDER_QUERY')
  const lastQuery = queries.at(0)
  const counted = detail.decisions.length === detail.decisions_total
  const queryCount = `${queries.length} ${queries.length === 1 ? 'query' : 'queries'}`
  const locked = !canChooseAnother(state)
  const submitting = state.kind === 'submitting'
  const needsClick = state.kind === 'needs-step-up' || (!fresh && state.kind !== 'unknown')

  return (
    <form onSubmit={onSubmit} aria-describedby="decision-message">
      {lastQuery !== undefined && (
        <p className="caption" style={{ margin: '0 0 8px' }}>
          Last queried with the budget holder: {formatMoment(lastQuery.decided_at)}
          {counted ? ` (${queryCount} so far)` : ` (${queryCount} in the latest ${detail.decisions.length} of ${detail.decisions_total} decisions)`}
        </p>
      )}
      <fieldset disabled={locked && state.kind !== 'needs-step-up'}>
        <legend>Choose a reason code</legend>
        {DECISION_CODES.map((code) => (
          <label key={code} className="choice">
            <Radio
              size="small"
              name="decision"
              value={code}
              checked={(locked && 'op' in state ? state.op.body.decision : choice) === code}
              disabled={locked}
              onChange={() => setChoice(code)}
              sx={{ p: 0, mt: '1px' }}
            />
            <span className="choice-text">
              <span className="choice-name">{label('decision', code)}</span>{' '}
              <span className="effect">{EFFECT[code]}</span>
            </span>
          </label>
        ))}
      </fieldset>
      <p id="decision-message" role="alert" className="decision-message">
        {state.kind === 'needs-step-up' && 'A fresh sign-in is needed to record this decision.'}
        {state.kind === 'unknown' &&
          (sessionEnded
            ? 'Your session ended before we could confirm the decision. Sign in again, then retry the same decision.'
            : "We couldn't confirm the decision was saved. Try again: the same request is safe to repeat.")}
      </p>
      {state.kind === 'unknown' ? (
        <Button variant="contained" onClick={retry} disabled={sessionEnded && nonce === null}>
          {sessionEnded ? 'Sign in again' : 'Try again'}
        </Button>
      ) : (
        <Button
          type="submit"
          variant="contained"
          fullWidth
          disabled={submitting || (needsClick ? nonce === null || (state.kind !== 'needs-step-up' && choice === null) : choice === null)}
        >
          {needsClick ? 'Sign in again and record' : 'Record decision'}
        </Button>
      )}
    </form>
  )
}
