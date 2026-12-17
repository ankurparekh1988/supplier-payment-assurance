import type { Page } from '@playwright/test'
import { decisionCount, expect, reset, signInAs, test } from './fixtures.ts'

// The page's sign-in scope: the account and tenant it opened for stay bound to every request,
// a still page isn't kept alive by step-up preparation, a restored page is rechecked, and the
// whole decision history is reachable.

const ENDED = 'Your session has ended'
const CHANGED = 'Your account or organisation changed'
const choose = (page: Page, name: string) => page.getByRole('radio', { name: new RegExp(`^${name}`) }).check()

test("a membership moved to another organisation closes the page; it never shows the other organisation's cases", async ({ page }) => {
  await reset(page, 'two-cases', true)
  await signInAs(page, 'mover')
  const rows = page.getByRole('table', { name: /Cases/ }).locator('tbody tr')
  await expect(rows).toHaveCount(2)
  await expect(page.getByRole('navigation', { name: 'Account' })).toContainText('Leeds (Representative Demo)')
  // The person's only membership is now tenant B's, with a live session there.
  expect((await page.request.post('/__e2e/move')).ok()).toBe(true)
  expect((await page.request.post('/__e2e/session', { data: { person: 'mover' } })).ok()).toBe(true)
  const tenants: (string | undefined)[] = []
  page.on('request', (r) => r.url().includes('/api/v1/') && tenants.push(r.headers()['x-tenant']))
  await page.getByRole('searchbox', { name: 'Search cases' }).fill('Acme')
  await page.getByRole('button', { name: 'Search', exact: true }).click()
  await expect(page.getByRole('heading', { name: ENDED })).toBeVisible()
  await expect(page.getByText(CHANGED)).toBeVisible()
  await expect(page.getByRole('table', { name: /Cases/ })).toHaveCount(0)
  // Every request named the tenant the page opened for.
  expect(tenants.length).toBeGreaterThan(0)
  expect(new Set(tenants).size).toBe(1)
  expect(tenants[0]).toBeTruthy()
  // Only a deliberate sign-in opens the other organisation, at its own case list.
  await page.getByRole('button', { name: 'Sign in again' }).click()
  await expect(page.getByRole('navigation', { name: 'Account' })).toContainText('Camden (Representative Demo)')
  await expect(rows).toHaveCount(1)
})

test("a moved membership closes the page at the next keep-alive, with no search or decision", async ({ page }) => {
  await reset(page, 'two-cases', true)
  await page.clock.install()
  await signInAs(page, 'mover')
  const rows = page.getByRole('table', { name: /Cases/ }).locator('tbody tr')
  await expect(rows).toHaveCount(2)
  await page.waitForLoadState('networkidle')
  expect((await page.request.post('/__e2e/move')).ok()).toBe(true)
  expect((await page.request.post('/__e2e/session', { data: { person: 'mover' } })).ok()).toBe(true)
  const refused = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/me' && r.status() === 404)
  // Only reading: the movement is passed on to the server as a keep-alive.
  await page.clock.fastForward('02:00')
  await page.mouse.move(200, 300)
  await page.mouse.move(400, 320)
  await page.clock.fastForward('00:30')
  await refused
  await expect(page.getByText(CHANGED)).toBeVisible()
  await expect(page.getByRole('table', { name: /Cases/ })).toHaveCount(0)
  // Nothing of the other organisation opens by itself.
  await expect(page.getByText('Camden (Representative Demo)')).toHaveCount(0)
})

test('a decision is never sent after the membership moved, even for the same case and version', async ({ page }) => {
  const [first] = await reset(page, 'two-cases', true)
  await signInAs(page, 'mover', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  // The page's own reads finish first: one answered after the move would rightly close the page before the decision.
  await expect(page.getByRole('table', { name: /payments/i }).locator('tbody tr').first()).toBeVisible()
  await page.waitForLoadState('networkidle')
  expect((await page.request.post('/__e2e/move')).ok()).toBe(true)
  expect((await page.request.post('/__e2e/session', { data: { person: 'mover' } })).ok()).toBe(true)
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByRole('heading', { name: ENDED })).toBeVisible()
  await expect(page.getByText(CHANGED)).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(0)
})

