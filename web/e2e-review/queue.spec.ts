import type { Page } from '@playwright/test'
import { column, expect, reset, signInAs, test } from './fixtures.ts'

const LABEL = 'Potential exposure in current detection evidence, including decided cases. Not confirmed loss.'
const rows = (page: Page) => page.getByRole('table', { name: /Cases/ }).locator('tbody tr')

test('current evidence: banner, verbatim label and ranked cases with links', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  // The cards say what they measure in plain words: whether the cases reflect every
  // import, and how many of the expected months were loaded and checked.
  await expect(banner.getByRole('heading', { name: 'Evidence status' })).toBeVisible()
  await expect(banner).toContainText('Up to date')
  await expect(banner).toContainText('Cases reflect all data loaded.')
  await expect(banner.getByRole('heading', { name: 'Months checked' })).toBeVisible()
  await expect(banner).toContainText('All expected months loaded.')
  await expect(banner).toContainText('£')
  await expect(banner).toContainText(LABEL)
  await expect(rows(page)).toHaveCount(2)
  // The column already says what the value is; the cell is just the ID.
  await expect(page.getByRole('columnheader', { name: 'Case ID' })).toBeVisible()
  await expect(rows(page).first().getByRole('link')).toHaveText(/^[0-9a-f]{8}$/)
  await expect(rows(page).first()).toContainText('£')
})

test('no evidence yet: no aggregate, an empty queue', async ({ page }) => {
  await reset(page, 'none')
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText('No case evidence yet')
  await expect(banner).not.toContainText('£')
  // The default view states the fact without naming a status; a narrowed view blames the filters.
  await expect(page.getByText('No cases are open for review.')).toBeVisible()
  await expect(page.getByText('No cases match these filters.')).toHaveCount(0)
  await page.getByLabel('Severity').selectOption('HIGH')
  await expect(page.getByText('No cases match these filters.')).toBeVisible()
})

test('partial coverage says so, beside the verbatim label', async ({ page }) => {
  await reset(page, 'partial')
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText("Some cases need a month that isn't loaded yet.")
  await expect(banner).toContainText(LABEL)
  await expect(banner).toContainText('1 incomplete')
})

test('stale evidence shows no current aggregate', async ({ page }) => {
  await reset(page, 'stale')
  await signInAs(page, 'analyst')
  const banner = page.getByRole('region', { name: 'Case evidence' })
  await expect(banner).toContainText('Out of date')
  await expect(banner).toContainText('Newer data has arrived; figures return after the next rebuild.')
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

test('numbered pages: first, previous, a page number, next and last, with the range', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/?limit=1')
  await expect(rows(page)).toHaveCount(1)
  const first = await rows(page).first().getByRole('link').textContent()
  const pager = page.getByRole('navigation', { name: 'Case pages' })
  await expect(pager).toContainText('1–1 of 2')
  for (const name of ['First page', 'Previous page']) await expect(pager.getByRole('button', { name })).toBeDisabled()
  await pager.getByRole('button', { name: 'Next page' }).click()
  await expect(pager).toContainText('2–2 of 2')
  await expect(rows(page).first().getByRole('link')).not.toHaveText(first ?? '')
  for (const name of ['Next page', 'Last page']) await expect(pager.getByRole('button', { name })).toBeDisabled()
  await pager.getByRole('button', { name: 'First page' }).click()
  await expect(rows(page).first().getByRole('link')).toHaveText(first ?? '')
  await pager.getByRole('button', { name: 'Page 2' }).click()
  await expect(pager).toContainText('2–2 of 2')
  await pager.getByRole('button', { name: 'Previous page' }).click()
  await expect(pager).toContainText('1–1 of 2')
  await pager.getByRole('button', { name: 'Last page' }).click()
  await expect(pager).toContainText('2–2 of 2')
})

test('no pager when every case fits on one page', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(rows(page)).toHaveCount(2)
  await expect(page.getByRole('navigation', { name: 'Case pages' })).toHaveCount(0)
})

test('each case shows its supplier and data source', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(rows(page)).toHaveCount(2)
  const all = (await rows(page).allTextContents()).join(' ')
  expect(all).toContain('Acme Widgets Ltd')
  expect(all).toContain('Beta Gadgets Ltd')
  expect(all).toContain('Leeds City Council')
  // One data source in the evidence: nothing to choose between, so no source filter.
  await expect(page.getByLabel('Data source')).toHaveCount(0)
})

