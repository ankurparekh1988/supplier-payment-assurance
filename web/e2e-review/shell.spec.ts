import { expect, reset, signInAs, test } from './fixtures.ts'

test.beforeEach(async ({ page }) => {
  await reset(page)
})

test('the skip link is the first Tab stop and moves focus to the main content', async ({ page }) => {
  await signInAs(page, 'analyst')
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  await page.keyboard.press('Tab')
  const skip = page.getByRole('link', { name: 'Skip to main content' })
  await expect(skip).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.locator('#main')).toBeFocused()
})

test('an unknown route says so, with a way back', async ({ page }) => {
  await signInAs(page, 'analyst', 'fresh', '/#/nope')
  await expect(page.getByRole('heading', { level: 1, name: 'Page not found' })).toBeVisible()
  await page.getByRole('link', { name: 'Back to cases' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
})

test('the header shows roles, never names or identifiers', async ({ page }) => {
  await signInAs(page, 'analyst')
  const account = page.getByRole('navigation', { name: 'Account' })
  await expect(account).toContainText('Signed in')
  await expect(account).toContainText('Payment assurance analyst')
  const header = (await page.locator('header').innerText()).toLowerCase()
  expect(header).not.toMatch(/@|[0-9a-f]{8}-[0-9a-f]{4}-/)
})

test('signing out returns to the signed-out view', async ({ page }) => {
  await signInAs(page, 'analyst')
  // Sign-out sits in the account popover at the top right.
  await page.getByRole('navigation', { name: 'Account' }).getByRole('button').click()
  await page.getByRole('dialog', { name: 'Account' }).getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toHaveCount(0)
})

test('a route change moves focus to the new page heading', async ({ page }) => {
  await signInAs(page, 'analyst', 'fresh', '/#/nope')
  await page.getByRole('link', { name: 'Back to cases' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeFocused()
})
