import { defineConfig } from 'vitest/config'

// Pure TypeScript unit tests: no DOM. Rendering is proven by the real-API e2e instead.
export default defineConfig({
  test: { environment: 'node', include: ['src/**/*.test.ts', 'dev-api.test.ts'] },
})
