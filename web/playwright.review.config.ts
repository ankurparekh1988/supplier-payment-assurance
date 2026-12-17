import { defineConfig, devices } from '@playwright/test'

// The review UI against the real API and a disposable database, through the test-only
// launcher (tests/e2e/launcher.py). One worker: mutating specs reset the world themselves.
const port = 8765
const noConfigPort = 4173

export default defineConfig({
  testDir: './e2e-review',
  timeout: 60_000,
  retries: 0,
  workers: 1,
  reporter: [['list']],
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'off' },
  webServer: [
    {
      command: `uv run python -m tests.e2e.launcher --port ${port} --dist web/dist-e2e`,
      cwd: '..',
      url: `http://127.0.0.1:${port}/ready`,
      timeout: 240_000,
      reuseExistingServer: !process.env.CI,
      stdout: 'pipe',
    },
    {
      // The product build with no sign-in configuration (npm run build:nocfg).
      command: `npx vite preview --outDir dist-nocfg --host 127.0.0.1 --port ${noConfigPort} --strictPort`,
      url: `http://127.0.0.1:${noConfigPort}/`,
      reuseExistingServer: !process.env.CI,
    },
  ],
  projects: [{ name: 'light', use: { ...devices['Desktop Chrome'], colorScheme: 'light' } }],
})
