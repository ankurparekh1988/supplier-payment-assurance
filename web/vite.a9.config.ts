import { defineConfig } from 'vite'

// The local sign-in harness (A9). Never part of the product build: `npm run build`
// uses vite.config.ts, whose root is the product UI. The redirect URI registered in
// Entra is http://localhost:5174/, so the port is fixed.
export default defineConfig({
  root: 'a9',
  server: {
    host: 'localhost',
    port: 5174,
    strictPort: true,
    proxy: { '/api': 'http://127.0.0.1:8000' },
  },
})
