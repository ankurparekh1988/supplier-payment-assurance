// The sign-in seam. The product passes MSAL; the e2e build passes a test-only source.

/** The ID token from a sign-in that carried the server's nonce, and the access token beside it. */
export type SessionProof = { accessToken: string; idToken: string }

export interface TokenSource {
  /** An opaque, stable ID of the signed-in account (never displayed), or null. */
  account(): Promise<string | null>
  /** The signed-in person's name as their directory gives it, for the header; or null. */
  displayName(): string | null
  /** A current access token, silently; throws SignInRequired when only a click can help. */
  accessToken(): Promise<string>
  /** Interactive sign-in that asks for the password. The product leaves the page (a redirect). */
  signIn(): Promise<void>
  /**
   * Start the server session with its nonce. The product leaves the page and brings the
   * proof back through takeSessionProof; the test source returns it directly.
   */
  startSession(nonce: string): Promise<SessionProof | null>
  /** The proof a startSession redirect brought back, once; otherwise null. */
  takeSessionProof(): SessionProof | null
  /**
   * True once after an interactive sign-in recent enough to start the session without
   * asking for the password again; false otherwise.
   */
  takeFreshSignIn(): boolean
  /** Pop-up sign-in carrying the server's nonce, for a decision. Call only from a click handler. */
  stepUp(nonce: string): Promise<SessionProof>
  signOut(): Promise<void>
}

/** Thrown when a token needs an interactive sign-in, or the person cancelled one. */
export class SignInRequired extends Error {
  constructor(message = 'sign-in required') {
    super(message)
    this.name = 'SignInRequired'
  }
}

export type EpochReason = 'sign-out' | 'reauth' | 'account' | 'route'

/**
 * The session epoch. Every protected request runs under the current epoch's signal; a
 * bump aborts them all, and any answer that arrives for an older epoch is dropped.
 */
export class Session {
  epoch = 0
  /** The signed-in account the page was opened for; set once /me answers. */
  account: string | null = null
  /** The tenant /me answered for. Every later request names it, so it can't silently change. */
  tenant: string | null = null
  /** Why the epoch last moved: only a sign-out or account change ends the sign-in check. */
  reason: EpochReason | null = null
  /** When the server last answered a request (ms since epoch): the server's own idle clock. */
  lastActive = 0
  /** When the person last moved, typed, scrolled or touched in the page. */
  lastInput = 0
  #controller = new AbortController()

  get signal(): AbortSignal {
    return this.#controller.signal
  }

  bump(reason: EpochReason): void {
    this.#controller.abort(reason)
    this.#controller = new AbortController()
    this.epoch += 1
    this.reason = reason
  }
}