test('an unconfirmed decision is not retried after the signed-in account changed', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await page.route('**/decisions', (route) => (route.request().method() === 'POST' ? route.abort() : route.fallback()), { times: 1 })
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible()
  // Another account becomes the active one (as a sign-in in another tab would make it).
  await page.evaluate(() => sessionStorage.setItem('e2e.person', 'analyst2'))
  let sent = 0
  page.on('request', (r) => r.method() === 'POST' && r.url().endsWith('/decisions') && (sent += 1))
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByText(CHANGED)).toBeVisible()
  expect(sent).toBe(0)
  expect(await decisionCount(page, first.id)).toBe(0)
})

test("a still page waiting for a step-up isn't kept alive by its challenge refreshes", async ({ page }) => {
  const [first] = await reset(page)
  await page.clock.install()
  // Past the fresh window, so the form keeps a step-up challenge ready in the background.
  await signInAs(page, 'analyst', 'stale', `/#/cases/${first.id}`)
  await expect(page.getByRole('button', { name: 'Sign in again and record' })).toBeVisible()
  // The page's own reads finish first: an answer landing after the jump is real activity.
  await expect(page.getByRole('table', { name: /payments/i }).locator('tbody tr').first()).toBeVisible()
  await page.waitForLoadState('networkidle')
  const refreshed = page.waitForResponse((r) => r.url().endsWith('/api/v1/step-up/challenge') && r.ok())
  await page.clock.fastForward('14:00')
  await refreshed
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  // Fifteen minutes with no input and no session request: the page goes.
  await page.clock.fastForward('01:30')
  await expect(page.getByRole('heading', { name: ENDED })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toHaveCount(0)
})

test('a page restored from the back-forward cache shows no case data until the server confirms the session', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  // The session ends while the page is away.
  expect((await page.request.post('/__e2e/session', { data: { person: 'analyst', state: 'expired' } })).ok()).toBe(true)
  // The browser's own events for leaving into, and returning from, the cache.
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true })))
  await expect(page.getByRole('region', { name: 'Case facts' })).toHaveCount(0)
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })))
  await expect(page.getByRole('heading', { name: ENDED })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toHaveCount(0)
})

test('a restored page with a live session returns to the same case', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true })))
  const checked = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/me' && r.ok())
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })))
  await checked
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
})

test('a history longer than the case view shows every decision, newest first, and counts the queries honestly', async ({ page }) => {
  const [first] = await reset(page)
  const made = await page.request.post('/__e2e/queries', { data: { case: first.id, count: 25 } })
  expect(made.ok()).toBe(true)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  // The case view carries the latest 20, and says so.
  await expect(page.getByText('(20 queries in the latest 20 of 25 decisions)')).toBeVisible()
  await page.getByRole('tab', { name: 'Decisions (25)' }).click()
  const history = page.getByRole('table', { name: 'Decision history, newest first' }).locator('tbody tr')
  await expect(history).toHaveCount(20)
  await expect(page.getByText('Showing the latest 20 of 25 decisions.')).toBeVisible()
  await page.getByRole('button', { name: 'Show all 25 decisions' }).click()
  await expect(history).toHaveCount(25)
  await expect(page.getByText(/Showing the latest/)).toHaveCount(0)
  // Newest first: the versions the decisions were made on run down from the latest.
  const versions = (await history.locator('td.num').allTextContents()).map(Number)
  expect(versions).toEqual([...versions].sort((a, b) => b - a))
})

test('a decision recorded with the whole history open refreshes the history, not a stale complete list', async ({ page }) => {
  const [first] = await reset(page)
  expect((await page.request.post('/__e2e/queries', { data: { case: first.id, count: 25 } })).ok()).toBe(true)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await page.getByRole('tab', { name: 'Decisions (25)' }).click()
  await page.getByRole('button', { name: 'Show all 25 decisions' }).click()
  const history = page.getByRole('table', { name: 'Decision history, newest first' }).locator('tbody tr')
  await expect(history).toHaveCount(25)
  await choose(page, 'Query with budget holder')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByRole('tab', { name: 'Decisions (26)' })).toBeVisible()
  // The latest decisions again, the new one first, and the way to all 26.
  await expect(page.getByText('Showing the latest 20 of 26 decisions.')).toBeVisible()
  await expect(history).toHaveCount(20)
  await page.getByRole('button', { name: 'Show all 26 decisions' }).click()
  await expect(history).toHaveCount(26)
})
