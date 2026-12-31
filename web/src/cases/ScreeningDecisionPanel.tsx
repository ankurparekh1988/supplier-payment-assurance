// A compliance reviewer's decision on a screening case: Confirmed match or False positive,
// with a required comment, on the version shown. The same rules as the duplicate decision
// form: one key per attempt, an uncertain outcome keeps the same body and key until a
// same-key retry or a moved readback says what happened, and a fresh sign-in opens from
// the click itself. A decision never changes the screening result.
import { useEffect, useReducer, useRef, useState } from 'react'
import { ApiError, type ApiClient, type Scope, type ScreeningDecisionBody } from '../api/client'
import type { Me, ScreeningDetail } from '../api/contracts'
import { SignInRequired, type TokenSource } from '../auth/session'
import { label } from '../format'
import Button from '@mui/material/Button'
import Radio from '@mui/material/Radio'
import TextField from '@mui/material/TextField'
import { canChooseAnother, type PendingOperation, reduce } from './decision'
import type { Outcome } from './DecisionPanel'

type Code = ScreeningDecisionBody['decision']
const CODES: readonly Code[] = ['CONFIRMED', 'FALSE_POSITIVE']
export const COMMENT_MAX = 2000

const EFFECT: Record<Code, string> = {
  CONFIRMED: 'the listed person or entity is this subject',
  FALSE_POSITIVE: 'a different person or entity with a similar name',
}

const FRESH_MS = 15 * 60_000
const CHALLENGE_REFRESH_MS = 4 * 60_000

const REFUSED: Record<string, string> = {
  forbidden: 'Your role no longer allows this.',
  invalid_request: 'A comment of 1 to 2,000 characters is required.',
  idempotency_conflict: "The decision couldn't be recorded (internal error). Reload the case and try again.",
}
const CHANGED = new Set(['conflict_version', 'not_decidable'])

type Op = PendingOperation<ScreeningDecisionBody>
const scopeOf = (op: Op): Scope => ({ epoch: op.epoch, account: op.account, tenant: op.tenant })
const isFresh = (me: Me): boolean => me.fresh_auth_at !== null && Date.now() - Date.parse(me.fresh_auth_at) < FRESH_MS

/** Whether a comment can be sent: something besides spaces, within the limit. */
export const commentReady = (text: string): boolean => text.trim().length > 0 && text.trim().length <= COMMENT_MAX

type Props = {
  client: ApiClient
  source: TokenSource
  account: string
  me: Me
  detail: ScreeningDetail
  onOutcome: (outcome: Outcome) => void
  onNotice: (message: string, tone: 'warning' | 'error') => void
}

export function ScreeningDecisionPanel({ client, source, account, me, detail, onOutcome, onNotice }: Props) {
  const [state, dispatch] = useReducer(reduce<ScreeningDecisionBody>, { kind: 'idle' })
  const [choice, setChoice] = useState<Code | null>(null)
  const [comment, setComment] = useState('')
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
      const result = await client.decideScreening(op.caseId, op.body, op.key, scopeOf(op))
      if (!live.current) return
      dispatch({ type: 'recorded', replayed: result.replayed })
      const name = label('screeningDecision', result.decision.decision)
      onOutcome({ kind: 'recorded', text: result.replayed && state.kind === 'unknown' ? `Recorded (confirmed on retry): ${name}` : `Decision recorded: ${name}` })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      const status = error instanceof ApiError ? error.status : 0
      if (code === 'stale' || code === 'scope_changed' || !live.current) return
      if (code === 'reauth_required') setSessionEnded(true)
      dispatch({ type: 'error', code, status })
      if (CHANGED.has(code)) onOutcome({ kind: 'changed' })
      if (code === 'network' || code === 'unexpected' || status >= 500) {
        client.screeningDetail(op.caseId).then(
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
    if (!canChooseAnother(state) || choice === null || !commentReady(comment)) return
    const op: Op = {
      epoch: client.scope().epoch,
      account,
      tenant: me.tenant_id,
      caseId: detail.case.id,
      body: { decision: choice, comment: comment.trim(), expected_version: detail.case.version },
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
  const ready = choice !== null && commentReady(comment)
  const shown = locked && 'op' in state ? state.op.body : null

  return (
    <form onSubmit={onSubmit} aria-describedby="screening-decision-message">
      <fieldset disabled={locked && state.kind !== 'needs-step-up'}>
        <legend>Is this a match?</legend>
        {CODES.map((code) => (
          <label key={code} className="choice">
            <Radio
              size="small"
              name="screening-decision"
              value={code}
              checked={(shown ? shown.decision : choice) === code}
              disabled={locked}
              onChange={() => setChoice(code)}
              sx={{ p: 0, mt: '1px' }}
            />
            <span className="choice-text">
              <span className="choice-name">{label('screeningDecision', code)}</span> <span className="effect">{EFFECT[code]}</span>
            </span>
          </label>
        ))}
      </fieldset>
      <TextField
        label="Comment"
        required
        multiline
        minRows={3}
        fullWidth
        value={shown ? shown.comment : comment}
        disabled={locked}
        onChange={(e) => setComment(e.target.value)}
        helperText={`Why, in your words. ${comment.trim().length} of ${COMMENT_MAX} characters.`}
        error={comment.trim().length > COMMENT_MAX}
        slotProps={{ htmlInput: { maxLength: COMMENT_MAX } }}
        sx={{ my: 1.5 }}
      />
      <p id="screening-decision-message" role="alert" className="decision-message">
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
          disabled={submitting || (needsClick ? nonce === null || (state.kind !== 'needs-step-up' && !ready) : !ready)}
        >
          {needsClick ? 'Sign in again and record' : 'Record decision'}
        </Button>
      )}
    </form>
  )
}
