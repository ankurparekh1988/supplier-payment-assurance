import type { Page } from '@playwright/test'
import { expect, reset, signInAs, test } from './fixtures.ts'

const LABEL = 'Potential exposure in current detection evidence, including decided cases. Not confirmed loss.'
const rows = (page: Page) => page.getByRole('table', { name: /Cases/ }).locator('tbody tr')

test('current evidence: banner, verbatim label and ranked cases with links', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText('Current')
  await expect(banner).toContainText('coverage complete')
  await expect(banner).toContainText('£')
  await expect(banner).toContainText(LABEL)
  await expect(rows(page)).toHaveCount(2)
  await expect(rows(page).first().getByRole('link')).toHaveText(/^Case [0-9a-f]{8}$/)
  await expect(rows(page).first()).toContainText('£')
})

test('no evidence yet: no aggregate, an empty queue', async ({ page }) => {
  await reset(page, 'none')
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText('No case evidence yet')
  await expect(banner).not.toContainText('£')
  await expect(page.getByText('No cases match these filters.')).toBeVisible()
})

test('partial coverage says so, beside the verbatim label', async ({ page }) => {
  await reset(page, 'partial')
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText('coverage partial')
  await expect(banner).toContainText(LABEL)
  await expect(banner).toContainText('1 incomplete')
})

test('stale evidence shows no current aggregate', async ({ page }) => {
  await reset(page, 'stale')
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText('out of date')
  await expect(banner).not.toContainText('Potential exposure £')
})

test('filters go to the API as they are', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(rows(page)).toHaveCount(2)
  const request = page.waitForRequest((r) => r.url().includes('/api/v1/cases?') && r.url().includes('severity=HIGH'))
  await page.getByLabel('Severity').selectOption('HIGH')
  await request
})

test('load more pages with the cursor', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/?limit=1')
  await expect(rows(page)).toHaveCount(1)
  await page.getByRole('button', { name: 'Load more cases' }).click()
  await expect(rows(page)).toHaveCount(2)
  await expect(page.getByRole('button', { name: 'Load more cases' })).toHaveCount(0)
})

test('a rebuild between pages restarts the queue instead of mixing generations', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/?limit=1')
  await expect(rows(page)).toHaveCount(1)
  const rebuilt = await page.request.post('/__e2e/rebuild')
  expect(((await rebuilt.json()) as { generation: number }).generation).toBe(2)
  await page.getByRole('button', { name: 'Load more cases' }).click()
  await expect(page.getByText('The evidence was rebuilt; showing the queue from the start.')).toBeVisible()
  await expect(rows(page)).toHaveCount(1)
})

test('a filter change drops a page still loading for the old filter', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/?limit=1')
  await expect(rows(page)).toHaveCount(1)
  let release: () => void = () => {}
  const held = new Promise<void>((resolve) => (release = resolve))
  await page.route('**/api/v1/cases?*cursor=*', async (route) => {
    await held
    await route.continue()
  })
  await page.getByRole('button', { name: 'Load more cases' }).click()
  await page.getByLabel('Severity').selectOption('LOW')
  const token = (await (await page.request.get('/__e2e/token?person=analyst')).json()) as { access_token: string }
  const low = await page.request.get('/api/v1/cases?severity=LOW&limit=1', {
    headers: { Authorization: `Bearer ${token.access_token}` },
  })
  const expected = ((await low.json()) as { items: unknown[] }).items.length
  release()
  await page.waitForTimeout(500)
  await expect(rows(page)).toHaveCount(expected)
})

test('an approver can read the queue', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'approver')
  await expect(rows(page)).toHaveCount(2)
})

test('an administrator is refused case views', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'admin')
  await expect(page.getByText("Your role can't view cases.")).toBeVisible()
  await expect(page.getByRole('table')).toHaveCount(0)
})
