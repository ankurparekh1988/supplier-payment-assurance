// The fetch wrapper for the case and identity API. problem+json becomes ApiError with the
// server's code; a shape the guards reject is 'unexpected'; an answer from an older
// session epoch is 'stale' and never reaches the caller as data. Once sign-in pins an account
// and tenant, every request names the tenant and is sent only for that account.
import type { Session, TokenSource } from '../auth/session'
import {
  type CaseDetail, type CasePage, type Challenge, type DecisionResponse, type Me, type RowsPage,
  type TenantSummary, isCaseDetail, isCasePage, isChallenge, isDecisionResponse, isDecisionRow,
  isFlagRow, isLinkRow, isMe, isMemberRow, isProblem, isRowsPage, isTenantSummary,
  type DecisionRow, type FlagRow, type LinkRow, type MemberRow,
  type Investigation, type InvestigationState, isInvestigation, isInvestigationState,
  type ScreeningDecisionResponse, type ScreeningDetail, type ScreeningPage, type ScreeningStatus,
  isScreeningDecisionResponse, isScreeningDetail, isScreeningPage,
  type AnomalyDecisionCode, type AnomalyDecisionResponse, type AnomalyDetail, type AnomalyPage, type AnomalyStatus,
  isAnomalyDecisionResponse, isAnomalyDetail, isAnomalyPage,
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
export type ScreeningDecisionBody = { decision: 'CONFIRMED' | 'FALSE_POSITIVE'; comment: string; expected_version: number }
export type ScreeningQuery = { status?: ScreeningStatus[]; limit?: number; offset?: number }
export type AnomalyDecisionBody = { decision: AnomalyDecisionCode; expected_version: number }
export type AnomalyQuery = { status?: AnomalyStatus[]; kind?: string; severity?: string; limit?: number; cursor?: string }
/** Who an operation was made for: the session epoch, account and tenant at the time. */
export type Scope = { epoch: number; account: string | null; tenant: string | null }
/** Why the page's sign-in no longer holds: the session ended, or the account or tenant changed. */
export type EndReason = 'ended' | 'scope'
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
  investigation(id: string): Promise<Investigation>
  /** Queue an investigation; repeating a key returns the one it already made. */
  requestInvestigation(id: string, key: string): Promise<InvestigationState>
  /** Sent only while the session is still the scope the decision was made in. */
  decide(id: string, body: DecisionBody, key: string, scope: Scope): Promise<DecisionResponse>
  screeningCases(q: ScreeningQuery): Promise<ScreeningPage>
  screeningDetail(id: string): Promise<ScreeningDetail>
  /** Sent only while the session is still the scope the decision was made in. */
  decideScreening(id: string, body: ScreeningDecisionBody, key: string, scope: Scope): Promise<ScreeningDecisionResponse>
  anomalyCases(q: AnomalyQuery): Promise<AnomalyPage>
  anomalyDetail(id: string): Promise<AnomalyDetail>
  /** Sent only while the session is still the scope the decision was made in. */
  decideAnomaly(id: string, body: AnomalyDecisionBody, key: string, scope: Scope): Promise<AnomalyDecisionResponse>
  /** The nonce a sign-in carries; asked for before anyone is signed in. */
  signInNonce(): Promise<Challenge>
  challenge(): Promise<Challenge>
  /** Finish a sign-in; with a scope, only while the session is still that scope. */
  complete(idToken: string, accessToken: string, scope?: Scope): Promise<void>
  /** The current epoch, account and tenant, to bind an operation to. */
  scope(): Scope
}

type Fetch = (input: string, init?: RequestInit) => Promise<Response>

const ME = '/api/v1/me'

/**
 * Build the client over one session and token source.
 *
 * onSessionEnded('ended') runs when a read of cases, an investigation request or a keep-alive is refused because the
 * server session ended; the sign-in check (me, challenge, complete) and decisions handle that
 * answer themselves. onSessionEnded('scope') runs when the signed-in account changed, or the
 * pinned tenant no longer answers: the page must not carry on as someone or somewhere else.
 */
