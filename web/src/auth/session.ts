// The sign-in seam. The product passes MSAL; the e2e build passes a test-only source.

export interface TokenSource {
  /** An opaque, stable ID of the signed-in account (never displayed), or null. */
  account(): Promise<string | null>
  /** A current access token, silently; throws SignInRequired when only a click can help. */
  accessToken(): Promise<string>
  /** Interactive sign-in. Call only from a click handler, before any await. */
  signIn(): Promise<void>
  /** Interactive sign-in carrying the server's nonce. Call only from a click handler. */
  stepUp(nonce: string): Promise<{ accessToken: string; idToken: string }>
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
  account: string | null = null
  #controller = new AbortController()

  get signal(): AbortSignal {
    return this.#controller.signal
  }

  bump(reason: EpochReason): void {
    this.#controller.abort(reason)
    this.#controller = new AbortController()
    this.epoch += 1
  }
}
