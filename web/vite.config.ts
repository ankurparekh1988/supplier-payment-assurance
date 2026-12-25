import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { LOOPBACK, proxyFor, serverOptions } from './dev-api.ts'

// In development the API runs separately on 8000; proxy its endpoints. The dev server sits
// on the redirect URI registered in Entra (http://localhost:5174/), so a real sign-in works
// locally; the A9 harness uses the same port, so only one runs at a time. With the four
// SPA_DEV_* settings it proxies exactly the verified hosted API instead (dev-api.ts).
export default defineConfig(async ({ command, mode }) => ({
  plugins: [react()],
  // The server swaps this for a fresh nonce on every page load (style-src).
  html: { cspNonce: 'SPA-CSP-NONCE' },
  // `--mode nocfg` builds with no .env files at all: the "sign-in isn't set up" UI.
  envDir: mode === 'nocfg' ? (false as const) : undefined,
  // Only the dev server looks anything up; a build never holds a proxy target.
  server:
    command === 'serve'
      ? await serverOptions(process.env)
      : { host: 'localhost', port: 5174, strictPort: true, proxy: proxyFor(LOOPBACK) },
  // The no-config e2e check previews the build alone; no API behind it.
  preview: { proxy: {} },
}))