test('search finds a case by supplier name or case ID, and Clear shows them all', async ({ page }) => {
  const seeded = await reset(page)
  await signInAs(page, 'analyst')
  await expect(rows(page)).toHaveCount(2)
  const search = page.getByRole('searchbox', { name: 'Search cases' })
  await search.fill('beta')
  await page.getByRole('button', { name: 'Search', exact: true }).click()
  await expect(rows(page)).toHaveCount(1)
  await expect(rows(page).first()).toContainText('Beta Gadgets Ltd')

  await search.fill(seeded[0].id.slice(0, 8))
  await search.press('Enter')
  await expect(rows(page)).toHaveCount(1)
  await expect(rows(page).first().getByRole('link')).toHaveText(seeded[0].id.slice(0, 8))

  await search.fill('no such supplier')
  await search.press('Enter')
  await expect(page.getByText('No cases match this search.')).toBeVisible()

  await page.getByRole('button', { name: 'Clear search' }).click()
  await expect(rows(page)).toHaveCount(2)
  await expect(search).toHaveValue('')
})

test('a rebuild between pages restarts the queue instead of mixing generations', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/?limit=1')
  await expect(rows(page)).toHaveCount(1)
  const rebuilt = await page.request.post('/__e2e/rebuild')
  expect(((await rebuilt.json()) as { generation: number }).generation).toBe(2)
  await page.getByRole('button', { name: 'Next page' }).click()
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
  await page.getByRole('button', { name: 'Next page' }).click()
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

test('the queue is the recovery review of the signed-in organisation, searched in full', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  // True for published and synthetic evidence alike.
  await expect(page.getByText('Review potential duplicate supplier payments within your organisation.')).toBeVisible()
  // The organisation is the server's name for the signed-in tenant, not an evidence source.
  await expect(page.getByRole('main').getByText('Organisation: Leeds (Representative Demo)')).toBeVisible()
  // Search runs on the server across the organisation's cases, not just the loaded page.
  await expect(page.getByRole('toolbar', { name: 'Find cases' })).toContainText("Searches all of your organisation's cases, not only this page.")
})

for (const { width, height } of [
  { width: 1280, height: 720 },
  { width: 1366, height: 768 },
  { width: 1536, height: 960 },
  { width: 1920, height: 1080 },
  { width: 2560, height: 1440 },
]) {
  test(`at ${width}×${height} the queue fits the width and its controls share one line`, async ({ page }) => {
    await page.setViewportSize({ width, height })
    await reset(page)
    await signInAs(page, 'analyst')
    const toolbar = page.getByRole('toolbar', { name: 'Find cases' })
    const controls = toolbar.locator('.MuiOutlinedInput-root, button')
    await expect(controls).toHaveCount(5) // search box, Search, Status, Family, Severity
    const boxes = await controls.evaluateAll((els) => els.map((e) => e.getBoundingClientRect()).map((r) => ({ top: r.top, height: r.height })))
    for (const b of boxes) {
      expect(Math.abs(b.height - boxes[0].height)).toBeLessThanOrEqual(1)
      expect(Math.abs(b.top - boxes[0].top)).toBeLessThanOrEqual(1)
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    // The navigation stays in view beside the work at every width.
    await expect(page.getByRole('navigation', { name: 'Sections' })).toBeVisible()
    // The search note sits below the controls, not between them.
    const note = await page.getByText("Searches all of your organisation's cases, not only this page.").boundingBox()
    expect(note && note.y).toBeGreaterThanOrEqual(boxes[0].top + boxes[0].height)
  })
}

test('choosing more cases per page restarts from the first page', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/?limit=1')
  const pager = page.getByRole('navigation', { name: 'Case pages' })
  await pager.getByRole('button', { name: 'Next page' }).click()
  await expect(pager).toContainText('2–2 of 2')
  await pager.getByLabel('Cases per page').selectOption('20')
  await expect(rows(page)).toHaveCount(2)
  // Both cases now fit on the first page, so the pager goes.
  await expect(pager).toHaveCount(0)
})

test('a decision moves its exposure out of the open figure and names it beside it', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst')
  const card = page.getByRole('region', { name: 'Case evidence' }).locator('.MuiPaper-root').filter({ hasText: 'Potential exposure' })
  const money = (text: string): number => Number(text.replace(/[£,]/g, ''))
  const total = (await card.locator('.metric-value').textContent()) ?? ''
  const table = page.getByRole('table', { name: /Cases/ })
  await expect(rows(page)).toHaveCount(2)
  const ids = await (await column(table, 'Case ID')).allTextContents()
  const exposure = (await (await column(table, 'Potential exposure')).allTextContents())[ids.indexOf(first.id.slice(0, 8))]
  await page.goto(`/#/cases/${first.id}`)
  await page.getByRole('radio', { name: /^Not a duplicate/ }).check()
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: Not a duplicate')).toBeVisible()
  await page.goto('/#/')
  const left = (money(total) - money(exposure)).toLocaleString('en-GB', { style: 'currency', currency: 'GBP' })
  await expect(card.locator('.metric-value')).toHaveText(left)
  await expect(card).toContainText(`${exposure} dismissed`)
  // The sealed figure stays, named as the total of every case found.
  await expect(page.getByRole('region', { name: 'Case evidence' })).toContainText(`Total ${total}: ${LABEL}`)
})
