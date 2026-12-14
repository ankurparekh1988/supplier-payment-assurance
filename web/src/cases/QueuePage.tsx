// The tenant's case queue: what the evidence covers, the labelled potential exposure, and
// the cases as the API ranks them. Search and filters map one to one to the API's query;
// pages move with the API's cursor, one page at a time.
import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient, type CaseQuery } from '../api/client'
import type { CaseSummary, TenantSummary } from '../api/contracts'
import { useAnnounce } from '../announce'
import { formatMoney, label, shortId } from '../format'
import { Loader } from '../Loader'
import { PageHeading } from '../PageHeading'
import { caseHref } from '../routes'

type Props = { client: ApiClient; focus: boolean; limit: number | undefined }

type Filters = { status: string; family: string; severity: string; source: string; q: string }
const OPEN = ''
const NONE: Filters = { status: OPEN, family: '', severity: '', source: '', q: '' }
// The API's default page size, used when the route doesn't set one.
const PAGE_SIZE = 50

type Load =
  | { kind: 'loading' }
  | {
      kind: 'ready'
      items: CaseSummary[]
      next: string | null
      generation: number | null
      /** The cursor each page was read with; the first page has none. */
      cursors: (string | undefined)[]
      busy: boolean
    }
  | { kind: 'error'; code: string }

/** Plain words for a refusal or failure the queue can't recover from by itself. */
export function queueError(code: string): string {
  if (code === 'forbidden') return "Your role can't view cases."
  if (code === 'not_found') return 'Case review isn’t available for your organisation.'
  return "The case list couldn't be loaded."
}

