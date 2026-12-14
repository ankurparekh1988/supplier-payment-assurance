import type { Page } from '@playwright/test'
import { expect, reset, signInAs, test } from './fixtures.ts'

// A phone-width screen: nothing scrolls sideways, and tables become labelled cards.
test.use({ viewport: { width: 390, height: 844 } })

const fitsWidth = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)

test('the queue fits a phone screen, with each case as a labelled card', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const rows = page.getByRole('table', { name: /Cases/ }).locator('tbody tr')
  await expect(rows).toHaveCount(2)
  await expect(page.getByRole('navigation', { name: 'Account' })).toBeVisible()
  expect(await fitsWidth(page)).toBe(true)
  // Each cell carries its column name, shown beside the value on narrow screens.
  await expect(rows.first().locator('td[data-label="Potential exposure"]')).toBeVisible()
  // Number cells keep the column name on the left, like every other card line.
  await expect(rows.first().locator('td[data-label="Amount"]')).toHaveCSS('flex-direction', 'row')
  // The search button is button-sized, not stretched to the form's height.
  const search = (await page.getByRole('button', { name: 'Search', exact: true }).boundingBox())!
  expect(search.height).toBeLessThan(60)
})

test('a case and its decision fit a phone screen', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Decision' })).toBeVisible()
  expect(await fitsWidth(page)).toBe(true)
  await page.getByRole('tab', { name: /Flags/ }).click()
  expect(await fitsWidth(page)).toBe(true)
})

test('payment filters stay inside the panel on a phone screen', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const panel = page.getByRole('tabpanel', { name: /Member payments/ })
  await panel.locator('tbody tr').first().waitFor()
  const edge = (await panel.boundingBox())!
  for (const name of ['Paid from', 'Paid to', 'Minimum amount', 'Maximum amount']) {
    const box = (await panel.getByLabel(name).boundingBox())!
    expect(box.x + box.width, name).toBeLessThanOrEqual(edge.x + edge.width + 0.5)
  }
})
