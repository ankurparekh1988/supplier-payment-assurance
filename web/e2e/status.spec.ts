import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'

// SPA_EXPECT selects the scenario the CI smoke script has arranged: the database up
// ("ready") or stopped ("unavailable").
const expected = process.env.SPA_EXPECT === 'unavailable' ? 'unavailable' : 'ready'
const label = expected === 'ready' ? 'Service ready' : 'Service unavailable'

test(`status reports ${expected} in text, not colour alone`, async ({ page }) => {
  await page.goto('/')
  const status = page.getByRole('status')
  await expect(status).toHaveText(label)
  await expect(status).toHaveAttribute('data-state', expected)
})

test('check again is keyboard reachable and re-checks', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('status')).toHaveText(label)
  // The skip link and any sign-in button come first; the check is reachable after them.
  const button = page.getByRole('button', { name: 'Check again' })
  for (let i = 0; i < 5 && !(await button.evaluate((el) => el === document.activeElement)); i++)
    await page.keyboard.press('Tab')
  await expect(button).toBeFocused()
  // The re-check must actually call /ready again, not just leave the old text in place.
  const recheck = page.waitForRequest((request) => new URL(request.url()).pathname === '/ready')
  await page.keyboard.press('Enter')
  await recheck
  await expect(page.getByRole('status')).toHaveText(label)
})

test('page has no detectable accessibility violations', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('status')).toHaveText(label)
  const results = await new AxeBuilder({ page }).analyze()
  expect(results.violations).toEqual([])
})
