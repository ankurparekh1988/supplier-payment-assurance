// Entry. The registered redirect URI is the site root, so MSAL's sign-in pop-up returns
// here: that window only hands the response to its opener and stops, without loading the
// app or calling the API (MSAL v5 redirect bridge). Every other load boots the app.

import { isPopupCallback } from './auth/callback'

if (isPopupCallback(window.location, window.opener)) {
  void import('@azure/msal-browser/redirect-bridge').then(({ broadcastResponseToMainFrame }) =>
    broadcastResponseToMainFrame().catch(() => {
      // Nothing to show: the opener reports the failure.
    }),
  )
} else {
  void import('./boot')
}
