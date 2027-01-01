// The app: a sign-in card until signed in, then the dashboard shell and the routed pages. The server
// enforces every rule; this only shows truthfully what it answered.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { ApiError, createClient } from './api/client'
import type { Me } from './api/contracts'
import { checkEvery, idleStep } from './auth/idle'
import { Session, type SessionProof, SignInRequired, type TokenSource } from './auth/session'
import type { ConfigState } from './config'
import { Announcer } from './announce'
import { AnomalyCasePage } from './cases/AnomalyCasePage'
import { AnomalyDecisionPanel } from './cases/AnomalyDecisionPanel'
import { AnomalyQueuePage } from './cases/AnomalyQueuePage'
import { CasePage } from './cases/CasePage'
import { DecisionPanel } from './cases/DecisionPanel'
import { QueuePage } from './cases/QueuePage'
import { ScreeningCasePage } from './cases/ScreeningCasePage'
import { ScreeningDecisionPanel } from './cases/ScreeningDecisionPanel'
import { ScreeningQueuePage } from './cases/ScreeningQueuePage'
import { label, organisationName } from './format'
import { Loader } from './Loader'
import { Themed } from './Themed'
import Avatar from '@mui/material/Avatar'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Divider from '@mui/material/Divider'
import Popover from '@mui/material/Popover'
import Typography from '@mui/material/Typography'
import { type Area, AppShell } from './layout/AppShell'
import { MicrosoftLogo } from './layout/icons'
import { SignInCard, SignInLayout } from './layout/SignInLayout'
import { PageContainer } from './PageContainer'
import { parseRoute, type Route, useRoute } from './routes'

/** The nav area a route sits in, and whether it is that area's list or a page inside it. */
const AREA: Partial<Record<Route['kind'], { area: Area; page: 'list' | 'item' }>> = {
  queue: { area: 'recovery', page: 'list' },
  case: { area: 'recovery', page: 'item' },
  screening: { area: 'screening', page: 'list' },
  'screening-case': { area: 'screening', page: 'item' },
  anomalies: { area: 'recovery', page: 'list' },
  'anomaly-case': { area: 'recovery', page: 'item' },
}

const CHANGED_TEXT = 'Someone changed this case while you were viewing it. Here is the current case; choose again if it still applies.'
const MOVED_TEXT = "We couldn't confirm your decision, and the case has changed since. Here is the current case and its decision history."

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

const SCOPE_CHANGED = 'Your account or organisation changed, so this page was closed. Sign in again to continue.'

// Input that counts as the person being there; a passive listener only stamps the time.
const INPUT = ['pointerdown', 'pointermove', 'keydown', 'wheel', 'scroll', 'touchstart'] as const

