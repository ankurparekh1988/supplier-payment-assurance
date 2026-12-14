// The app shell: brand, service status, sign-in state and the routed pages. The server
// enforces every rule; this only shows truthfully what it answered.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError, createClient } from './api/client'
import type { Me } from './api/contracts'
import { Session, SignInRequired, type TokenSource } from './auth/session'
import type { ConfigState } from './config'
import { Announcer } from './announce'
import { CasePage } from './cases/CasePage'
import { DecisionPanel } from './cases/DecisionPanel'
import { QueuePage } from './cases/QueuePage'
import { label } from './format'
import { Loader } from './Loader'
import { Themed } from './Themed'
import { PageHeading } from './PageHeading'
import { useRoute } from './routes'
import { StatusPanel } from './status/StatusPanel'

type SignIn =
  | { kind: 'checking' }
  | { kind: 'signed-out'; note?: string }
  | { kind: 'needs-session'; note?: string }
  | { kind: 'signed-in'; me: Me; account: string }
  | { kind: 'refused'; text: string }

const REFUSALS: Record<string, string> = {
  tenant_required: "You belong to several organisations; choosing one isn't available yet.",
  forbidden: "Your role can't use this service.",
  unauthenticated: 'Sign in to continue.',
}

type Props = { source: TokenSource | null; config: ConfigState['kind'] }

