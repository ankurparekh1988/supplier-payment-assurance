// One case: a full-width summary, then the evidence tabs (member payments, flags, decision
// history, linked cases and the AI investigation) beside the decision, so the
// analyst reads the evidence and decides without scrolling past either.
import { Loader } from '../Loader'
import { MembersPanel } from './MembersPanel'
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { CaseDetail, DecisionRow, FlagRow, LinkRow, Me, RowsPage } from '../api/contracts'
import { loadHistory, newestFirst } from './history'
import { exposureNote, formatMoment, formatMoney, label, provenanceText, shortId } from '../format'
import { token } from '../tokens'
import { CASES, PageContainer } from '../PageContainer'
import { caseHref } from '../routes'
import { EvidenceTable, Id } from './EvidenceTable'
import { InvestigationPanel } from './InvestigationPanel'
import { notLoaded, type Place, useLocated } from './located'
import { evidenceText, suppliersText, queueError } from './QueuePage'
import { Tabs } from './Tabs'
import Box from '@mui/material/Box'
import Alert from '@mui/material/Alert'
import Chip from '@mui/material/Chip'
import Snackbar from '@mui/material/Snackbar'
import Button from '@mui/material/Button'
import Paper from '@mui/material/Paper'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableHead from '@mui/material/TableHead'
import TableRow from '@mui/material/TableRow'
import Typography from '@mui/material/Typography'

export type CaseView = {
  detail: CaseDetail
  /** Tell the outcome in a pop-up and reload the case. A success closes itself; a warning stays until closed. */
  settle: (message: string, tone: 'success' | 'warning') => void
  /** Tell an outcome that leaves the case as it was; it stays until closed. */
  notify: (message: string, tone: 'warning' | 'error') => void
}

type Toast = { message: string; tone: 'success' | 'warning' | 'error' }

type Props = {
  client: ApiClient
  id: string
  me: Me
  focus: boolean
  /** The decision area; given the loaded case and a reload. */
  decision: (view: CaseView) => ReactNode
}

/** Why this person can't decide this case now, or null when the form may show. */
export function notDecidableReason(me: Me, detail: CaseDetail): string | null {
  // The server's own permission table decides who may record a decision; no role names here.
  if (!me.permissions.includes('case.decide')) return 'Your role can read this case but not record a decision.'
  if (detail.superseded_by !== null || detail.case.status === 'SUPERSEDED') return 'This case was superseded.'
  if (detail.case.status !== 'REVIEW_REQUIRED' && detail.case.status !== 'INCOMPLETE') return 'This case is decided.'
  if (!detail.case.evidence_current) return "This case's evidence isn't current."
  if (detail.case.status === 'INCOMPLETE') return "This case's evidence is incomplete, so it can't be decided yet."
  return null
}

// Decisions loaded per click; a longer history continues from the rows cursor.
const HISTORY_BATCH = 2_000