export function App({ source, config }: Props) {
  // One session per mounted app; mutated only by sign-in events, never during render.
  const sessionRef = useRef<Session | null>(null)
  sessionRef.current ??= new Session()
  const session = sessionRef.current
  const [signIn, setSignIn] = useState<SignIn>({ kind: 'checking' })
  // A read refused for an ended session (the idle limit, or a newer sign-in elsewhere) asks
  // for sign-in again instead of leaving a page that can't load. A changed account, or a
  // tenant that no longer answers, drops the page's data and pinned scope: only a deliberate
  // sign-in may open another.
  const client = useMemo(
    () =>
      source
        ? createClient(session, source, fetch, (why) => {
            if (why === 'scope') {
              session.bump('account')
              setSignIn({ kind: 'needs-session', note: SCOPE_CHANGED })
              return
            }
            session.bump('reauth')
            setSignIn((s) => (s.kind === 'signed-in' ? { kind: 'needs-session' } : s))
          })
        : null,
    [session, source],
  )
  const busy = useRef(false)
  // The sign-in being finished: a second check that starts meanwhile waits for it, instead of
  // reporting that there is no session yet (React runs effects twice in development).
  const finishing = useRef<Promise<void> | null>(null)
  // Leaving a page abandons its reads: an answer for the old page never lands on the new one.
  // The bump runs in the hashchange handler, before the new page renders and starts its own reads.
  const { route, changes } = useRoute(() => session.bump('route'))

  // Checks who is signed in to the API. Back from signing in, the proof first starts the
  // session: from the redirect it returned by, or handed over directly by the test source.
  const load = useCallback(
    async (direct: SessionProof | null = null): Promise<void> => {
      if (source === null || client === null) return
      const proof = direct ?? source.takeSessionProof()
      if (proof !== null) finishing.current = client.complete(proof.idToken, proof.accessToken)
      if (finishing.current !== null) {
        try {
          await finishing.current
        } catch (error) {
          const code = error instanceof ApiError ? error.code : 'unexpected'
          if (code === 'tenant_required' || code === 'forbidden') return setSignIn({ kind: 'refused', text: REFUSALS[code] })
          return setSignIn({ kind: 'needs-session', note: "Sign-in couldn't finish. Try again." })
        }
      }
      const account = await source.account()
      if (account === null) return setSignIn({ kind: 'signed-out' })
      try {
        const me = await client.me()
        session.account = account
        session.tenant = me.tenant_id
        setSignIn({ kind: 'signed-in', me, account })
      } catch (error) {
        if (error instanceof SignInRequired) return setSignIn({ kind: 'signed-out' })
        const code = error instanceof ApiError ? error.code : 'unexpected'
        // The client has already replaced the page with sign-in (a changed account, or the
        // pinned tenant refused): never fall back to another organisation.
        if (code === 'scope_changed') return
        // A page change during the check abandons it; the person is still signing in, so check again.
        if (code === 'stale') return session.reason === 'route' ? load() : undefined
        if (code === 'reauth_required' || code === 'unauthenticated') return setSignIn({ kind: 'needs-session' })
        setSignIn({ kind: 'refused', text: REFUSALS[code] ?? "The service couldn't confirm your sign-in. Try again later." })
      }
    },
    [client, session, source],
  )

  useEffect(() => {
    void load()
  }, [load])

  // Whenever the sign-in screen shows, the next sign-in opens the case list and the person
  // chooses where to go from there. Replaced, so Back doesn't return to the old page.
  const atSignIn = signIn.kind === 'signed-out' || signIn.kind === 'needs-session'
  useEffect(() => {
    if (atSignIn && parseRoute(window.location.hash).kind !== 'queue') window.location.replace('#/')
  }, [atSignIn])

  // A page restored from the browser's back-forward cache shows nothing protected until the
  // server confirms the session again: leaving clears it, and returning rechecks it.
  useEffect(() => {
    const leave = (event: PageTransitionEvent): void => {
      if (!event.persisted) return
      session.bump('reauth')
      flushSync(() => setSignIn((s) => (s.kind === 'signed-in' ? { kind: 'checking' } : s)))
    }
    const restore = (event: PageTransitionEvent): void => {
      if (!event.persisted) return
      session.bump('reauth')
      setSignIn({ kind: 'checking' })
      void load()
    }
    window.addEventListener('pagehide', leave)
    window.addEventListener('pageshow', restore)
    return () => {
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('pageshow', restore)
    }
  }, [load, session])

  // Past the server's idle limit with no input either, the page stops showing data it can no
  // longer refresh and asks for sign-in, without waiting for a click. Input in the meantime is
  // passed on as a keep-alive, so an active person is never signed out.
  const idleLimit = signIn.kind === 'signed-in' ? signIn.me.idle_minutes * 60_000 : null
  useEffect(() => {
    if (idleLimit === null || client === null) return
    const stamp = (): void => {
      session.lastInput = Date.now()
    }
    const options = { capture: true, passive: true }
    for (const name of INPUT) window.addEventListener(name, stamp, options)
    let pending = false
    const check = (): void => {
      const step = idleStep({ now: Date.now(), lastAnswer: session.lastActive, lastInput: session.lastInput, limit: idleLimit })
      if (step === 'sign-out') {
        session.bump('reauth')
        setSignIn({ kind: 'needs-session' })
      } else if (step === 'keep-alive' && !pending) {
        pending = true
        // A refusal is routed by the client; any other failure is retried at the next check.
        client.keepAlive().catch(() => undefined).finally(() => (pending = false))
      }
    }
    const timer = setInterval(check, checkEvery(idleLimit))
    // A tab shown again after sleep or in the background checks at once, not at the next tick.
    const shown = (): void => {
      if (document.visibilityState === 'visible') check()
    }
    document.addEventListener('visibilitychange', shown)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', shown)
      for (const name of INPUT) window.removeEventListener(name, stamp, options)
    }
  }, [idleLimit, client, session])

  // One trip: the sign-in carries the server's nonce, so it starts the session as well.
  const startSignIn = async (): Promise<void> => {
    if (source === null || client === null || busy.current) return
    busy.current = true
    // A deliberate sign-in: the server resolves the account and tenant afresh.
    session.account = null
    session.tenant = null
    finishing.current = null
    const failed = (note: string) => setSignIn((s) => ({ kind: s.kind === 'needs-session' ? s.kind : 'signed-out', note }))
    try {
      const { nonce } = await client.signInNonce()
      const proof = await source.signIn(nonce)
      await load(proof)
    } catch (error) {
      failed(error instanceof SignInRequired ? 'Sign-in was cancelled.' : "Sign-in couldn't start. Try again.")
    } finally {
      busy.current = false
    }
  }

  const signOut = (): void => {
    session.bump('sign-out')
    session.account = null
    session.tenant = null
    setSignIn({ kind: 'signed-out' })
    void source?.signOut()
  }

  const microsoft = (text: string, onClick: () => Promise<void>) => (
    <Button variant="outlined" color="inherit" size="large" fullWidth startIcon={<MicrosoftLogo />} onClick={() => void onClick()} sx={{ py: 1.5, borderColor: 'divider' }}>
      {text}
    </Button>
  )

  return (
    <Themed>
      <Announcer>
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
        {signIn.kind === 'signed-in' && client !== null ? (
          <AppShell
            current={AREA[route.kind] ?? null}
            permissions={signIn.me.permissions}
            organisation={organisationName(signIn.me.tenant_name)}
            account={
              <AccountMenu
                name={source?.displayName() ?? null}
                organisation={organisationName(signIn.me.tenant_name)}
                roles={signIn.me.roles.map((r) => label('role', r)).join(', ')}
                onSignOut={signOut}
              />
            }
          >
            {route.kind === 'queue' && <QueuePage key={`${route.limit}`} client={client} focus={changes > 0} limit={route.limit} />}
            {route.kind === 'case' && (
              <CasePage
                key={route.id}
                client={client}
                id={route.id}
                me={signIn.me}
                focus={changes > 0}
                decision={({ detail, settle, notify }) =>
                  source !== null && (
                    <DecisionPanel
                      key={`${detail.case.version}-${detail.case.revision_no}`}
                      client={client}
                      source={source}
                      account={signIn.account}
                      me={signIn.me}
                      detail={detail}
                      onNotice={notify}
                      onOutcome={(o) =>
                        o.kind === 'recorded'
                          ? settle(o.text, 'success')
                          : settle(o.kind === 'moved' ? MOVED_TEXT : CHANGED_TEXT, 'warning')
                      }
                    />
                  )
                }
              />
            )}
            {route.kind === 'anomalies' && <AnomalyQueuePage client={client} focus={changes > 0} />}
            {route.kind === 'anomaly-case' && (
              <AnomalyCasePage
                key={route.id}
                client={client}
                id={route.id}
                me={signIn.me}
                focus={changes > 0}
                decision={({ detail, settle, notify }) =>
                  source !== null && (
                    <AnomalyDecisionPanel
                      key={detail.case.version}
                      client={client}
                      source={source}
                      account={signIn.account}
                      me={signIn.me}
                      detail={detail}
                      onNotice={notify}
                      onOutcome={(o) =>
                        o.kind === 'recorded'
                          ? settle(o.text, 'success')
                          : settle(o.kind === 'moved' ? MOVED_TEXT : CHANGED_TEXT, 'warning')
                      }
                    />
                  )
                }
              />
            )}
            {route.kind === 'screening' && <ScreeningQueuePage client={client} focus={changes > 0} />}
            {route.kind === 'screening-case' && (
              <ScreeningCasePage
                key={route.id}
                client={client}
                id={route.id}
                me={signIn.me}
                focus={changes > 0}
                decision={({ detail, settle, notify }) =>
                  source !== null && (
                    <ScreeningDecisionPanel
                      key={detail.case.version}
                      client={client}
                      source={source}
                      account={signIn.account}
                      me={signIn.me}
                      detail={detail}
                      onNotice={notify}
                      onOutcome={(o) =>
                        o.kind === 'recorded'
                          ? settle(o.text, 'success')
                          : settle(o.kind === 'moved' ? MOVED_TEXT : CHANGED_TEXT, 'warning')
                      }
                    />
                  )
                }
              />
            )}
            {route.kind === 'not-found' && (
              <PageContainer title="Page not found" focus={changes > 0}>
                <p>
                  <a href="#/">Back to cases</a>
                </p>
              </PageContainer>
            )}
          </AppShell>
        ) : (
          <SignInLayout>
            {config === 'absent' && <SignInCard title="Sign-in unavailable">Sign-in isn't set up for this deployment.</SignInCard>}
            {config === 'invalid' && <SignInCard title="Sign-in unavailable">Sign-in is misconfigured for this deployment.</SignInCard>}
            {config === 'ready' && signIn.kind === 'checking' && <Loader label="Checking your sign-in" />}
            {config === 'ready' && signIn.kind === 'signed-out' && (
              <SignInCard title="Sign in to Supplier Payment Assurance" action={microsoft('Sign in with Microsoft', startSignIn)}>
                {signIn.note && <span className="note">{signIn.note} </span>}
                Use your organisation's Microsoft account to review cases.
              </SignInCard>
            )}
            {config === 'ready' && signIn.kind === 'needs-session' && (
              <SignInCard title="Your session has ended" action={microsoft('Sign in again', startSignIn)}>
                {signIn.note ?? 'Sign in again to return to your case list.'}
              </SignInCard>
            )}
            {config === 'ready' && signIn.kind === 'refused' && <SignInCard title="Access not available">{signIn.text}</SignInCard>}
          </SignInLayout>
        )}
      </Announcer>
    </Themed>
  )
}

