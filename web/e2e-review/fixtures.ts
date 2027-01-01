// Shared e2e helpers: rebuild a world, sign a person in through the launcher, and watch
// for CSP violations. Every mutating test starts from its own reset.
import { expect, type Locator, type Page, test as base } from '@playwright/test'

export type SeededCase = { id: string; tenant: 'a' | 'b'; version: number; revision_no: number }
export type World = 'two-cases' | 'stale' | 'partial' | 'none' | 'screening' | 'anomalies'

export async function reset(page: Page, world: World = 'two-cases', otherTenant = false): Promise<SeededCase[]> {
  const response = await page.request.post('/__e2e/reset', { data: { world, other_tenant: otherTenant } })
  expect(response.ok()).toBe(true)
  return ((await response.json()) as { cases: SeededCase[] }).cases
}

/** The body cells under one column header of a table, found by the header's position. */
export async function column(table: Locator, header: string): Promise<Locator> {
  const headers = await table.locator('thead th').allTextContents()
  const index = headers.findIndex((h) => h.trim().startsWith(header))
  expect(index, `column ${header}`).toBeGreaterThanOrEqual(0)
  return table.locator(`tbody tr > :nth-child(${index + 1})`)
}

/** Start a real server session for a person, then open the app as them. */
export async function signInAs(
  page: Page,
  person: string,
  state: 'fresh' | 'stale' | 'expired' = 'fresh',
  path = '/',
): Promise<void> {
  const response = await page.request.post('/__e2e/session', { data: { person, state } })
  expect(response.ok()).toBe(true)
  await page.addInitScript((name) => sessionStorage.setItem('e2e.person', name), person)
  await page.goto(path)
}

export async function decisionCount(page: Page, caseId: string): Promise<number> {
  const response = await page.request.get(`/__e2e/decisions?case=${caseId}`)
  return ((await response.json()) as { count: number }).count
}

/** A test whose page fails if the browser reports any CSP violation. */
export const test = base.extend<{ cspViolations: string[] }>({
  cspViolations: async ({ page }, provide) => {
    const violations: string[] = []
    page.on('console', (message) => {
      if (/Content Security Policy/i.test(message.text())) violations.push(message.text())
    })
    await provide(violations)
    expect(violations).toEqual([])
  },
})
export { expect }
