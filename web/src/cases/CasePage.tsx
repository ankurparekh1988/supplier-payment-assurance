// One case beside its evidence: facts, member payments, flags, decision history and linked
// cases, the decision area, and the planned AI investigation area.
import { Loader } from '../Loader'
import { MembersPanel } from './MembersPanel'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { CaseDetail, FlagRow, LinkRow, Me } from '../api/contracts'
import { formatDate, formatMoney, label, shortId } from '../format'
import { PageHeading } from '../PageHeading'
import { caseHref } from '../routes'
import { EvidenceTable, Id } from './EvidenceTable'
import { PlannedInvestigation } from './PlannedInvestigation'
import { evidenceText, suppliersText, queueError } from './QueuePage'
import { Tabs } from './Tabs'
import Box from '@mui/material/Box'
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
  /** Reload the case after an outcome, showing a message above the decision area. */
  settle: (message: string) => void
}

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
  if (!me.roles.includes('assurance_analyst')) return 'Only assurance analysts record decisions.'
  if (detail.superseded_by !== null || detail.case.status === 'SUPERSEDED') return 'This case was superseded.'
  if (detail.case.status !== 'REVIEW_REQUIRED' && detail.case.status !== 'INCOMPLETE') return 'This case is decided.'
  if (!detail.case.evidence_current) return "This case's evidence isn't current."
  if (detail.case.status === 'INCOMPLETE') return "This case's evidence is incomplete, so it can't be decided yet."
  return null
}

export function CasePage({ client, id, me, focus, decision }: Props) {
  const [state, setState] = useState<{ kind: 'loading' } | { kind: 'ready'; detail: CaseDetail } | { kind: 'error'; code: string }>({
    kind: 'loading',
  })

  const [notice, setNotice] = useState<string | null>(null)
  const noticeRef = useRef<HTMLParagraphElement>(null)

  const reload = useCallback(async () => {
    try {
      const detail = await client.detail(id)
      setState({ kind: 'ready', detail })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (code !== 'stale') setState({ kind: 'error', code })
    }
  }, [client, id])

  useEffect(() => {
    void reload()
  }, [reload])

  useEffect(() => {
    if (notice !== null) noticeRef.current?.focus()
  }, [notice])

  const settle = (message: string): void => {
    setNotice(message)
    void reload()
  }

  const back = (
    <Box component="p" sx={{ mt: 0 }}>
      <a href="#/">← Back to cases</a>
    </Box>
  )

  if (state.kind === 'loading')
    return (
      <>
        {back}
        <Loader label="Loading the case" />
      </>
    )
  if (state.kind === 'error')
    return (
      <>
        {back}
        <PageHeading focus={focus}>{state.code === 'not_found' ? 'Case not found' : 'Case unavailable'}</PageHeading>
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
      </>
    )

  const { detail } = state
  const c = detail.case
  const reason = notDecidableReason(me, detail)
  return (
    <>
      {back}
      <PageHeading focus={focus}>Case {shortId(c.id)}</PageHeading>
      <Typography color="text.secondary" sx={{ mt: -0.5, mb: 2 }}>
        {label('family', c.family)} · {label('severity', c.severity)} severity
      </Typography>
      <Box sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr', md: '3fr 2fr' }, gap: 2, alignItems: 'start' }}>
        <Paper component="section" variant="outlined" aria-label="Case facts" className="facts" sx={{ p: 2 }}>
          <dl>
            <dt>{c.suppliers.length > 1 ? 'Suppliers' : 'Supplier'}</dt>
            <dd>{suppliersText(c.suppliers)}</dd>
            <dt>{c.sources.length > 1 ? 'Data sources' : 'Data source'}</dt>
            <dd>{c.sources.map((x) => x.name).join(', ')}</dd>
            <dt>Status</dt>
            <dd>{label('status', c.status)}</dd>
            <dt>Amount</dt>
            <dd>{formatMoney(c.amount)}</dd>
            <dt>Potential exposure</dt>
            <dd>{formatMoney(c.potential_exposure)}</dd>
            <dt>Evidence</dt>
            <dd>{evidenceText(c)}</dd>
            <dt>Version</dt>
            <dd>
              {c.version} (revision {c.revision_no})
            </dd>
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

        <Paper component="section" variant="outlined" className="decision" aria-labelledby="decision-heading" sx={{ p: 2 }}>
          <Typography id="decision-heading" component="h2" variant="h6" sx={{ mt: 0, mb: 1 }}>
            Decision
          </Typography>
          {notice !== null && (
            <p ref={noticeRef} tabIndex={-1} className="notice-line">
              {notice}
            </p>
          )}
          {reason !== null ? <p>{reason}</p> : decision({ detail, settle })}
        </Paper>
      </Box>

      <Box sx={{ mt: 3 }}>
      <Tabs
        label="Case evidence"
        tabs={[
          {
            id: 'members',
            label: `Member payments (${c.members})`,
            panel: () => (
              <MembersPanel
                load={(cursor) => client.rows(c.id, 'members', cursor)}
                showSupplier={c.family !== 'SAME_SUPPLIER' || c.suppliers.length > 1}
                showSource={c.sources.length > 1}
              />
            ),
          },
          {
            id: 'flags',
            label: 'Flags',
            panel: () => (
              <EvidenceTable<FlagRow>
                caption="Duplicate flags that formed this case"
                load={(cursor) => client.rows(c.id, 'flags', cursor)}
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
            panel: () =>
              detail.decisions.length === 0 ? (
                <p>No decisions yet.</p>
              ) : (
                <>
                  <Table size="small" className="data cards">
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
                      {detail.decisions.map((d) => (
                        <TableRow key={d.id}>
                          <TableCell component="th" scope="row" data-label="Decided">{formatDate(d.decided_at)}</TableCell>
                          <TableCell data-label="Decision">{label('decision', d.decision)}</TableCell>
                          <TableCell data-label="Final">{d.final ? 'Yes' : 'No'}</TableCell>
                          <TableCell data-label="Role">{label('role', d.actor_role)}</TableCell>
                          <TableCell data-label="On version" align="right" className="num">{d.case_version}</TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                  {detail.decisions_total > detail.decisions.length && (
                    <p>
                      Showing the latest {detail.decisions.length} of {detail.decisions_total} decisions.
                    </p>
                  )}
                </>
              ),
          },
          {
            id: 'links',
            label: `Linked cases (${detail.links_total})`,
            panel: () => (
              <EvidenceTable<LinkRow>
                caption="Cases linked to this one"
                load={(cursor) => client.rows(c.id, 'links', cursor)}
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
        ]}
      />
      </Box>

      <PlannedInvestigation />
    </>
  )
}
