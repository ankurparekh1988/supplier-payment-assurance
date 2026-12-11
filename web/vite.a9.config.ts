import { defineConfig } from 'vite'

// The local sign-in harness (A9): check.html runs it, index.html is the pop-up's
// redirect bridge at the registered URI. Never part of the product build: `npm run build`
// uses vite.config.ts, whose root is the product UI. The redirect URI registered in
// Entra is http://localhost:5174/, so the port is fixed.
export default defineConfig({
  root: 'a9',
  // `npm run a9:build` checks both pages bundle; the output is never deployed.
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rollupOptions: { input: { bridge: 'a9/index.html', check: 'a9/check.html' } },
  },
  server: {
    host: 'localhost',
    port: 5174,
    strictPort: true,
    // The local API by default; SPA_A9_API names a hosted one (its HTTPS origin). The browser
    // stays on the registered redirect URI either way, so no CORS is needed.
    proxy: {
      '/api': { target: process.env.SPA_A9_API ?? 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
})