export function App({ source, config }: Props) {
  // One session per mounted app; mutated only by sign-in events, never during render.
  const sessionRef = useRef<Session | null>(null)
  sessionRef.current ??= new Session()
  const session = sessionRef.current
  const client = useMemo(() => (source ? createClient(session, source) : null), [session, source])
  const [signIn, setSignIn] = useState<SignIn>({ kind: 'checking' })
  const busy = useRef(false)
  // Leaving a page abandons its reads: an answer for the old page never lands on the new one.
  // The bump runs in the hashchange handler, before the new page renders and starts its own reads.
  const { route, changes } = useRoute(() => session.bump('route'))

  // Signs in to the API. With start set, first begins a server session: fetch the nonce and
  // sign in carrying it. The product leaves the page for that and the proof comes back on
  // the next load; the test source hands it back directly.
  const load = useCallback(
    async (start = false): Promise<void> => {
      if (source === null || client === null) return
      if (start) {
        setSignIn({ kind: 'checking' })
        try {
          const { nonce } = await client.challenge()
          const proof = await source.startSession(nonce)
          if (proof !== null) await client.complete(proof.idToken, proof.accessToken)
        } catch {
          return setSignIn({ kind: 'needs-session', note: "Sign-in couldn't finish. Try again." })
        }
      }
      const account = await source.account()
      if (account === null) return setSignIn({ kind: 'signed-out' })
      try {
        const me = await client.me()
        session.account = account
        setSignIn({ kind: 'signed-in', me, account })
      } catch (error) {
        if (error instanceof SignInRequired) return setSignIn({ kind: 'signed-out' })
        const code = error instanceof ApiError ? error.code : 'unexpected'
        if (code === 'stale') return
        if (code === 'reauth_required' || code === 'unauthenticated') {
          // Back from the session redirect: finish it.
          const proof = source.takeSessionProof()
          if (proof !== null) {
            try {
              await client.complete(proof.idToken, proof.accessToken)
            } catch {
              return setSignIn({ kind: 'needs-session', note: "Sign-in couldn't finish. Try again." })
            }
            return load()
          }
          // Straight after a sign-in, start the session without asking again.
          if (source.takeFreshSignIn()) return load(true)
          return setSignIn({ kind: 'needs-session' })
        }
        setSignIn({ kind: 'refused', text: REFUSALS[code] ?? "The service couldn't confirm your sign-in. Try again later." })
      }
    },
    [client, session, source],
  )

  useEffect(() => {
    void load()
  }, [load])

  const startSignIn = (): void => {
    if (source === null || busy.current) return
    busy.current = true
    source
      .signIn()
      .then(() => load(), () => setSignIn({ kind: 'signed-out', note: 'Sign-in was cancelled.' }))
      .finally(() => (busy.current = false))
  }

  const continueSignIn = (): void => {
    if (busy.current) return
    busy.current = true
    void load(true).finally(() => (busy.current = false))
  }

  const signOut = (): void => {
    session.bump('sign-out')
    session.account = null
    setSignIn({ kind: 'signed-out' })
    void source?.signOut()
  }

  return (
    <Themed>
    <Announcer>
    <div className="shell">
      {/* The hash is the route, so the skip link moves focus itself instead of linking to #main. */}
      <a
        className="skip-link"
        href="#main"
        onClick={(event) => {
          event.preventDefault()
          document.getElementById('main')?.focus()
        }}
      >
        Skip to main content
      </a>
      <header className="brand">
        <div>
          <p className="brand-company">Brackenford Assurance</p>
          <p className="brand-title">Supplier Payment Assurance</p>
          <p className="tagline">Detect risk. Verify evidence. Protect payments.</p>
        </div>
        {signIn.kind === 'signed-in' && (
          <nav aria-label="Account" className="account">
            <span className="avatar" aria-hidden="true">
              {initials(source?.displayName() ?? null)}
            </span>
            <span className="who">
              <span className="visually-hidden">Signed in as </span>
              <span className="who-name">{source?.displayName() ?? 'Signed in'}</span>
              <span className="who-role">
                {signIn.me.roles.map((r) => label('role', r)).join(', ')}
                {signIn.me.tenant_name !== null && <> · {signIn.me.tenant_name}</>}
              </span>
            </span>
            <button type="button" className="quiet" onClick={signOut}>
              Sign out
            </button>
          </nav>
        )}
      </header>

      <main id="main" tabIndex={-1}>
        {config === 'absent' && <Notice heading="Case review">Sign-in isn't set up for this deployment.</Notice>}
        {config === 'invalid' && <Notice heading="Case review">Sign-in is misconfigured for this deployment.</Notice>}
        {config === 'ready' && signIn.kind === 'checking' && <Loader label="Checking your sign-in" />}
        {config === 'ready' && signIn.kind === 'signed-out' && (
          <Notice heading="Case review">
            {signIn.note && <span className="note">{signIn.note} </span>}
            Sign in with your organisation's Microsoft account to review cases.{' '}
            <button type="button" onClick={startSignIn}>
              Sign in
            </button>
          </Notice>
        )}
        {config === 'ready' && signIn.kind === 'needs-session' && (
          <Notice heading="Case review">
            {signIn.note ?? 'Your session has ended. Sign in again to continue.'}{' '}
            <button type="button" onClick={continueSignIn}>
              Sign in again
            </button>
          </Notice>
        )}
        {config === 'ready' && signIn.kind === 'refused' && <Notice heading="Case review">{signIn.text}</Notice>}
        {signIn.kind === 'signed-in' && client !== null && route.kind === 'queue' && (
          <QueuePage key={`${route.limit}`} client={client} focus={changes > 0} limit={route.limit} />
        )}
        {signIn.kind === 'signed-in' && client !== null && route.kind === 'case' && (
          <CasePage
            key={route.id}
            client={client}
            id={route.id}
            me={signIn.me}
            focus={changes > 0}
            decision={({ detail, settle }) =>
              source !== null && (
                <DecisionPanel
                  key={`${detail.case.version}-${detail.case.revision_no}`}
                  client={client}
                  source={source}
                  account={signIn.account}
                  me={signIn.me}
                  detail={detail}
                  onOutcome={(o) =>
                    settle(
                      o.kind === 'recorded'
                        ? o.text
                        : 'Someone changed this case while you were viewing it. Here is the current case; choose again if it still applies.',
                    )
                  }
                />
              )
            }
          />
        )}
        {signIn.kind === 'signed-in' && route.kind === 'not-found' && (
          <>
            <PageHeading focus={changes > 0}>Page not found</PageHeading>
            <p>
              <a href="#/">Back to cases</a>
            </p>
          </>
        )}
        <StatusPanel />
      </main>

      <footer className="disclaimer">
        Brackenford Assurance is a fictional demonstration company. Councils named as data sources
        are not customers or endorsers.
      </footer>
    </div>
    </Announcer>
    </Themed>
  )
}

/** Up to two initials from a display name, for the account badge. */
function initials(name: string | null): string {
  if (name === null) return '·'
  const parts = name.trim().split(/\s+/).filter(Boolean)
  return parts.length === 0 ? '·' : (parts[0][0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase()
}

function Notice({ heading, children }: { heading: string; children: React.ReactNode }) {
  return (
    <section className="notice" aria-labelledby="notice-heading">
      <h1 id="notice-heading" tabIndex={-1}>
        {heading}
      </h1>
      <p>{children}</p>
    </section>
  )
}
