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
import AppBar from '@mui/material/AppBar'
import Avatar from '@mui/material/Avatar'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Container from '@mui/material/Container'
import Divider from '@mui/material/Divider'
import Menu from '@mui/material/Menu'
import MenuItem from '@mui/material/MenuItem'
import Paper from '@mui/material/Paper'
import Toolbar from '@mui/material/Toolbar'
import Typography from '@mui/material/Typography'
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
        <AppBar position="static" color="inherit" elevation={0} sx={{ borderBottom: 1, borderColor: 'divider' }}>
          <Toolbar sx={{ gap: 2, maxWidth: '76rem', width: '100%', mx: 'auto' }}>
            <Box sx={{ flexGrow: 1, minWidth: 0 }}>
              <Typography variant="overline" component="p" color="secondary" sx={{ lineHeight: 1.4, fontWeight: 600 }}>
                Brackenford Assurance
              </Typography>
              <Typography component="p" sx={{ fontWeight: 600, fontSize: '1.1rem' }} noWrap>
                Supplier Payment Assurance
              </Typography>
            </Box>
            {signIn.kind === 'signed-in' && (
              <AccountMenu
                name={source?.displayName() ?? null}
                detail={[signIn.me.roles.map((r) => label('role', r)).join(', '), signIn.me.tenant_name]
                  .filter(Boolean)
                  .join(' · ')}
                onSignOut={signOut}
              />
            )}
          </Toolbar>
        </AppBar>

        <Container component="main" id="main" tabIndex={-1} maxWidth={false} sx={{ maxWidth: '76rem', py: { xs: 2, sm: 3 }, outline: 'none' }}>
          {config === 'absent' && <Notice heading="Case review">Sign-in isn't set up for this deployment.</Notice>}
          {config === 'invalid' && <Notice heading="Case review">Sign-in is misconfigured for this deployment.</Notice>}
          {config === 'ready' && signIn.kind === 'checking' && <Loader label="Checking your sign-in" />}
          {config === 'ready' && signIn.kind === 'signed-out' && (
            <Notice
              heading="Case review"
              action={
                <Button variant="contained" onClick={startSignIn}>
                  Sign in
                </Button>
              }
            >
              {signIn.note && <span className="note">{signIn.note} </span>}
              Sign in with your organisation's Microsoft account to review cases.
            </Notice>
          )}
          {config === 'ready' && signIn.kind === 'needs-session' && (
            <Notice
              heading="Case review"
              action={
                <Button variant="contained" onClick={continueSignIn}>
                  Sign in again
                </Button>
              }
            >
              {signIn.note ?? 'Your session has ended. Sign in again to continue.'}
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
        </Container>

        <Box component="footer" sx={{ maxWidth: '76rem', mx: 'auto', px: { xs: 2, sm: 3 }, pb: 3 }}>
          <Typography variant="body2" color="text.secondary">
            Brackenford Assurance is a fictional demonstration company. Councils named as data sources are not
            customers or endorsers.
          </Typography>
        </Box>
      </Announcer>
    </Themed>
  )
}

/** The signed-in person at the top right; the menu holds the organisation and sign-out. */
function AccountMenu({ name, detail, onSignOut }: { name: string | null; detail: string; onSignOut: () => void }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null)
  return (
    <nav aria-label="Account">
      <Button
        color="inherit"
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-haspopup="menu"
        aria-expanded={anchor !== null}
        aria-controls={anchor ? 'account-menu' : undefined}
        sx={{ gap: 1.5, textAlign: 'left', px: 1 }}
      >
        <Avatar sx={{ width: 36, height: 36, bgcolor: 'primary.main', color: 'primary.contrastText', fontSize: '0.9rem' }}>
          {initials(name)}
        </Avatar>
        <Box component="span" sx={{ display: 'flex', flexDirection: 'column', lineHeight: 1.25, minWidth: 0 }}>
          <span className="visually-hidden">Signed in as </span>
          <Box component="span" sx={{ fontWeight: 600 }}>
            {name ?? 'Signed in'}
          </Box>
          <Box component="span" sx={{ color: 'text.secondary', fontSize: '0.8rem', display: { xs: 'none', sm: 'block' } }}>
            {detail}
          </Box>
        </Box>
      </Button>
      <Menu
        id="account-menu"
        anchorEl={anchor}
        open={anchor !== null}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
      >
        <Box sx={{ px: 2, py: 1, maxWidth: 280 }}>
          <Typography sx={{ fontWeight: 600 }}>{name ?? 'Signed in'}</Typography>
          <Typography variant="body2" color="text.secondary">
            {detail}
          </Typography>
        </Box>
        <Divider />
        <MenuItem
          onClick={() => {
            setAnchor(null)
            onSignOut()
          }}
        >
          Sign out
        </MenuItem>
      </Menu>
    </nav>
  )
}

/** Up to two initials from a display name, for the account badge. */
function initials(name: string | null): string {
  if (name === null) return '·'
  const parts = name.trim().split(/\s+/).filter(Boolean)
  return parts.length === 0 ? '·' : (parts[0][0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase()
}

function Notice({ heading, children, action }: { heading: string; children: React.ReactNode; action?: React.ReactNode }) {
  return (
    <Paper component="section" variant="outlined" aria-labelledby="notice-heading" sx={{ p: { xs: 2, sm: 3 }, my: 2 }}>
      <Typography id="notice-heading" component="h1" variant="h5" tabIndex={-1} sx={{ mb: 1, fontWeight: 600 }}>
        {heading}
      </Typography>
      <Typography sx={{ mb: action ? 2 : 0 }}>{children}</Typography>
      {action}
    </Paper>
  )
}
