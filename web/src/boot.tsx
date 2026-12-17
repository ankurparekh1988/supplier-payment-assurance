// Boots the product app: sign-in configuration first, so a build without it never
// constructs MSAL and never shows a sign-in that can't work.
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { App } from './App'
import { readEntraConfig } from './config'
import type { TokenSource } from './auth/session'
import './styles.css'

async function start(): Promise<void> {
  const root = document.getElementById('root')
  if (!root) throw new Error('missing #root element')
  const config = readEntraConfig(import.meta.env)
  if (config.kind === 'invalid') console.error(`Sign-in configuration: ${config.variable} is missing or not a UUID`)
  let source: TokenSource | null = null
  if (config.kind === 'ready') {
    const { MsalTokenSource } = await import('./auth/msal')
    source = await MsalTokenSource.create(config.config)
  }
  createRoot(root).render(
    <StrictMode>
      <App source={source} config={config.kind} />
    </StrictMode>,
  )
}

void start()
