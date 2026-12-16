// The product sign-in (MSAL v5), tokens in this tab's session storage and no hidden-iframe
// renewal (the CSP allows no frames). Signing in and starting the server session use full-page
// redirects, so one click and one password do both: the session redirect needs no click and,
// right after a sign-in, returns from Microsoft without asking anything. A decision's fresh
// sign-in stays a pop-up so the form isn't lost.
import {
  type AccountInfo,
  type AuthenticationResult,
  CacheLookupPolicy,
  createStandardPublicClientApplication,
  type IPublicClientApplication,
} from '@azure/msal-browser'
import type { EntraConfig } from '../config'
import { type SessionProof, SignInRequired, type TokenSource } from './session'

// The server accepts a step-up sign-in at most 5 minutes old; within 4, Microsoft can
// answer from its existing session instead of asking for the password again.
const RECENT_SIGN_IN_SECONDS = 240

// What the page was doing when it left for Microsoft, and where it was.
const PENDING = 'spa.redirect'
const RETURN_TO = 'spa.return-to'
type Pending = 'sign-in' | 'session'

/**
 * The account a fresh sign-in may continue as: only the person already signed in.
 *
 * Args:
 *   current: The signed-in account, if any.
 *   chosen: The account the pop-up signed in.
 *
 * Returns:
 *   AccountInfo: The chosen account, when it is the current one (or nobody is signed in).
 *
 * Raises:
 *   SignInRequired: Another account was chosen; nothing continues as them.
 */
export function stepUpAccount(current: AccountInfo | null, chosen: AccountInfo): AccountInfo {
  // Choosing "use another account" in the pop-up must not swap the identity behind the page.
  if (current !== null && chosen.homeAccountId !== current.homeAccountId) throw new SignInRequired('another account')
  return chosen
}

export class MsalTokenSource implements TokenSource {
  readonly #msal: IPublicClientApplication
  readonly #scopes: string[]
  #proof: SessionProof | null = null
  #fresh = false

  private constructor(msal: IPublicClientApplication, config: EntraConfig) {
    this.#msal = msal
    this.#scopes = [`api://${config.apiClientId}/access_as_user`]
  }

  /**
   * Builds the source and finishes any redirect this page is returning from.
   *
   * Args:
   *   config: The directory and app registrations.
   *
   * Returns:
   *   MsalTokenSource: Ready for the app, with any session proof or fresh sign-in recorded.
   */
  static async create(config: EntraConfig): Promise<MsalTokenSource> {
    const msal = await createStandardPublicClientApplication({
      auth: {
        clientId: config.spaClientId,
        authority: `https://login.microsoftonline.com/${config.directoryId}`,
        redirectUri: `${window.location.origin}/`,
      },
      cache: { cacheLocation: 'sessionStorage' },
      // The server's challenge lives 5 minutes; don't rush typing a password and MFA.
      system: { popupBridgeTimeout: 300_000 },
    })
    const source = new MsalTokenSource(msal, config)
    await source.#finishRedirect()
    return source
  }

  async #finishRedirect(): Promise<void> {
    const pending = sessionStorage.getItem(PENDING) as Pending | null
    const returnTo = sessionStorage.getItem(RETURN_TO)
    sessionStorage.removeItem(PENDING)
    sessionStorage.removeItem(RETURN_TO)
    let result: AuthenticationResult | null = null
    try {
      // We restore the page ourselves, so MSAL doesn't navigate a second time.
      result = await this.#msal.handleRedirectPromise({ navigateToLoginRequestUrl: false })
    } catch {
      // Cancelled or refused at Microsoft: the app shows the sign-in button again.
    }
    if (pending !== null) window.history.replaceState(null, '', `/${returnTo ?? ''}`)
    if (result === null) return
    this.#msal.setActiveAccount(result.account)
    if (pending === 'session') this.#proof = { accessToken: result.accessToken, idToken: result.idToken }
    if (pending === 'sign-in') this.#fresh = true
  }

  #current(): AccountInfo | null {
    return this.#msal.getActiveAccount() ?? this.#msal.getAllAccounts()[0] ?? null
  }

  #recent(account: AccountInfo | null): boolean {
    const signedInAt = Number(account?.idTokenClaims?.auth_time ?? 0)
    return Date.now() / 1000 - signedInAt < RECENT_SIGN_IN_SECONDS
  }

  async #leave(pending: Pending, request: Parameters<IPublicClientApplication['acquireTokenRedirect']>[0]): Promise<never> {
    sessionStorage.setItem(PENDING, pending)
    sessionStorage.setItem(RETURN_TO, window.location.hash)
    await this.#msal.acquireTokenRedirect(request)
    // The page is navigating away; nothing after this runs.
    return new Promise<never>(() => {})
  }

  async account(): Promise<string | null> {
    return this.#current()?.homeAccountId ?? null
  }

  displayName(): string | null {
    const account = this.#current()
    return account?.name ?? account?.username ?? null
  }

  async accessToken(): Promise<string> {
    const account = this.#current()
    if (account === null) throw new SignInRequired()
    try {
      const result = await this.#msal.acquireTokenSilent({
        scopes: this.#scopes,
        account,
        cacheLookupPolicy: CacheLookupPolicy.AccessTokenAndRefreshToken,
      })
      return result.accessToken
    } catch {
      throw new SignInRequired()
    }
  }

  async signIn(): Promise<void> {
    // Ask for the password here, so starting the session right after needs nothing more.
    await this.#leave('sign-in', { scopes: this.#scopes, prompt: 'login' })
  }

  async startSession(nonce: string): Promise<SessionProof | null> {
    const account = this.#current()
    return this.#leave('session', {
      scopes: this.#scopes,
      account: account ?? undefined,
      nonce,
      // MSAL v5 passes max_age only this way; the server checks auth_time itself.
      ...(this.#recent(account) ? {} : { prompt: 'login', extraQueryParameters: { max_age: '0' } }),
    })
  }

  takeSessionProof(): SessionProof | null {
    const proof = this.#proof
    this.#proof = null
    return proof
  }

  takeFreshSignIn(): boolean {
    const fresh = this.#fresh && this.#recent(this.#current())
    this.#fresh = false
    return fresh
  }

  async stepUp(nonce: string): Promise<SessionProof> {
    const account = this.#current()
    try {
      const result = await this.#msal.acquireTokenPopup({
        scopes: this.#scopes,
        account: account ?? undefined,
        nonce,
        ...(this.#recent(account) ? {} : { prompt: 'login', extraQueryParameters: { max_age: '0' } }),
      })
      this.#msal.setActiveAccount(stepUpAccount(account, result.account))
      return { accessToken: result.accessToken, idToken: result.idToken }
    } catch {
      throw new SignInRequired('sign-in cancelled')
    }
  }

  async signOut(): Promise<void> {
    // This app only: Microsoft's own session is left alone.
    await this.#msal.clearCache()
    this.#msal.setActiveAccount(null)
  }
}
