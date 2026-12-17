// The fetch wrapper for the case and identity API. problem+json becomes ApiError with the
// server's code; a shape the guards reject is 'unexpected'; an answer from an older
// session epoch is 'stale' and never reaches the caller as data.
import type { Session, TokenSource } from '../auth/session'
import {
  type CaseDetail, type CasePage, type Challenge, type DecisionResponse, type Me, type RowsPage,
  type TenantSummary, isCaseDetail, isCasePage, isChallenge, isDecisionResponse, isDecisionRow,
  isFlagRow, isLinkRow, isMe, isMemberRow, isProblem, isRowsPage, isTenantSummary,
  type DecisionRow, type FlagRow, type LinkRow, type MemberRow,
} from './contracts'

export class ApiError extends Error {
  readonly code: string
  readonly status: number

  constructor(code: string, status: number) {
    super(code)
    this.name = 'ApiError'
    this.code = code
    this.status = status
  }
}

export type DecisionBody = { decision: string; expected_version: number; revision_no: number }
export type CaseQuery = {
  status?: string[]
  family?: string
  severity?: string
  /** A case ID or its start, or part of a supplier name. */
  q?: string
  source?: string
  cursor?: string
  /** Cases to skip, for numbered pages; the server refuses it with a cursor. */
  offset?: number
  limit?: number
}
export type RowKind = 'members' | 'flags' | 'decisions' | 'links'
type RowOf = { members: MemberRow; flags: FlagRow; decisions: DecisionRow; links: LinkRow }
const ROW_GUARDS = { members: isMemberRow, flags: isFlagRow, decisions: isDecisionRow, links: isLinkRow }

export type ApiClient = {
  me(): Promise<Me>
  /** Extends the server session while the person is active; refused if it already ended. */
  keepAlive(): Promise<void>
  summary(): Promise<TenantSummary>
  cases(q: CaseQuery): Promise<CasePage>
  detail(id: string): Promise<CaseDetail>
  rows<K extends RowKind>(id: string, kind: K, cursor?: string): Promise<RowsPage<RowOf[K]>>
  decide(id: string, body: DecisionBody, key: string): Promise<DecisionResponse>
  challenge(): Promise<Challenge>
  complete(idToken: string, accessToken: string): Promise<void>
}

type Fetch = (input: string, init?: RequestInit) => Promise<Response>

/**
 * Build the client over one session and token source.
 *
 * onSessionEnded runs when a read of cases, or a keep-alive, is refused because the server
 * session ended.
 * The sign-in check (me, challenge, complete) and decisions handle that answer themselves.
 */
export function createClient(session: Session, source: TokenSource, fetchImpl: Fetch = fetch, onSessionEnded?: () => void): ApiClient {
  async function call<T>(
    path: string,
    guard: ((x: unknown) => x is T) | null,
    init: { method?: string; body?: unknown; headers?: Record<string, string>; token?: string; read?: true } = {},
  ): Promise<T> {
    const epoch = session.epoch
    const signal = session.signal
    const stale = (): boolean => session.epoch !== epoch
    const token = init.token ?? (await source.accessToken())
    let response: Response
    try {
      response = await fetchImpl(path, {
        method: init.method ?? 'GET',
        cache: 'no-store',
        signal,
        headers: {
          Authorization: `Bearer ${token}`,
          ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }),
          ...init.headers,
        },
        body: init.body === undefined ? undefined : JSON.stringify(init.body),
      })
    } catch {
      throw stale() ? new ApiError('stale', 0) : new ApiError('network', 0)
    }
    let body: unknown = undefined
    if (response.status !== 204) {
      try {
        body = await response.json()
      } catch {
        body = undefined
      }
    }
    if (stale()) throw new ApiError('stale', 0)
    // An answered request extended the server session; a refused one never does.
    if (response.ok) session.lastActive = Date.now()
    if (!response.ok) {
      const code = isProblem(body) ? body.code : 'unexpected'
      if (init.read && (code === 'reauth_required' || code === 'unauthenticated')) onSessionEnded?.()
      throw new ApiError(code, response.status)
    }
    if (guard === null) return undefined as T
    if (!guard(body)) throw new ApiError('unexpected', response.status)
    return body
  }

  const query = (q: CaseQuery): string => {
    const params = new URLSearchParams()
    for (const s of q.status ?? []) params.append('status', s)
    if (q.family) params.set('family', q.family)
    if (q.severity) params.set('severity', q.severity)
    if (q.q) params.set('q', q.q)
    if (q.source) params.set('source', q.source)
    if (q.limit !== undefined) params.set('limit', String(q.limit))
    if (q.cursor) params.set('cursor', q.cursor)
    if (q.offset) params.set('offset', String(q.offset))
    const text = params.toString()
    return text ? `?${text}` : ''
  }
  const id = encodeURIComponent

  return {
    me: () => call('/api/v1/me', isMe),
    keepAlive: () => call('/api/v1/me', null, { read: true }),
    summary: () => call('/api/v1/cases/summary', isTenantSummary, { read: true }),
    cases: (q) => call(`/api/v1/cases${query(q)}`, isCasePage, { read: true }),
    detail: (caseId) => call(`/api/v1/cases/${id(caseId)}`, isCaseDetail, { read: true }),
    rows: (caseId, kind, cursor) =>
      call(
        `/api/v1/cases/${id(caseId)}/${kind}${cursor ? `?cursor=${id(cursor)}` : ''}`,
        (x: unknown): x is RowsPage<RowOf[typeof kind]> => isRowsPage(x, ROW_GUARDS[kind] as never),
        { read: true },
      ),
    decide: (caseId, body, key) =>
      call(`/api/v1/cases/${id(caseId)}/decisions`, isDecisionResponse, {
        method: 'POST', body, headers: { 'Idempotency-Key': key },
      }),
    challenge: () => call('/api/v1/step-up/challenge', isChallenge, { method: 'POST' }),
    complete: (idToken, accessToken) =>
      call('/api/v1/step-up/complete', null, { method: 'POST', body: { id_token: idToken }, token: accessToken }),
  }
}
