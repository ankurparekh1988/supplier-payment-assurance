// An analyst's decision on an anomaly case, on the version shown: No issue, Credit cleared,
// Recovery requested, or a Budget holder query that keeps the case open. The same rules as
// the duplicate decision form: one key per attempt, an uncertain outcome keeps the same body
// and key until a same-key retry or a moved readback says what happened, and a fresh sign-in
// opens from the click itself.
import { useEffect, useReducer, useRef, useState } from 'react'
import { ApiError, type AnomalyDecisionBody, type ApiClient, type Scope } from '../api/client'
import type { AnomalyDecisionCode, AnomalyDetail, Me } from '../api/contracts'
import { SignInRequired, type TokenSource } from '../auth/session'
import Button from '@mui/material/Button'
import Radio from '@mui/material/Radio'
import { DECISIONS, decisionLabel } from './anomaly'
import { canChooseAnother, type PendingOperation, reduce } from './decision'
import type { Outcome } from './DecisionPanel'

const EFFECT: Record<AnomalyDecisionCode, string> = {
  NO_ISSUE: 'the payment is correct; the case is dismissed',
  CREDIT_CLEARED: 'a credit or refund settles it; the case is dismissed',
  RECOVERY_REQUESTED: 'the money is to be recovered; the case is confirmed',
  BUDGET_HOLDER_QUERY: 'asked the budget holder; the case stays open',
}

const FRESH_MS = 15 * 60_000
const CHALLENGE_REFRESH_MS = 4 * 60_000

const REFUSED: Record<string, string> = {
  forbidden: 'Your role no longer allows this.',
  evidence_not_current: 'The evidence changed since this case was built. It can be decided after the anomaly rules run again.',
  idempotency_conflict: "The decision couldn't be recorded (internal error). Reload the case and try again.",
}
const CHANGED = new Set(['conflict_version', 'not_decidable'])

type Op = PendingOperation<AnomalyDecisionBody>
const scopeOf = (op: Op): Scope => ({ epoch: op.epoch, account: op.account, tenant: op.tenant })
const isFresh = (me: Me): boolean => me.fresh_auth_at !== null && Date.now() - Date.parse(me.fresh_auth_at) < FRESH_MS

type Props = {
  client: ApiClient
  source: TokenSource
  account: string
  me: Me
  detail: AnomalyDetail
  onOutcome: (outcome: Outcome) => void
  onNotice: (message: string, tone: 'warning' | 'error') => void
}

export function AnomalyDecisionPanel({ client, source, account, me, detail, onOutcome, onNotice }: Props) {
  const [state, dispatch] = useReducer(reduce<AnomalyDecisionBody>, { kind: 'idle' })
  const [choice, setChoice] = useState<AnomalyDecisionCode | null>(null)
  const [fresh, setFresh] = useState(() => isFresh(me))
  const [nonce, setNonce] = useState<string | null>(null)
  const [sessionEnded, setSessionEnded] = useState(false)
  const live = useRef(true)

  useEffect(() => {
    live.current = true
    return () => {
      live.current = false
    }
  }, [])

  useEffect(() => dispatch({ type: 'session', account, tenant: me.tenant_id }), [account, me.tenant_id])

  const notice = useRef(onNotice)
  notice.current = onNotice
  useEffect(() => {
    if (state.kind === 'refused' && !CHANGED.has(state.code)) notice.current(REFUSED[state.code] ?? "The decision couldn't be recorded.", 'error')
    if (state.kind === 'needs-step-up' && state.cancelled) notice.current("Fresh sign-in was cancelled; the decision wasn't recorded.", 'warning')
  }, [state])

  const needsSignIn = !fresh || state.kind === 'needs-step-up' || sessionEnded

  useEffect(() => {
    if (!needsSignIn) return
    let stopped = false
    const fetchNonce = (): void => {
      client.challenge().then(
        (c) => !stopped && setNonce(c.nonce),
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

  const send = async (op: Op): Promise<void> => {
    try {
      const result = await client.decideAnomaly(op.caseId, op.body, op.key, scopeOf(op))
      if (!live.current) return
      dispatch({ type: 'recorded', replayed: result.replayed })
      const name = decisionLabel(result.decision)
      onOutcome({ kind: 'recorded', text: result.replayed && state.kind === 'unknown' ? `Recorded (confirmed on retry): ${name}` : `Decision recorded: ${name}` })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      const status = error instanceof ApiError ? error.status : 0
      if (code === 'stale' || code === 'scope_changed' || !live.current) return
      if (code === 'reauth_required') setSessionEnded(true)
      dispatch({ type: 'error', code, status })
      if (CHANGED.has(code)) onOutcome({ kind: 'changed' })
      if (code === 'network' || code === 'unexpected' || status >= 500) {
        client.anomalyDetail(op.caseId).then(
          (d) => {
            if (!live.current) return
            dispatch({ type: 'readback', version: d.case.version })
            if (d.case.version !== op.body.expected_version) onOutcome({ kind: 'moved' })
          },
          () => {},
        )
      }
    }
  }

  const stepUpThen = (op: Op, resubmit: boolean): void => {
    if (nonce === null) return
    const popup = source.stepUp(nonce)
    setNonce(null)
    popup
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
        setFresh(false)
        client.challenge().then(
          (c) => live.current && setNonce(c.nonce),
          () => {},
        )
      })
  }

  const onSubmit = (event: React.FormEvent): void => {
    event.preventDefault()
    if (state.kind === 'needs-step-up') return stepUpThen(state.op, true)
    if (!canChooseAnother(state) || choice === null) return
    const op: Op = {
      epoch: client.scope().epoch,
      account,
      tenant: me.tenant_id,
      caseId: detail.case.id,
      body: { decision: choice, expected_version: detail.case.version },
      key: crypto.randomUUID(),
    }
    dispatch({ type: 'submit', op })
    if (!fresh) {
      dispatch({ type: 'error', code: 'step_up_required' })
      return stepUpThen(op, true)
    }
    void send(op)
  }

  const retry = (): void => {
    if (state.kind !== 'unknown') return
    if (sessionEnded) return stepUpThen(state.op, false)
    dispatch({ type: 'retry' })
    void send(state.op)
  }

  const locked = !canChooseAnother(state)
  const submitting = state.kind === 'submitting'
  const needsClick = state.kind === 'needs-step-up' || (!fresh && state.kind !== 'unknown')
  const shown = locked && 'op' in state ? state.op.body : null

  return (
    <form onSubmit={onSubmit} aria-describedby="anomaly-decision-message">
      <fieldset disabled={locked && state.kind !== 'needs-step-up'}>
        <legend>What did you find?</legend>
        {DECISIONS.map((code) => (
          <label key={code} className="choice">
            <Radio
              size="small"
              name="anomaly-decision"
              value={code}
              checked={(shown ? shown.decision : choice) === code}
              disabled={locked}
              onChange={() => setChoice(code)}
              sx={{ p: 0, mt: '1px' }}
            />
            <span className="choice-text">
              <span className="choice-name">{decisionLabel(code)}</span> <span className="effect">{EFFECT[code]}</span>
            </span>
          </label>
        ))}
      </fieldset>
      <p id="anomaly-decision-message" role="alert" className="decision-message">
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
