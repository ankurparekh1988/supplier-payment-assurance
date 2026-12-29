import { expect, test } from 'vitest'
import type { TokenSource } from '../auth/session'
import { Session } from '../auth/session'
import { ApiError, createClient } from './client'

const source: TokenSource = {
  account: async () => 'acct',
  accessToken: async () => 'token',
  signIn: async () => null,
  stepUp: async () => ({ accessToken: 't', idToken: 'i' }),
  displayName: () => null,
  takeSessionProof: () => null,
  signOut: async () => {},
}

const problem = (status: number, code: string): Response =>
  new Response(JSON.stringify({ type: 'about:blank', title: 'x', status, code }), {
    status,
    headers: { 'Content-Type': 'application/problem+json' },
  })

async function failure(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise
  } catch (error) {
    if (error instanceof ApiError) return error
    throw error
  }
  throw new Error('expected a failure')
}

test('problem+json becomes its code', async () => {
  const client = createClient(new Session(), source, async () => problem(409, 'conflict_version'))
  const error = await failure(client.detail('c'))
  expect([error.status, error.code]).toEqual([409, 'conflict_version'])
})

test('a non-JSON 502 is unexpected', async () => {
  const client = createClient(new Session(), source, async () => new Response('<html>', { status: 502 }))
  expect((await failure(client.detail('c'))).code).toBe('unexpected')
})

test('a body that fails its guard is unexpected', async () => {
  const client = createClient(new Session(), source, async () => Response.json({ items: 'no' }))
  expect((await failure(client.cases({}))).code).toBe('unexpected')
})

test('a network failure is network', async () => {
  const client = createClient(new Session(), source, async () => {
    throw new TypeError('Failed to fetch')
  })
  expect((await failure(client.me())).code).toBe('network')
})

test('a response from before sign-out is stale and never resolves data', async () => {
  const session = new Session()
  let release: (r: Response) => void = () => {}
  const client = createClient(session, source, () => new Promise<Response>((resolve) => (release = resolve)))
  const pending = client.me()
  await Promise.resolve()
  session.bump('sign-out')
  release(Response.json({ tenant_id: 't', roles: [], engagement: null, fresh_auth_at: null }))
  expect((await failure(pending)).code).toBe('stale')
})

test('requests carry the bearer token, no-store and the decision key', async () => {
  const seen: { url: string; init: RequestInit }[] = []
  const client = createClient(new Session(), source, async (url, init) => {
    seen.push({ url: String(url), init: init ?? {} })
    return problem(401, 'step_up_required')
  })
  await failure(client.decide('c1', { decision: 'NOT_DUPLICATE', expected_version: 2, revision_no: 1 }, 'k1', client.scope()))
  const [{ url, init }] = seen
  const headers = new Headers(init.headers)
  expect(url).toBe('/api/v1/cases/c1/decisions')
  expect(init.method).toBe('POST')
  expect(init.cache).toBe('no-store')
  expect(headers.get('Authorization')).toBe('Bearer token')
  expect(headers.get('Idempotency-Key')).toBe('k1')
  expect(JSON.parse(String(init.body))).toEqual({ decision: 'NOT_DUPLICATE', expected_version: 2, revision_no: 1 })
})

test('case filters and limit go to the query string', async () => {
  const urls: string[] = []
  const client = createClient(new Session(), source, async (url) => {
    urls.push(String(url))
    return Response.json({ items: [], next_cursor: null, generation: null, total: 0 })
  })
  await client.cases({ status: ['REVIEW_REQUIRED', 'INCOMPLETE'], severity: 'HIGH', limit: 1, cursor: 'abc' })
  expect(urls[0]).toBe('/api/v1/cases?status=REVIEW_REQUIRED&status=INCOMPLETE&severity=HIGH&limit=1&cursor=abc')
  await client.cases({ q: 'acme & sons', source: 'leeds-spending' })
  expect(urls[1]).toBe('/api/v1/cases?q=acme+%26+sons&source=leeds-spending')
  // A numbered page's offset; the first page sends none.
  await client.cases({ limit: 20, offset: 40 })
  await client.cases({ limit: 20, offset: 0 })
  expect(urls.slice(2)).toEqual(['/api/v1/cases?limit=20&offset=40', '/api/v1/cases?limit=20'])
})

