import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// In development the API runs separately on 8000; proxy its endpoints. The dev server sits
// on the redirect URI registered in Entra (http://localhost:5174/), so a real sign-in works
// locally; the A9 harness uses the same port, so only one runs at a time.
const api = 'http://127.0.0.1:8000'

export default defineConfig(({ mode }) => ({
  plugins: [react()],
  // The server swaps this for a fresh nonce on every page load (style-src).
  html: { cspNonce: 'SPA-CSP-NONCE' },
  // `--mode nocfg` builds with no .env files at all: the "sign-in isn't set up" UI.
  envDir: mode === 'nocfg' ? false : undefined,
  server: {
    host: 'localhost',
    port: 5174,
    strictPort: true,
    proxy: { '/api': api, '/ready': api, '/health': api },
  },
  // The no-config e2e check previews the build alone; no API behind it.
  preview: { proxy: {} },
}))
