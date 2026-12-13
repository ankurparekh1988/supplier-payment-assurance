// TEST ONLY: the product app with the launcher's sign-in instead of MSAL.
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { App } from '../src/App'
import '../src/styles.css'
import { isPopupCallback } from '../src/auth/callback'
import { createHarnessSource } from './harnessSource'

// Same rule as the product entry: a sign-in callback window never boots the app.
if (!isPopupCallback(window.location, window.opener)) {
  const root = document.getElementById('root')
  if (!root) throw new Error('missing #root element')
  createRoot(root).render(
    <StrictMode>
      <App source={createHarnessSource()} config="ready" />
    </StrictMode>,
  )
}
