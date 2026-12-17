import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// TEST ONLY: the e2e build (the launcher's sign-in instead of MSAL). It never reaches the
// image: the Dockerfile copies web/src, index.html and vite.config.ts only.
export default defineConfig({
  root: 'e2e-harness',
  plugins: [react()],
  html: { cspNonce: 'SPA-CSP-NONCE' },
  envDir: false,
  build: { outDir: '../dist-e2e', emptyOutDir: true },
})