export function createClient(
  session: Session,
  source: TokenSource,
  fetchImpl: Fetch = fetch,
  onSessionEnded?: (why: EndReason) => void,
): ApiClient {
  const scope = (): Scope => ({ epoch: session.epoch, account: session.account, tenant: session.tenant })
  const sameScope = (s: Scope): boolean => s.epoch === session.epoch && s.account === session.account && s.tenant === session.tenant
  const scopeLost = (): ApiError => {
    onSessionEnded?.('scope')
    return new ApiError('scope_changed', 0)
  }

  async function call<T>(
    path: string,
    guard: ((x: unknown) => x is T) | null,
    init: {
      method?: string
      body?: unknown
      headers?: Record<string, string>
      token?: string
      read?: true
      /** False for a request the server answers without touching the session. */
      touches?: false
      /** Send only while the session is still this scope. */
      scope?: Scope
    } = {},
  ): Promise<T> {
    if (init.scope !== undefined && !sameScope(init.scope)) throw new ApiError('scope_changed', 0)
    const epoch = session.epoch
    const signal = session.signal
    const tenant = session.tenant
    const stale = (): boolean => session.epoch !== epoch
    const token = init.token ?? (await source.accessToken())
    // Checked after the token: the token source may have moved to another account.
    if (session.account !== null && (await source.account()) !== session.account) throw scopeLost()
    if (stale() || (init.scope !== undefined && !sameScope(init.scope))) throw new ApiError(stale() ? 'stale' : 'scope_changed', 0)
    let response: Response
    try {
      response = await fetchImpl(path, {
        method: init.method ?? 'GET',
        cache: 'no-store',
        signal,
        headers: {
          Authorization: `Bearer ${token}`,
          ...(tenant === null ? {} : { 'X-Tenant': tenant }),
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
    // An answered request extended the server session; a refused one, or a challenge (issued
    // without a session), never does.
    if (response.ok && init.touches !== false) session.lastActive = Date.now()
    if (!response.ok) {
      const code = isProblem(body) ? body.code : 'unexpected'
      // /me under the pinned tenant refused outright: the membership is gone, whichever
      // request asked (the sign-in check, a keep-alive, or a check after a not-found).
      if (path === ME && tenant !== null && (code === 'not_found' || code === 'forbidden')) throw scopeLost()
      if (init.read && (code === 'reauth_required' || code === 'unauthenticated')) onSessionEnded?.('ended')
      // A pinned tenant the person no longer belongs to answers not-found, like a missing
      // case; asking /me under the same tenant tells them apart.
      if (code === 'not_found' && tenant !== null) void call(ME, null).catch(() => undefined)
      throw new ApiError(code, response.status)
    }
    if (guard === null) return undefined as T
    if (!guard(body)) throw new ApiError('unexpected', response.status)
    return body
  }

  // Nobody is signed in yet, so this names no account or tenant and touches no session.
  const signInNonce = async (): Promise<Challenge> => {
    let response: Response
    try {
      response = await fetchImpl('/api/v1/sign-in/nonce', { method: 'POST', cache: 'no-store' })
    } catch {
      throw new ApiError('network', 0)
    }
    const body: unknown = await response.json().catch(() => undefined)
    if (!response.ok) throw new ApiError(isProblem(body) ? body.code : 'unexpected', response.status)
    if (!isChallenge(body)) throw new ApiError('unexpected', response.status)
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
    me: () => call(ME, isMe),
    keepAlive: () => call(ME, null, { read: true }),
    summary: () => call('/api/v1/cases/summary', isTenantSummary, { read: true }),
    cases: (q) => call(`/api/v1/cases${query(q)}`, isCasePage, { read: true }),
    detail: (caseId) => call(`/api/v1/cases/${id(caseId)}`, isCaseDetail, { read: true }),
    rows: (caseId, kind, cursor) =>
      call(
        `/api/v1/cases/${id(caseId)}/${kind}${cursor ? `?cursor=${id(cursor)}` : ''}`,
        (x: unknown): x is RowsPage<RowOf[typeof kind]> => isRowsPage(x, ROW_GUARDS[kind] as never),
        { read: true },
      ),
    investigation: (caseId) => call(`/api/v1/cases/${id(caseId)}/investigation`, isInvestigation, { read: true }),
    // An ended session ends the page as it does for a read: nothing is sent after signing in.
    requestInvestigation: (caseId, key) =>
      call(`/api/v1/cases/${id(caseId)}/investigation`, isInvestigationState, {
        method: 'POST', headers: { 'Idempotency-Key': key }, read: true,
      }),
    decide: (caseId, body, key, s) =>
      call(`/api/v1/cases/${id(caseId)}/decisions`, isDecisionResponse, {
        method: 'POST', body, headers: { 'Idempotency-Key': key }, scope: s,
      }),
    screeningCases: (q) => {
      const params = new URLSearchParams()
      for (const s of q.status ?? []) params.append('status', s)
      if (q.limit !== undefined) params.set('limit', String(q.limit))
      if (q.offset) params.set('offset', String(q.offset))
      const text = params.toString()
      return call(`/api/v1/cases/screening${text ? `?${text}` : ''}`, isScreeningPage, { read: true })
    },
    screeningDetail: (caseId) => call(`/api/v1/cases/screening/${id(caseId)}`, isScreeningDetail, { read: true }),
    decideScreening: (caseId, body, key, s) =>
      call(`/api/v1/cases/screening/${id(caseId)}/decisions`, isScreeningDecisionResponse, {
        method: 'POST', body, headers: { 'Idempotency-Key': key }, scope: s,
      }),
    anomalyCases: (q) => {
      const params = new URLSearchParams()
      for (const s of q.status ?? []) params.append('status', s)
      if (q.kind) params.set('kind', q.kind)
      if (q.severity) params.set('severity', q.severity)
      if (q.limit !== undefined) params.set('limit', String(q.limit))
      if (q.cursor) params.set('cursor', q.cursor)
      const text = params.toString()
      return call(`/api/v1/cases/anomalies${text ? `?${text}` : ''}`, isAnomalyPage, { read: true })
    },
    anomalyDetail: (caseId) => call(`/api/v1/cases/anomalies/${id(caseId)}`, isAnomalyDetail, { read: true }),
    decideAnomaly: (caseId, body, key, s) =>
      call(`/api/v1/cases/anomalies/${id(caseId)}/decisions`, isAnomalyDecisionResponse, {
        method: 'POST', body, headers: { 'Idempotency-Key': key }, scope: s,
      }),
    signInNonce,
    challenge: () => call('/api/v1/step-up/challenge', isChallenge, { method: 'POST', touches: false }),
    complete: (idToken, accessToken, s) =>
      call('/api/v1/step-up/complete', null, { method: 'POST', body: { id_token: idToken }, token: accessToken, scope: s }),
    scope,
  }
}
