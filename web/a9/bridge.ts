// The registered redirect URI (http://localhost:5174/). MSAL v5 pop-ups return here;
// this page only hands the response to the window that opened it (redirect bridge).
import { broadcastResponseToMainFrame } from '@azure/msal-browser/redirect-bridge'

const status = document.getElementById('status') as HTMLParagraphElement
const returned = `${window.location.search}${window.location.hash}`

if (/[?#&](code|error)=/.test(returned)) {
  broadcastResponseToMainFrame().catch((error: unknown) => {
    status.textContent = `Sign-in hand-off failed: ${(error as { errorCode?: string }).errorCode ?? 'unknown'}`
  })
} else {
  // Opened directly rather than by a sign-in: point to the harness itself.
  status.innerHTML = 'This page completes sign-in. Open <a href="/check.html">the sign-in check</a>.'
}
