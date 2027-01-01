// The AI investigation tab: its state, who asked and when (you or a colleague), the draft with
// links to the evidence it cites, and the button that asks for one. The server decides who may read or request; this
// shows what it answered. It never posts by itself, and never touches the decision form.
import { useEffect, useReducer, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { CaseDetail, Draft, DraftClaim, DraftRule, Investigation } from '../api/contracts'
import { formatMoment, label, shortId } from '../format'
import { Loader } from '../Loader'
import { token } from '../tokens'
import { checkAgainIn, hasCurrentDraft, isWaiting, reasonEvidence, reduceAsk, requestedText, sentenceParts, statusText } from './investigation'
import type { Place } from './located'
import Alert from '@mui/material/Alert'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Chip from '@mui/material/Chip'
import CircularProgress from '@mui/material/CircularProgress'
import Link from '@mui/material/Link'
import Typography from '@mui/material/Typography'

const REFUSED: Record<string, string> = {
  conflict_version: 'An investigation of this case is already queued or running.',
  forbidden: 'Your role no longer allows this.',
  not_found: 'This case is no longer available.',
}

type Props = {
  client: ApiClient
  /** The loaded case; a new one (after a decision, say) reads the investigation again. */
  detail: CaseDetail
  mayRequest: boolean
  onShow: (place: Place) => void
}

type Read = { kind: 'loading' } | { kind: 'ready'; view: Investigation } | { kind: 'error'; code: string }

export function InvestigationPanel({ client, detail, mayRequest, onShow }: Props) {
  const caseId = detail.case.id
  const [read, setRead] = useState<Read>({ kind: 'loading' })
  const [ask, dispatch] = useReducer(reduceAsk, { kind: 'idle' })
  const [reads, setReads] = useState(0)
  const [slow, setSlow] = useState(false)

  useEffect(() => {
    // Only the latest read is shown, and nothing from before it stays on screen.
    let current = true
    setRead({ kind: 'loading' })
    client.investigation(caseId).then(
      (view) => current && setRead({ kind: 'ready', view }),
      (error: unknown) => {
        const code = error instanceof ApiError ? error.code : 'unexpected'
        if (current && code !== 'stale') setRead({ kind: 'error', code })
      },
    )
    return () => {
      current = false
    }
  }, [client, caseId, detail, reads])

  // While a run is on its way the page follows it: each answer replaces the last in place, so
  // Queued becomes Running and then the draft, or why there is none, with nothing to click.
  const waiting = read.kind === 'ready' && isWaiting(read.view.state)
  useEffect(() => {
    if (!waiting) return
    let current = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const since = Date.now()
    setSlow(false)
    const next = (): void => {
      const delay = checkAgainIn(Date.now() - since)
      if (delay === null) return setSlow(true)
      timer = setTimeout(check, delay)
    }
    const check = (): void => {
      client.investigation(caseId).then(
        (view) => {
          if (!current) return
          setRead({ kind: 'ready', view })
          if (isWaiting(view.state)) next()
        },
        (error: unknown) => {
          const code = error instanceof ApiError ? error.code : 'unexpected'
          if (!current || code === 'stale') return
          // A dropped connection or a busy server is tried again at the next check.
          if (code === 'network' || (error instanceof ApiError && error.status >= 500)) next()
          else setRead({ kind: 'error', code })
        },
      )
    }
    next()
    return () => {
      current = false
      clearTimeout(timer)
    }
  }, [waiting, client, caseId, detail])

  const refresh = (): void => setReads((n) => n + 1)
  const send = (key: string): void => {
    client.requestInvestigation(caseId, key).then(
      () => {
        dispatch({ type: 'done' })
        refresh()
      },
      (error: unknown) => {
        const { code, status } = error instanceof ApiError ? error : { code: 'unexpected', status: 0 }
        if (code === 'stale' || code === 'scope_changed') return
        dispatch({ type: 'error', code, status })
        if (code === 'conflict_version') refresh()
      },
    )
  }
  const request = (): void => {
    const key = crypto.randomUUID()
    dispatch({ type: 'ask', key })
    send(key)
  }
  const retry = (): void => {
    if (ask.kind !== 'unknown') return
    dispatch({ type: 'retry' })
    send(ask.key)
  }

  const view = read.kind === 'ready' ? read.view : null
  return (
    <Box component="section" className="investigation" aria-labelledby="investigation-heading" sx={{ py: 1 }}>
      <Typography id="investigation-heading" component="h2" variant="h2" sx={{ mt: 0, mb: 1 }}>
        AI investigation
      </Typography>
      {read.kind === 'loading' && <Loader label="Loading the investigation" />}
      {read.kind === 'error' && (
        <p className="problem">
          {read.code === 'forbidden' ? "Your role can't read AI investigations." : "The investigation couldn't be loaded."}{' '}
          {read.code !== 'forbidden' && (
            <Button variant="outlined" size="small" onClick={refresh}>
              Try again
            </Button>
          )}
        </p>
      )}
      {view !== null && requestedText(view) !== null && <Box component="p" sx={{ color: token('text-muted'), mt: 0 }}>{requestedText(view)}</Box>}
      {view !== null && !waiting && <Shown view={view} revision={detail.case.revision_no} onShow={onShow} />}
      {view !== null && waiting && (
        <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          {!slow && <CircularProgress size={18} aria-hidden="true" />}
          <p>
            {statusText(view.state, view.reason_code)}{' '}
            {slow ? 'It is taking longer than usual.' : 'This page updates by itself.'}
          </p>
          {slow && (
            <Button variant="outlined" size="small" onClick={refresh}>
              Check again
            </Button>
          )}
        </Box>
      )}
      {ask.kind === 'refused' && <p className="problem">{REFUSED[ask.code] ?? "The investigation couldn't be requested."}</p>}
      {ask.kind === 'unknown' ? (
        <p className="problem">
          We couldn't confirm the request was received. Trying again is safe: the same request is never made twice.{' '}
          <Button variant="outlined" size="small" onClick={retry}>
            Try again
          </Button>
        </p>
      ) : (
        mayRequest && view !== null && !waiting && (
          // With a current draft shown, asking again is offered but secondary: it costs a run.
          <Box sx={{ mt: 1 }}>
            <Button
              variant={hasCurrentDraft(view) ? 'text' : 'outlined'}
              size="small"
              disabled={ask.kind === 'sending'}
              onClick={request}
            >
              {view.state === 'NOT_REQUESTED' ? 'Request investigation' : 'Request a new investigation'}
            </Button>
            {hasCurrentDraft(view) && <Box component="span" sx={{ color: token('text-muted') }}> This uses another AI run.</Box>}
          </Box>
        )
      )}
    </Box>
  )
}

/** The draft, or why there is none to show. */
function Shown({ view, revision, onShow }: { view: Investigation; revision: number; onShow: (place: Place) => void }) {
  if (view.content === 'available' && view.draft !== null) return <DraftView draft={view.draft} runNo={view.run_no} revision={revision} onShow={onShow} />
  if (view.content === 'permission_required')
    return <p>An AI draft exists for this case. Reading it needs permission to request investigations.</p>
  if (view.content === 'out_of_date')
    return <Alert severity="warning">This draft is out of date: the case or its evidence has changed since it was written, so it isn't shown.</Alert>
  return <p>{statusText(view.state, view.reason_code)}</p>
}

/** The draft; `revision` is the case revision this page loaded, which its links lead into. */
export function DraftView({ draft, runNo, revision, onShow }: { draft: Draft; runNo: number; revision: number; onShow: (place: Place) => void }) {
  const items = (rows: readonly { code: string; label: string; payment?: string | null; payments?: string[] }[]) => (
    <ul>
      {rows.map((r, i) => {
        // An item about a flag names both its payments, so two lines about two flags differ;
        // a draft stored before items carried them keeps its one payment.
        const payments = r.payments?.length ? r.payments : r.payment == null ? [] : [r.payment]
        return (
          <li key={`${i}-${r.code}-${payments.join()}`}>
            <Sentence text={r.label} payments={payments} onShow={onShow} />
          </li>
        )
      })}
    </ul>
  )
  const lists = [
    ['Missing', draft.missing],
    ['Next steps', draft.next_steps],
    ['Limitations', draft.limitations],
  ] as const
  return (
    <>
      <Chip size="small" label="AI-generated draft. Not a decision." sx={{ bgcolor: token('info-bg'), color: token('info'), fontWeight: 400, fontSize: '12px', mb: 1 }} />
      {draft.revision_no !== revision && (
        <Alert severity="info" sx={{ mb: 1 }}>
          This draft describes case revision {draft.revision_no}; this page shows revision {revision}. Reload the page before following its links.
        </Alert>
      )}
      <p>
        <strong>Assessment: {label('assessment', draft.assessment)}</strong>
      </p>
      {draft.reasoning.length > 0 && (
        <>
          <h3>Reasoning</h3>
          <ul>
            {/* A code may repeat for another pair, so each line names what it rests on. */}
            {draft.reasoning.map((r) => {
              const { payments, places } = reasonEvidence(r, draft.claims)
              return (
                <li key={`${r.code}-${r.claims.join()}`}>
                  <Sentence text={r.sentence} payments={payments} onShow={onShow} />{' '}
                  {places.map((c) => (
                    <PlaceLink key={c.id} claim={c} onShow={onShow} />
                  ))}
                </li>
              )
            })}
          </ul>
        </>
      )}
      <h3>Evidence cited</h3>
      <ul>
        {draft.claims.map((c) => (
          <li key={c.id}>
            <Sentence text={c.sentence} payments={c.payments} onShow={onShow} />{' '}
            <span className="effect">{label('stance', c.stance)}</span> <PlaceLink claim={c} onShow={onShow} />
            {c.rule && <RuleText rule={c.rule} />}
          </li>
        ))}
      </ul>
      {lists.map(
        ([title, rows]) =>
          rows.length > 0 && (
            <div key={title}>
              <h3>{title}</h3>
              {items(rows)}
            </div>
          ),
      )}
      <p className="effect">
        Run {runNo}, case revision {draft.revision_no}. Generated {formatMoment(draft.generated_at)} by {draft.model} ({draft.prompt_version}).
      </p>
    </>
  )
}

/** The server's sentence, each payment in it a link to that payment's row. */
export function Sentence({ text, payments, onShow }: { text: string; payments: string[]; onShow: (place: Place) => void }) {
  return sentenceParts(text, payments).map((part, i) =>
    typeof part === 'string' ? (
      part
    ) : (
      <Jump key={i} title={part.payment} name={`Show payment ${part.payment}`} onClick={() => onShow({ kind: 'payment', id: part.payment })}>
        {shortId(part.payment)}
      </Jump>
    ),
  )
}

/** A cited clause in its rulebook's own words, labelled synthetic or published, with its source. */
function RuleText({ rule }: { rule: DraftRule }) {
  const until = rule.effective_to ? ` to ${rule.effective_to}` : ''
  return (
    <Box component="blockquote" sx={{ m: 0, mt: 0.5, pl: 1.5, borderLeft: 3, borderColor: 'divider' }}>
      <Chip size="small" label={rule.corpus === 'synthetic' ? 'Synthetic rule' : 'Published rule'} /> {rule.label}
      <Typography variant="body2" sx={{ mt: 0.5 }}>
        <strong>
          {rule.clause_id} {rule.heading}
        </strong>{' '}
        ({rule.title}, {rule.version_label}, in force from {rule.effective_from}
        {until})
      </Typography>
      <Typography variant="body2">{rule.text}</Typography>
      <Typography variant="caption" className="effect">
        {rule.attribution}{' '}
        {rule.licence_url && (
          <Link href={rule.licence_url} target="_blank" rel="noreferrer">
            Open Government Licence v3.0
          </Link>
        )}
      </Typography>
    </Box>
  )
}

/** Where a claim leads besides its payments: its flag, or the case's own facts. */
function PlaceLink({ claim, onShow }: { claim: DraftClaim; onShow: (place: Place) => void }) {
  if (claim.target === 'flag') return <Jump onClick={() => onShow({ kind: 'flag', payments: claim.payments })}>Show flag</Jump>
  if (claim.target === 'case') return <Jump onClick={() => onShow({ kind: 'case' })}>Show case facts</Jump>
  return null
}

function Jump({ children, name, title, onClick }: { children: string; name?: string; title?: string; onClick: () => void }) {
  return (
    <Link component="button" type="button" aria-label={name} title={title} onClick={onClick} sx={{ verticalAlign: 'baseline' }}>
      {children}
    </Link>
  )
}
