// TEST ONLY, never in the product build: sign-in through the e2e launcher, which mints
// tokens with its local test key. Playwright chooses the person in session storage.
import { type SessionProof, SignInRequired, type TokenSource } from '../src/auth/session'

const PERSON = 'e2e.person'
const SIGN_IN_AS = 'e2e.sign-in-as'
const MODE = 'e2e.mode'
const FRESH = 'e2e.fresh-sign-in'

async function post<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error(`${path} ${response.status}`)
  return (await response.json()) as T
}

export function createHarnessSource(): TokenSource {
  const person = (): string | null => sessionStorage.getItem(PERSON)
  const cancelled = (): boolean => sessionStorage.getItem(MODE) === 'cancel'
  const stepUp = async (nonce: string): Promise<SessionProof> => {
    const name = person()
    if (name === null || cancelled()) throw new SignInRequired('sign-in cancelled')
    const tokens = await post<{ access_token: string; id_token: string }>('/__e2e/step-up', { person: name, nonce })
    return { accessToken: tokens.access_token, idToken: tokens.id_token }
  }
  return {
    account: async () => person(),
    accessToken: async () => {
      const name = person()
      if (name === null) throw new SignInRequired()
      const response = await fetch(`/__e2e/token?person=${encodeURIComponent(name)}`)
      return ((await response.json()) as { access_token: string }).access_token
    },
    signIn: async () => {
      if (cancelled()) throw new SignInRequired('sign-in cancelled')
      sessionStorage.setItem(PERSON, sessionStorage.getItem(SIGN_IN_AS) ?? 'analyst')
      sessionStorage.setItem(FRESH, '1')
    },
    displayName: () => {
      const name = person()
      return name === null ? null : name.charAt(0).toUpperCase() + name.slice(1)
    },
    // No page to leave: the proof comes straight back.
    startSession: (nonce) => stepUp(nonce),
    takeSessionProof: () => null,
    takeFreshSignIn: () => {
      const fresh = sessionStorage.getItem(FRESH) === '1'
      sessionStorage.removeItem(FRESH)
      return fresh
    },
    stepUp,
    signOut: async () => {
      sessionStorage.removeItem(PERSON)
      sessionStorage.removeItem(FRESH)
    },
  }
}
