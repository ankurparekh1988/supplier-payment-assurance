import { defineConfig, devices } from '@playwright/test'

// Runs against an already running stack (the built image via docker compose).
export default defineConfig({
  testDir: './e2e',
  timeout: 30_000,
  retries: 0,
  reporter: [['list']],
  use: {
    baseURL: process.env.SPA_BASE_URL ?? 'http://127.0.0.1:8000',
    trace: 'off',
  },
  // Light and dark themes are both checked; the README and UI must work in either.
  projects: [
    { name: 'light', use: { ...devices['Desktop Chrome'], colorScheme: 'light' } },
    { name: 'dark', use: { ...devices['Desktop Chrome'], colorScheme: 'dark' } },
  ],
})