export function QueuePage({ client, focus, limit }: Props) {
  const [filters, setFilters] = useState<Filters>(NONE)
  const [draft, setDraft] = useState('')
  const [summary, setSummary] = useState<TenantSummary | { error: string } | null>(null)
  const [load, setLoad] = useState<Load>({ kind: 'loading' })
  const [notice, setNotice] = useState<string | null>(null)
  const announce = useAnnounce()
  // Each search or filter change starts a new load; an answer for an older one is dropped.
  const seq = useRef(0)
  const size = limit ?? PAGE_SIZE

  const query = useCallback(
    (cursor?: string): CaseQuery => ({
      status: filters.status === OPEN ? undefined : [filters.status],
      family: filters.family || undefined,
      severity: filters.severity || undefined,
      source: filters.source || undefined,
      q: filters.q || undefined,
      limit,
      cursor,
    }),
    [filters, limit],
  )

  const first = useCallback(async () => {
    const mine = ++seq.current
    setLoad({ kind: 'loading' })
    try {
      const page = await client.cases(query())
      if (mine === seq.current)
        setLoad({
          kind: 'ready', items: page.items, next: page.next_cursor, generation: page.generation,
          cursors: [undefined], busy: false,
        })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }, [client, query])

  useEffect(() => {
    void first()
  }, [first])

  useEffect(() => {
    let live = true
    client.summary().then(
      (s) => live && setSummary(s),
      (error: unknown) => live && setSummary({ error: error instanceof ApiError ? error.code : 'unexpected' }),
    )
    return () => {
      live = false
    }
  }, [client])

  // Move to a neighbouring page: forward with the API's next cursor, back with the cursor
  // the earlier page was read with. Pages of different builds can't be mixed.
  const go = async (step: 1 | -1): Promise<void> => {
    if (load.kind !== 'ready' || load.busy) return
    const index = load.cursors.length - 1 + step
    if (index < 0 || (step === 1 && load.next === null)) return
    const cursor = step === 1 ? (load.next ?? undefined) : load.cursors[index]
    const mine = seq.current
    setLoad({ ...load, busy: true })
    try {
      const page = await client.cases(query(cursor))
      if (mine !== seq.current) return
      if (page.generation !== load.generation) {
        setNotice('The evidence was rebuilt; showing the queue from the start.')
        await first()
        return
      }
      const cursors = step === 1 ? [...load.cursors, cursor] : load.cursors.slice(0, index + 1)
      setLoad({ ...load, items: page.items, next: page.next_cursor, cursors, busy: false })
      announce(`Page ${index + 1} of cases`)
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }

  const change = (key: keyof Filters) => (event: React.ChangeEvent<HTMLSelectElement>) => {
    setNotice(null)
    setFilters((f) => ({ ...f, [key]: event.target.value }))
  }

  const search = (text: string): void => {
    setNotice(null)
    setDraft(text)
    setFilters((f) => ({ ...f, q: text.trim() }))
  }

  const sources = summary !== null && !('error' in summary) ? summary.sources : []
  const searching = filters.q !== ''

  return (
    <>
      <PageHeading focus={focus}>Cases</PageHeading>
      <EvidenceBanner summary={summary} />
      <div className="toolbar">
        <form
          role="search"
          className="search"
          onSubmit={(e) => {
            e.preventDefault()
            search(draft)
          }}
        >
          <input
            type="search"
            aria-label="Search cases"
            placeholder="Case ID or supplier name"
            maxLength={100}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
          <button type="submit">Search</button>
          {(searching || draft !== '') && (
            <button type="button" className="quiet" onClick={() => search('')}>
              Clear search
            </button>
          )}
        </form>
        <form className="filters" aria-label="Filter cases" onSubmit={(e) => e.preventDefault()}>
          <label>
            Status
            <select value={filters.status} onChange={change('status')}>
              <option value={OPEN}>Open</option>
              {['REVIEW_REQUIRED', 'INCOMPLETE', 'CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN', 'SUPERSEDED'].map((s) => (
                <option key={s} value={s}>
                  {label('status', s)}
                </option>
              ))}
            </select>
          </label>
          <label>
            Family
            <select value={filters.family} onChange={change('family')}>
              <option value="">All</option>
              <option value="SAME_SUPPLIER">{label('family', 'SAME_SUPPLIER')}</option>
              <option value="NEAR_ALIAS">{label('family', 'NEAR_ALIAS')}</option>
            </select>
          </label>
          <label>
            Severity
            <select value={filters.severity} onChange={change('severity')}>
              <option value="">All</option>
              {['HIGH', 'MEDIUM', 'LOW'].map((s) => (
                <option key={s} value={s}>
                  {label('severity', s)}
                </option>
              ))}
            </select>
          </label>
          {/* Only worth a control when the evidence holds more than one council's data. */}
          {sources.length > 1 && (
            <label>
              Data source
              <select value={filters.source} onChange={change('source')}>
                <option value="">All</option>
                {sources.map((x) => (
                  <option key={x.code} value={x.code}>
                    {x.name}
                  </option>
                ))}
              </select>
            </label>
          )}
        </form>
      </div>
      {notice && <p className="notice-line">{notice}</p>}
      {load.kind === 'loading' && <Loader label="Loading cases" />}
      {load.kind === 'error' && (
        <p className="problem">
          {queueError(load.code)}{' '}
          {load.code !== 'forbidden' && (
            <button type="button" onClick={() => void first()}>
              Try again
            </button>
          )}
        </p>
      )}
      {load.kind === 'ready' && load.items.length === 0 && (
        <p>{searching ? 'No cases match this search.' : 'No cases match these filters.'}</p>
      )}
      {load.kind === 'ready' && load.items.length > 0 && (
        <>
          <table className="data cards" aria-busy={load.busy}>
            <caption>Cases, highest severity and potential exposure first</caption>
            <thead>
              <tr>
                <th scope="col">Case</th>
                <th scope="col">Supplier</th>
                <th scope="col">Data source</th>
                <th scope="col">Severity</th>
                <th scope="col" className="num">Amount</th>
                <th scope="col" className="num">Payments</th>
                <th scope="col" className="num">Potential exposure</th>
                <th scope="col">Evidence</th>
                <th scope="col">Status</th>
              </tr>
            </thead>
            <tbody>
              {load.items.map((c) => (
                <tr key={c.id}>
                  <th scope="row" data-label="Case">
                    <a href={caseHref(c.id)} aria-label={`Case ${c.id}`}>
                      Case {shortId(c.id)}
                    </a>
                  </th>
                  <td data-label="Supplier">{suppliersText(c.suppliers)}</td>
                  <td data-label="Data source">{c.sources.map((x) => x.name).join(', ')}</td>
                  <td data-label="Severity">{label('severity', c.severity)}</td>
                  <td data-label="Amount" className="num">{formatMoney(c.amount)}</td>
                  <td data-label="Payments" className="num">{c.members}</td>
                  <td data-label="Potential exposure" className="num">{formatMoney(c.potential_exposure)}</td>
                  <td data-label="Evidence">{evidenceText(c)}</td>
                  <td data-label="Status">{label('status', c.status)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <nav className="pager" aria-label="Case pages">
            <button type="button" disabled={load.busy || load.cursors.length === 1} onClick={() => void go(-1)}>
              Previous page
            </button>
            <span>
              Showing {(load.cursors.length - 1) * size + 1}–{(load.cursors.length - 1) * size + load.items.length}
            </span>
            <button type="button" disabled={load.busy || load.next === null} onClick={() => void go(1)}>
              Next page
            </button>
          </nav>
        </>
      )}
    </>
  )
}

/** A case's supplier names; a blank or redacted supplier has none to show. */
export function suppliersText(names: string[]): string {
  return names.length === 0 ? 'Not named in the data' : names.join(', ')
}

/** A case's evidence state in words. */
export function evidenceText(c: Pick<CaseSummary, 'evidence_current' | 'incomplete_reasons'>): string {
  if (c.incomplete_reasons.length > 0) return `Incomplete: ${c.incomplete_reasons.map((r) => r.toLowerCase().replaceAll('_', ' ')).join(', ')}`
  return c.evidence_current ? 'Current' : 'Not current'
}

const STATE_TEXT: Record<string, string> = {
  REBUILDING: 'Evidence is being rebuilt; figures return when it finishes.',
  STALE: 'Evidence is out of date: newer data arrived after the last build.',
  NONE: 'No case evidence yet.',
}

function EvidenceBanner({ summary }: { summary: TenantSummary | { error: string } | null }) {
  return (
    <section className="banner" aria-label="Case evidence">
      {summary === null && <Loader label="Loading evidence" />}
      {/* A refused role is said once, by the list below. */}
      {summary !== null && 'error' in summary && summary.error !== 'forbidden' && <p>{queueError(summary.error)}</p>}
      {summary !== null && !('error' in summary) && <SummaryText s={summary} />}
    </section>
  )
}

function SummaryText({ s }: { s: TenantSummary }) {
  const periods = s.covered_targets + s.gap_targets
  const counts = s.counts
  const n = (k: string): number => counts[k] ?? 0
  return (
    <>
      <p>
        <strong>Evidence: {label('state', s.state)}</strong>
        {s.coverage !== null && (
          <>
            {' '}
            · coverage {label('coverage', s.coverage)} ({s.covered_targets} of {periods} periods covered)
          </>
        )}
      </p>
      {STATE_TEXT[s.state] && <p>{STATE_TEXT[s.state]}</p>}
      {s.potential_exposure !== null && (
        <p className="exposure">
          Potential exposure {formatMoney(s.potential_exposure)}
        </p>
      )}
      <p className="label">{s.label}</p>
      {Object.keys(counts).length > 0 && (
        <p>
          Open: {n('REVIEW_REQUIRED')} to review · {n('INCOMPLETE')} incomplete · Decided: {n('CONFIRMED_BY_HUMAN')}{' '}
          confirmed · {n('DISMISSED_BY_HUMAN')} dismissed
        </p>
      )}
      {s.historical !== null && (
        <p>
          Last sealed evidence (historical): coverage {label('coverage', s.historical.coverage ?? 'unknown')}
          {s.historical.aggregate !== undefined && <>, potential exposure {formatMoney(s.historical.aggregate)}</>}
        </p>
      )}
    </>
  )
}
