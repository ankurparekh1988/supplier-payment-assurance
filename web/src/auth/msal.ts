// The product sign-in: MSAL v5 pop-ups only, tokens in this tab's session storage, and no
// hidden-iframe renewal (the CSP allows no frames). A silent token comes from the cache or
// the refresh token; when that fails, the person signs in again with a click.
import {
  type AccountInfo,
  CacheLookupPolicy,
  createStandardPublicClientApplication,
  type IPublicClientApplication,
} from '@azure/msal-browser'
import type { EntraConfig } from '../config'
import { SignInRequired, type TokenSource } from './session'

// The server accepts a step-up sign-in at most 5 minutes old; within 4, the pop-up can
// complete from the existing Microsoft session instead of asking for the password again.
const RECENT_SIGN_IN_SECONDS = 240

export class MsalTokenSource implements TokenSource {
  readonly #msal: IPublicClientApplication
  readonly #scopes: string[]

  private constructor(msal: IPublicClientApplication, config: EntraConfig) {
    this.#msal = msal
    this.#scopes = [`api://${config.apiClientId}/access_as_user`]
  }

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
    return new MsalTokenSource(msal, config)
  }

  #current(): AccountInfo | null {
    return this.#msal.getActiveAccount() ?? this.#msal.getAllAccounts()[0] ?? null
  }

  async account(): Promise<string | null> {
    return this.#current()?.homeAccountId ?? null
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
    try {
      const result = await this.#msal.acquireTokenPopup({ scopes: this.#scopes, prompt: 'select_account' })
      this.#msal.setActiveAccount(result.account)
    } catch {
      throw new SignInRequired('sign-in cancelled')
    }
  }

  async stepUp(nonce: string): Promise<{ accessToken: string; idToken: string }> {
    const account = this.#current()
    const signedInAt = Number(account?.idTokenClaims?.auth_time ?? 0)
    const recent = Date.now() / 1000 - signedInAt < RECENT_SIGN_IN_SECONDS
    try {
      const result = await this.#msal.acquireTokenPopup({
        scopes: this.#scopes,
        account: account ?? undefined,
        nonce,
        // MSAL v5 passes max_age only this way; the server checks auth_time itself.
        ...(recent ? {} : { prompt: 'login', extraQueryParameters: { max_age: '0' } }),
      })
      this.#msal.setActiveAccount(result.account)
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