/** The signed-in organisation and role at the top right; the popover adds the person and sign-out. */
function AccountMenu({ name, organisation, roles, onSignOut }: { name: string | null; organisation: string; roles: string; onSignOut: () => void }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null)
  return (
    <nav aria-label="Account">
      <Button
        color="inherit"
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-haspopup="dialog"
        aria-expanded={anchor !== null}
        sx={{ gap: 1.5, textAlign: 'right', px: 1, fontWeight: 400 }}
      >
        <Box component="span" sx={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', minWidth: 0 }}>
          <span className="visually-hidden">Signed in to </span>
          <Box component="span" sx={{ fontWeight: 600, fontSize: '14px', lineHeight: '20px' }}>
            {organisation}
          </Box>
          <Box component="span" sx={{ color: 'text.secondary', fontSize: '12px', lineHeight: '16px'}}>
            {roles}
          </Box>
        </Box>
        <Avatar sx={{ width: 32, height: 32, bgcolor: 'primary.main', color: 'primary.contrastText', fontSize: '12px', fontWeight: 600 }}>
          {initials(name)}
        </Avatar>
      </Button>
      <Popover
        open={anchor !== null}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
        slotProps={{ paper: { role: 'dialog', 'aria-label': 'Account', variant: 'outlined', elevation: 0, sx: { width: 300, mt: 1 } } }}
      >
        <Box sx={{ p: 2 }}>
          <Typography sx={{ fontWeight: 600 }} noWrap>
            {name ?? 'Signed in'}
          </Typography>
          <Typography className="caption">
            {roles} · {organisation}
          </Typography>
        </Box>
        <Divider />
        <Box sx={{ display: 'flex', justifyContent: 'flex-end', p: 1.5 }}>
          <Button
            variant="outlined"
            size="small"
            onClick={() => {
              setAnchor(null)
              onSignOut()
            }}
          >
            Sign out
          </Button>
        </Box>
      </Popover>
    </nav>
  )
}

/** Up to two initials from a display name, for the account badge. */
function initials(name: string | null): string {
  if (name === null) return '·'
  const parts = name.trim().split(/\s+/).filter(Boolean)
  return parts.length === 0 ? '·' : (parts[0][0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase()
}