test('a read refused for an ended session says so; the sign-in check and decisions handle it themselves', async () => {
  let ended = 0
  const client = createClient(new Session(), source, async () => problem(401, 'reauth_required'), () => (ended += 1))
  await expect(client.cases({})).rejects.toMatchObject({ code: 'reauth_required' })
  await expect(client.rows('c', 'members')).rejects.toMatchObject({ code: 'reauth_required' })
  expect(ended).toBe(2)
  await expect(client.me()).rejects.toBeInstanceOf(ApiError)
  await expect(client.decide('c', { decision: 'NOT_DUPLICATE', expected_version: 1, revision_no: 1 }, 'k', client.scope())).rejects.toBeInstanceOf(ApiError)
  expect(ended).toBe(2)
})

test('keepAlive asks the server for the session, counts as activity, and a refusal ends the session', async () => {
  const session = new Session()
  const seen: string[] = []
  let status = 200
  let ended = 0
  const client = createClient(session, source, async (path) => {
    seen.push(path)
    return status === 200 ? Response.json({}) : problem(status, 'reauth_required')
  }, () => (ended += 1))
  await client.keepAlive()
  expect(seen).toEqual(['/api/v1/me'])
  expect(session.lastActive).toBeGreaterThan(0)
  status = 401
  await failure(client.keepAlive())
  expect(ended).toBe(1)
})

test('only an answered request counts as activity, as the server counts it', async () => {
  const session = new Session()
  let status = 200
  const client = createClient(session, source, async () => (status === 200 ? Response.json({}) : problem(status, 'unexpected')))
  expect(session.lastActive).toBe(0)
  await client.keepAlive()
  const first = session.lastActive
  expect(first).toBeGreaterThan(0)
  // A refused request never extends the server session, so it isn't activity here either.
  status = 500
  await failure(client.keepAlive())
  expect(session.lastActive).toBe(first)
})

test('a sign-in nonce is asked for before anyone is signed in: no token, account or tenant', async () => {
  const sent: RequestInit[] = []
  const nobody: TokenSource = { ...source, account: async () => null, accessToken: () => Promise.reject(new Error('no token')) }
  const session = new Session()
  const client = createClient(session, nobody, async (path, init) => {
    expect(path).toBe('/api/v1/sign-in/nonce')
    sent.push(init!)
    return Response.json({ nonce: 'n', expires_in: 600 })
  })
  expect(await client.signInNonce()).toEqual({ nonce: 'n', expires_in: 600 })
  expect(sent[0].method).toBe('POST')
  expect(sent[0].headers).toBeUndefined()
  expect(session.lastActive).toBe(0)
})

test('a refused or malformed sign-in nonce is an error', async () => {
  const refused = createClient(new Session(), source, async () => problem(503, 'service_unavailable'))
  expect((await failure(refused.signInNonce())).code).toBe('service_unavailable')
  const malformed = createClient(new Session(), source, async () => Response.json({ nonce: 7 }))
  expect((await failure(malformed.signInNonce())).code).toBe('unexpected')
})

test("a step-up challenge doesn't count as activity: the server issues it without touching the session", async () => {
  const session = new Session()
  const client = createClient(session, source, async () => Response.json({ nonce: 'n', expires_in: 300 }))
  await client.challenge()
  await client.challenge()
  expect(session.lastActive).toBe(0)
})

/** A session pinned to one account and tenant, as after sign-in. */
function pinned(): Session {
  const session = new Session()
  session.account = 'acct'
  session.tenant = 'tenant-a'
  return session
}

test('every protected request names the pinned tenant, including step-up and decisions', async () => {
  const tenants: (string | null)[] = []
  const client = createClient(pinned(), source, async (_, init) => {
    tenants.push(new Headers(init?.headers).get('X-Tenant'))
    return problem(500, 'unexpected')
  })
  const scope = client.scope()
  await failure(client.me())
  await failure(client.cases({}))
  await failure(client.detail('c'))
  await failure(client.rows('c', 'decisions'))
  await failure(client.challenge())
  await failure(client.complete('id', 'access', scope))
  await failure(client.decide('c', { decision: 'NOT_DUPLICATE', expected_version: 1, revision_no: 1 }, 'k', scope))
  expect(tenants).toEqual(Array(7).fill('tenant-a'))
})

test('before sign-in pins a tenant, requests name none and the server resolves the membership', async () => {
  const tenants: (string | null)[] = []
  const client = createClient(new Session(), source, async (_, init) => {
    tenants.push(new Headers(init?.headers).get('X-Tenant'))
    return Response.json({ nonce: 'n', expires_in: 300 })
  })
  await client.challenge()
  expect(tenants).toEqual([null])
})

