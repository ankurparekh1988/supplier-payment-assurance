// A9 harness: one real Entra sign-in against the local API. Shows claim presence and
// step outcomes only; tokens stay in MSAL's session cache and are never displayed.
import { createStandardPublicClientApplication, type AuthenticationResult } from '@azure/msal-browser'

type Claims = Record<string, unknown>

const results = document.getElementById('results') as HTMLTableSectionElement

function report(step: string, outcome: string): void {
  const row = results.insertRow()
  row.insertCell().textContent = step
  row.insertCell().textContent = outcome
}

function claimsOf(token: string): Claims {
  const payload = token.split('.')[1] ?? ''
  const json = atob(payload.replace(/-/g, '+').replace(/_/g, '/'))
  return JSON.parse(json) as Claims
}

const has = (claims: Claims, name: string): string => (name in claims ? 'present' : 'absent')
const same = (a: unknown, b: unknown): string =>
  a === undefined || b === undefined ? 'n/a (claim absent)' : a === b ? 'yes' : 'no'

async function call(path: string, token: string, body?: unknown): Promise<Response> {
  return fetch(path, {
    method: body === undefined && !path.endsWith('/challenge') ? 'GET' : 'POST',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

async function outcome(response: Response): Promise<string> {
  let code = ''
  try {
    code = ((await response.clone().json()) as { code?: string }).code ?? ''
  } catch {
    // 204 and non-JSON bodies have no code.
  }
  return `${response.status}${code ? ` ${code}` : ''}`
}

async function run(tenant: string, client: string, api: string): Promise<void> {
  results.replaceChildren()
  const scope = `api://${api}/access_as_user`
  const msal = await createStandardPublicClientApplication({
    auth: {
      clientId: client,
      authority: `https://login.microsoftonline.com/${tenant}`,
      redirectUri: `${window.location.origin}/`,
    },
    cache: { cacheLocation: 'sessionStorage' },
    // MSAL waits only 60 s for the pop-up by default; allow as long as the server's
    // challenge lives, so typing a password and MFA isn't rushed.
    system: { popupBridgeTimeout: 300_000 },
  })

  // 1. An ordinary sign-in.
  const first: AuthenticationResult = await msal.acquireTokenPopup({ scopes: [scope] })
  const access1 = claimsOf(first.accessToken)
  const id1 = claimsOf(first.idToken)
  for (const name of ['ver', 'scp', 'azp', 'tid', 'oid', 'sid', 'auth_time', 'idtyp']) {
    report(`access token: ${name}`, has(access1, name))
  }
  for (const name of ['sid', 'auth_time']) report(`ID token: ${name}`, has(id1, name))
  report('API /me before step-up (expect 401 reauth_required)', await outcome(await call('/api/v1/me', first.accessToken)))

  // 2. Step-up: a server nonce, then an interactive sign-in carrying it.
  const challenge = await call('/api/v1/step-up/challenge', first.accessToken)
  report('API challenge (expect 200)', await outcome(challenge))
  if (!challenge.ok) return
  const { nonce } = (await challenge.json()) as { nonce: string }
  const second = await msal.acquireTokenPopup({
    scopes: [scope],
    account: first.account ?? undefined,
    prompt: 'login',
    // MSAL v5 passes max_age only this way; the API checks auth_time itself.
    extraQueryParameters: { max_age: '0' },
    nonce,
  })
  const access2 = claimsOf(second.accessToken)
  const id2 = claimsOf(second.idToken)
  report('step-up ID token: nonce equals the challenge', id2.nonce === nonce ? 'yes' : 'no')
  report('step-up ID token: auth_time', has(id2, 'auth_time'))
  report('step-up ID token: sid', has(id2, 'sid'))
  report('sid unchanged: first access token vs step-up ID token', same(access1.sid, id2.sid))
  report('sid equal: step-up ID token vs step-up access token', same(id2.sid, access2.sid))
  report('ID auth_time moved forward on interactive sign-in',
    typeof id1.auth_time === 'number' && typeof id2.auth_time === 'number'
      ? (id2.auth_time > id1.auth_time ? 'yes' : 'no') : 'n/a (claim absent)')
  report('access auth_time moved forward on interactive sign-in',
    typeof access1.auth_time === 'number' && typeof access2.auth_time === 'number'
      ? (access2.auth_time > access1.auth_time ? 'yes' : 'no') : 'n/a (claim absent)')
  // Durations only (seconds), never the timestamps themselves.
  const gap = (later: unknown, earlier: unknown): string =>
    typeof later === 'number' && typeof earlier === 'number'
      ? `${later - earlier} s`
      : 'n/a (claim absent)'
  report('step-up: ID auth_time minus access iat', gap(id2.auth_time, access2.iat))
  report('step-up: access nbf minus access iat', gap(access2.nbf, access2.iat))
  report('step-up: access auth_time equals ID auth_time', same(access2.auth_time, id2.auth_time))
  const complete = await call('/api/v1/step-up/complete', second.accessToken, { id_token: second.idToken })
  report('API complete (expect 204)', await outcome(complete))
  const afterStepUp = await call('/api/v1/me', second.accessToken)
  report('API /me after step-up (expect 200)', await outcome(afterStepUp))
  const freshAfterStepUp = afterStepUp.ok
    ? ((await afterStepUp.json()) as { fresh_auth_at?: string }).fresh_auth_at
    : undefined

  // 3. A silent refresh must not look like a fresh sign-in.
  const third = await msal.acquireTokenSilent({
    scopes: [scope],
    account: second.account ?? undefined,
    forceRefresh: true,
  })
  const access3 = claimsOf(third.accessToken)
  report('silent refresh: access auth_time unchanged', same(access2.auth_time, access3.auth_time))
  report('silent refresh: sid unchanged', same(access2.sid, access3.sid))
  const afterRefresh = await call('/api/v1/me', third.accessToken)
  report('API /me with the refreshed token (expect 200)', await outcome(afterRefresh))
  const freshAfterRefresh = afterRefresh.ok
    ? ((await afterRefresh.json()) as { fresh_auth_at?: string }).fresh_auth_at
    : undefined
  report('silent refresh: server fresh sign-in time unchanged', same(freshAfterStepUp, freshAfterRefresh))
  report('check finished', 'yes')
}

const form = document.getElementById('settings') as HTMLFormElement
form.addEventListener('submit', (event) => {
  event.preventDefault()
  const value = (id: string): string => (document.getElementById(id) as HTMLInputElement).value.trim()
  run(value('tenant'), value('client'), value('api')).catch((error: unknown) => {
    // MSAL error codes name the failure without echoing tokens.
    const code = (error as { errorCode?: string }).errorCode ?? (error as Error).name
    report('stopped with an error', code)
  })
})
document.getElementById('clear')?.addEventListener('click', () => {
  sessionStorage.clear()
  results.replaceChildren()
})
