import { expect, test } from 'vitest'
import type { TokenSource } from '../auth/session'
import { Session } from '../auth/session'
import { ApiError, createClient } from './client'

const source: TokenSource = {
  account: async () => 'acct',
  accessToken: async () => 'token',
  signIn: async () => {},
  stepUp: async () => ({ accessToken: 't', idToken: 'i' }),
  displayName: () => null,
  startSession: async () => null,
  takeSessionProof: () => null,
  takeFreshSignIn: () => false,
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
  await failure(client.decide('c1', { decision: 'NOT_DUPLICATE', expected_version: 2, revision_no: 1 }, 'k1'))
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
  await expect(client.decide('c', { decision: 'NOT_DUPLICATE', expected_version: 1, revision_no: 1 }, 'k')).rejects.toBeInstanceOf(ApiError)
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
  const client = createClient(session, source, async () => (status === 200 ? Response.json({ nonce: 'n', expires_in: 300 }) : problem(status, 'reauth_required')))
  expect(session.lastActive).toBe(0)
  await client.challenge()
  const first = session.lastActive
  expect(first).toBeGreaterThan(0)
  // A refused request never extends the server session, so it isn't activity here either.
  status = 401
  await failure(client.challenge())
  expect(session.lastActive).toBe(first)
})