test('a request is never sent for another account: the scope ends instead', async () => {
  let sent = 0
  const ended: string[] = []
  const other: TokenSource = { ...source, account: async () => 'someone-else' }
  const client = createClient(pinned(), other, async () => {
    sent += 1
    return Response.json({})
  }, (why) => ended.push(why))
  expect((await failure(client.detail('c'))).code).toBe('scope_changed')
  expect((await failure(client.decide('c', { decision: 'NOT_DUPLICATE', expected_version: 1, revision_no: 1 }, 'k', client.scope()))).code).toBe('scope_changed')
  expect(sent).toBe(0)
  expect(ended).toEqual(['scope', 'scope'])
})

test('a decision made under another account, tenant or epoch is never sent', async () => {
  let sent = 0
  const session = pinned()
  const client = createClient(session, source, async () => {
    sent += 1
    return Response.json({})
  })
  const body = { decision: 'NOT_DUPLICATE', expected_version: 1, revision_no: 1 }
  const scope = client.scope()
  for (const changed of [{ ...scope, tenant: 'tenant-b' }, { ...scope, account: 'other' }, { ...scope, epoch: scope.epoch + 1 }]) {
    expect((await failure(client.decide('c', body, 'k', changed))).code).toBe('scope_changed')
    expect((await failure(client.complete('id', 'access', changed))).code).toBe('scope_changed')
  }
  expect(sent).toBe(0)
})

test("a keep-alive the pinned tenant refuses outright ends the scope: the membership is gone", async () => {
  for (const [status, code] of [[404, 'not_found'], [403, 'forbidden']] as const) {
    const ended: string[] = []
    const client = createClient(pinned(), source, async () => problem(status, code), (why) => ended.push(why))
    expect((await failure(client.keepAlive())).code).toBe('scope_changed')
    expect(ended).toEqual(['scope'])
  }
})

test("before a tenant is pinned, a refused /me is left to the sign-in check", async () => {
  const ended: string[] = []
  const client = createClient(new Session(), source, async () => problem(403, 'forbidden'), (why) => ended.push(why))
  expect((await failure(client.me())).code).toBe('forbidden')
  expect(ended).toEqual([])
})

test('a not-found that the pinned tenant itself no longer answers ends the scope', async () => {
  const ended: string[] = []
  let member = true
  const client = createClient(pinned(), source, async (path) => {
    if (path === '/api/v1/me') return member ? Response.json({}) : problem(404, 'not_found')
    return problem(404, 'not_found')
  }, (why) => ended.push(why))
  // A case that isn't there, in a tenant that still is: only the case is missing.
  await failure(client.detail('c'))
  await new Promise((r) => setTimeout(r, 0))
  expect(ended).toEqual([])
  // The membership moved: the old tenant is refused, never swapped for another.
  member = false
  await failure(client.detail('c'))
  await new Promise((r) => setTimeout(r, 0))
  expect(ended).toEqual(['scope'])
})

const queued = { case_id: 'c1', state: 'QUEUED', run_no: 1, reason_code: null, replayed: false }

test('an investigation request carries its key; reading one never posts', async () => {
  const seen: { url: string; init: RequestInit }[] = []
  const client = createClient(new Session(), source, async (url, init) => {
    seen.push({ url: String(url), init: init ?? {} })
    return Response.json(init?.method === 'POST' ? queued : { ...queued, content: null, current: null, draft: null, requested_at: null, requested_by_you: null })
  })
  await client.requestInvestigation('c1', 'k1')
  await client.investigation('c1')
  expect(seen.map((r) => [r.init.method, r.url])).toEqual([
    ['POST', '/api/v1/cases/c1/investigation'],
    ['GET', '/api/v1/cases/c1/investigation'],
  ])
  expect((seen[0].init.headers as Record<string, string>)['Idempotency-Key']).toBe('k1')
  expect((seen[1].init.headers as Record<string, string>)['Idempotency-Key']).toBeUndefined()
})

test('an investigation request refused for an ended session ends it, and is not sent again', async () => {
  const ended: string[] = []
  let sent = 0
  const client = createClient(new Session(), source, async () => {
    sent += 1
    return problem(401, 'reauth_required')
  }, (why) => ended.push(why))
  expect((await failure(client.requestInvestigation('c1', 'k1'))).code).toBe('reauth_required')
  expect([ended, sent]).toEqual([['ended'], 1])
})