/** The decision history: the latest decisions from the case view, and all of them on request. */
function DecisionHistory({ detail, load }: { detail: CaseDetail; load: (cursor?: string) => Promise<RowsPage<DecisionRow>> }) {
  const [all, setAll] = useState<{ rows: DecisionRow[]; next: string | null } | null>(null)
  const [state, setState] = useState<'idle' | 'loading' | 'error'>('idle')
  const rows = all?.rows ?? detail.decisions
  const total = detail.decisions_total
  // The first click starts at the beginning; later ones continue from the cursor.
  const showAll = (): void => {
    setState('loading')
    loadHistory(load, HISTORY_BATCH, all?.next ?? undefined).then(
      (batch) => {
        setAll((old) => ({ rows: newestFirst([...(old?.rows ?? []), ...batch.rows]), next: batch.next }))
        setState('idle')
      },
      (error: unknown) => {
        if (!(error instanceof ApiError && error.code === 'stale')) setState('error')
      },
    )
  }
  if (rows.length === 0) return <p>No decisions yet.</p>
  return (
    <>
      <Table size="small" className="data">
        <caption className="visually-hidden">Decision history, newest first</caption>
        <TableHead>
          <TableRow>
            <TableCell scope="col">Decided</TableCell>
            <TableCell scope="col">Decision</TableCell>
            <TableCell scope="col">Final</TableCell>
            <TableCell scope="col">Role</TableCell>
            <TableCell scope="col" align="right">On version</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((d) => (
            <TableRow key={d.id}>
              <TableCell component="th" scope="row">{formatMoment(d.decided_at)}</TableCell>
              <TableCell>{label('decision', d.decision)}</TableCell>
              <TableCell>{d.final ? 'Yes' : 'No'}</TableCell>
              <TableCell>{label('role', d.actor_role)}</TableCell>
              <TableCell align="right" className="num">{d.case_version}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {all === null && total > rows.length && (
        <p>
          Showing the latest {rows.length} of {total} decisions.{' '}
          <Button variant="outlined" size="small" disabled={state === 'loading'} onClick={showAll}>
            Show all {total} decisions
          </Button>
          {state === 'error' && <span className="problem"> The older decisions couldn't be loaded. Try again.</span>}
        </p>
      )}
      {all !== null && all.next !== null && (
        <p>
          Showing {rows.length} of {total} decisions.{' '}
          <Button variant="outlined" size="small" disabled={state === 'loading'} onClick={showAll}>
            Show more decisions
          </Button>
          {state === 'error' && <span className="problem"> The older decisions couldn't be loaded. Try again.</span>}
        </p>
      )}
    </>
  )
}

/** A case status as a chip: to review and incomplete warn, decided is done, the rest neutral. */
function statusChip(status: string): Record<string, string | number> {
  const tone =
    status === 'REVIEW_REQUIRED' || status === 'INCOMPLETE' ? 'warning' : status === 'CONFIRMED_BY_HUMAN' || status === 'DISMISSED_BY_HUMAN' ? 'success' : 'info'
  return { bgcolor: token(`${tone}-bg`), color: token(tone), fontWeight: 400, fontSize: '12px' }
}

export function CasePage({ client, id, me, focus, decision }: Props) {
  const [state, setState] = useState<{ kind: 'loading' } | { kind: 'ready'; detail: CaseDetail } | { kind: 'error'; code: string }>({
    kind: 'loading',
  })

  const [toast, setToast] = useState<Toast | null>(null)
  // The place the last followed citation leads to.
  const [place, setPlace] = useState<Place | null>(null)

  const reload = useCallback(async () => {
    try {
      const detail = await client.detail(id)
      setState({ kind: 'ready', detail })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (code === 'stale') return
      // The tabs go with the case; a citation followed before mustn't take focus on return.
      setPlace(null)
      setState({ kind: 'error', code })
    }
  }, [client, id])

  useEffect(() => {
    void reload()
  }, [reload])

  // The evidence loads again when the case does, and only then: a page render mustn't send an
  // open table back to its first page.
  const load = useMemo(
    () => ({
      members: (cursor?: string) => client.rows(id, 'members', cursor),
      flags: (cursor?: string) => client.rows(id, 'flags', cursor),
      links: (cursor?: string) => client.rows(id, 'links', cursor),
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [client, id, state],
  )

  const [tab, setTab] = useState('members')
  const facts = useRef<HTMLElement>(null)
  useLocated(place?.kind === 'case' ? place : null, facts)
  const show = (next: Place): void => {
    setPlace(next)
    if (next.kind !== 'case') setTab(next.kind === 'flag' ? 'flags' : 'members')
  }

  const settle = (message: string, tone: 'success' | 'warning'): void => {
    setToast({ message, tone })
    void reload()
  }
  const notify = (message: string, tone: 'warning' | 'error'): void => setToast({ message, tone })

  if (state.kind === 'loading')
    return (
      <PageContainer title={`Case ${shortId(id)}`} trail={CASES} focus={focus}>
        <Loader label="Loading the case" />
      </PageContainer>
    )
  if (state.kind === 'error')
    return (
      <PageContainer title={state.code === 'not_found' ? 'Case not found' : 'Case unavailable'} trail={CASES} focus={focus}>
        {state.code !== 'not_found' && (
          <p className="problem">
            {state.code === 'forbidden' ? queueError('forbidden') : "The case couldn't be loaded."}{' '}
            {state.code !== 'forbidden' && (
              <Button variant="outlined" size="small" onClick={() => void reload()}>
                Try again
              </Button>
            )}
          </p>
        )}
      </PageContainer>
    )

  const { detail } = state
  const c = detail.case
  const reason = notDecidableReason(me, detail)
  return (
    <>
      <PageContainer title={`Case ${shortId(c.id)}`} trail={CASES} focus={focus} />
      {/* Every fact once, across the full width; long values take two columns. */}
      <Paper component="section" ref={facts} tabIndex={-1} variant="outlined" aria-label="Case facts" className="facts summary" sx={{ p: 2 }}>
        <dl>
          <div className="wide">
            <dt>{c.suppliers.length > 1 ? 'Suppliers' : 'Supplier'}</dt>
            <dd>{suppliersText(c.suppliers)}</dd>
          </div>
          <div className="wide">
            <dt>Case ID</dt>
            <dd className="mono">{c.id}</dd>
          </div>
          <div>
            <dt>Family</dt>
            <dd>{label('family', c.family)}</dd>
          </div>
          <div>
            <dt>Severity</dt>
            <dd>{label('severity', c.severity)}</dd>
          </div>
          <div>
            <dt>Status</dt>
            <dd>
              <Chip size="small" label={label('status', c.status)} sx={statusChip(c.status)} />
            </dd>
          </div>
          <div>
            <dt>Amount</dt>
            <dd className="num">{formatMoney(c.amount)}</dd>
          </div>
          <div>
            <dt>Potential exposure</dt>
            <dd>
              <span className="num">{formatMoney(c.potential_exposure)}</span>
              <span className="caption" style={{ display: 'block' }}>
                {exposureNote(c.provenance)}
              </span>
            </dd>
          </div>
          <div>
            <dt>Payments</dt>
            <dd className="num">{c.members}</dd>
          </div>
          <div>
            <dt>Evidence</dt>
            <dd>{evidenceText(c)}</dd>
          </div>
          <div className="wide">
            <dt>{c.sources.length > 1 ? 'Data sources' : 'Data source'}</dt>
            <dd className="provenance">{provenanceText(c.provenance, c.sources)}</dd>
          </div>
          <div>
            <dt>Version</dt>
            <dd>
              {c.version} (revision {c.revision_no})
            </dd>
          </div>
        </dl>
          {detail.superseded_by !== null && (
            <p>
              Superseded by <a href={caseHref(detail.superseded_by)}>case {shortId(detail.superseded_by)}</a>
            </p>
          )}
          {detail.origin_case_id !== null && (
            <p>
              Continues <a href={caseHref(detail.origin_case_id)}>case {shortId(detail.origin_case_id)}</a>
            </p>
          )}
      </Paper>

      {/* Evidence about 70%, the decision about 30%, tops aligned; stacked below lg, evidence first. */}
      <Box sx={{ display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', lg: 'minmax(0, 7fr) minmax(18rem, 3fr)' }, gap: 2, alignItems: 'start', mt: 2 }}>
        <Paper component="section" variant="outlined" aria-label="Case evidence" sx={{ px: 2, pb: 1, minWidth: 0 }}>
          <Tabs
            label="Case evidence"
            selected={tab}
            onSelect={setTab}
            tabs={[
              {
                id: 'members',
                label: `Member payments (${c.members})`,
                panel: () => (
                  <MembersPanel
                    load={load.members}
                    locate={place?.kind === 'payment' ? place : null}
                    showSupplier={c.family !== 'SAME_SUPPLIER' || c.suppliers.length > 1}
                    // A mixed case shows each payment's own provenance, even from one source.
                    showSource={c.sources.length > 1 || c.provenance === 'MIXED'}
                  />
                ),
              },
              {
                id: 'flags',
                label: 'Flags',
                panel: () => (
                  <EvidenceTable<FlagRow>
                    caption="Duplicate flags that formed this case"
                    load={load.flags}
                    locate={
                      place?.kind === 'flag'
                        ? { place, match: (r) => r.earlier_payment_id === place.payments[0] && r.later_payment_id === place.payments[1] }
                        : null
                    }
                    absent={place?.kind === 'flag' ? notLoaded(place) : undefined}
                    rowKey={(r) => r.pair_key}
                    empty="No flags."
                    columns={[
                      { header: 'Rule', render: (r) => r.rule, rowHeader: true },
                      { header: 'Disposition', render: (r) => r.disposition.toLowerCase().replaceAll('_', ' ') },
                      { header: 'Earlier payment', render: (r) => <Id value={r.earlier_payment_id} /> },
                      { header: 'Later payment', render: (r) => <Id value={r.later_payment_id} /> },
                      { header: 'Reversal', render: (r) => r.reversal_status.toLowerCase().replaceAll('_', ' ') },
                      { header: 'Severity', render: (r) => label('severity', r.severity) },
                    ]}
                  />
                ),
              },
              {
                id: 'decisions',
                label: `Decisions (${detail.decisions_total})`,
                // Keyed by version and history size: after a new decision it starts again from
                // the latest, never showing an earlier expansion as complete.
                panel: () => (
                  <DecisionHistory
                    key={`${c.version}-${c.revision_no}-${detail.decisions_total}`}
                    detail={detail}
                    load={(cursor) => client.rows(c.id, 'decisions', cursor)}
                  />
                ),
              },
              {
                id: 'links',
                label: `Linked cases (${detail.links_total})`,
                panel: () => (
                  <EvidenceTable<LinkRow>
                    caption="Cases linked to this one"
                    load={load.links}
                    rowKey={(r) => r.related_case_id}
                    empty="No linked cases."
                    columns={[
                      {
                        header: 'Case ID',
                        render: (r) => (
                          <a href={caseHref(r.related_case_id)} aria-label={`Case ${r.related_case_id}`}>
                            {shortId(r.related_case_id)}
                          </a>
                        ),
                        rowHeader: true,
                      },
                    ]}
                  />
                ),
              },
              {
                id: 'ai',
                label: 'AI investigation',
                panel: () => (
                  <InvestigationPanel client={client} detail={detail} mayRequest={me.permissions.includes('investigation.request')} onShow={show} />
                ),
              },
            ]}
          />
        </Paper>

        <Paper component="section" variant="outlined" className="decision" aria-labelledby="decision-heading" sx={{ p: 2 }}>
          <Typography id="decision-heading" component="h2" variant="h2" sx={{ mt: 0, mb: 1 }}>
            Decision
          </Typography>
          {reason !== null ? <p>{reason}</p> : decision({ detail, settle, notify })}
        </Paper>
      </Box>
      {/* Below the header, top right. Only a success closes itself; a problem waits to be read. */}
      <Snackbar
        key={toast?.message}
        open={toast !== null}
        autoHideDuration={toast?.tone === 'success' ? 6000 : null}
        onClose={(_, why) => why !== 'clickaway' && setToast(null)}
        anchorOrigin={{ vertical: 'top', horizontal: 'right' }}
        sx={{ top: { sm: 80 }, maxWidth: 480 }}
      >
        <Alert severity={toast?.tone ?? 'success'} variant="filled" onClose={() => setToast(null)}>
          {toast?.message}
        </Alert>
      </Snackbar>
    </>
  )
}
