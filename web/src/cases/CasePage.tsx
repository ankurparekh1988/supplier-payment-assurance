// One case beside its evidence: facts, member payments, flags, decision history and linked
// cases, the decision area, and the planned AI investigation area.
import { Loader } from '../Loader'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { CaseDetail, FlagRow, LinkRow, Me, MemberRow } from '../api/contracts'
import { formatDate, formatMoney, label, shortId } from '../format'
import { PageHeading } from '../PageHeading'
import { caseHref } from '../routes'
import { EvidenceTable, Id } from './EvidenceTable'
import { PlannedInvestigation } from './PlannedInvestigation'
import { evidenceText, queueError } from './QueuePage'
import { Tabs } from './Tabs'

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
    <p>
      <a href="#/">Back to cases</a>
    </p>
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
              <button type="button" onClick={() => void reload()}>
                Try again
              </button>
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
      <p className="subtitle">
        {label('family', c.family)} · {label('severity', c.severity)} severity
      </p>
      <section aria-label="Case facts" className="facts">
        <dl>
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
      </section>

      <Tabs
        label="Case evidence"
        tabs={[
          {
            id: 'members',
            label: `Member payments (${c.members})`,
            panel: () => (
              <EvidenceTable<MemberRow>
                caption="Payments in this case"
                load={(cursor) => client.rows(c.id, 'members', cursor)}
                rowKey={(r) => r.payment_id}
                empty="No payments."
                columns={[
                  { header: 'Payment', render: (r) => <Id value={r.payment_id} />, rowHeader: true },
                  { header: 'Date', render: (r) => formatDate(r.payment_date) },
                  { header: 'Period', render: (r) => r.period.slice(0, 7) },
                  { header: 'Record', render: (r) => r.record_number, numeric: true },
                  { header: 'Supplier', render: (r) => r.supplier_name },
                  { header: 'Gross', render: (r) => formatMoney(r.gross), numeric: true },
                  { header: 'Role', render: (r) => r.role.toLowerCase() },
                  { header: 'Reversal', render: (r) => r.reversal_status.toLowerCase().replaceAll('_', ' ') },
                ]}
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
                  <table className="data">
                    <caption>Decision history, newest first</caption>
                    <thead>
                      <tr>
                        <th scope="col">Decided</th>
                        <th scope="col">Decision</th>
                        <th scope="col">Final</th>
                        <th scope="col">Role</th>
                        <th scope="col" className="num">On version</th>
                      </tr>
                    </thead>
                    <tbody>
                      {detail.decisions.map((d) => (
                        <tr key={d.id}>
                          <th scope="row">{formatDate(d.decided_at)}</th>
                          <td>{label('decision', d.decision)}</td>
                          <td>{d.final ? 'Yes' : 'No'}</td>
                          <td>{label('role', d.actor_role)}</td>
                          <td className="num">{d.case_version}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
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
                    header: 'Case',
                    render: (r) => <a href={caseHref(r.related_case_id)}>Case {shortId(r.related_case_id)}</a>,
                    rowHeader: true,
                  },
                ]}
              />
            ),
          },
        ]}
      />

      <section className="decision" aria-labelledby="decision-heading">
        <h2 id="decision-heading">Decision</h2>
        {notice !== null && (
          <p ref={noticeRef} tabIndex={-1} className="notice-line">
            {notice}
          </p>
        )}
        {reason !== null ? <p>{reason}</p> : decision({ detail, settle })}
      </section>

      <PlannedInvestigation />
    </>
  )
}
