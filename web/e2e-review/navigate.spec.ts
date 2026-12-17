import { expect, reset, signInAs, test } from './fixtures.ts'

// Moving between pages by link and by the browser's Back button, not by loading a URL.
test('a case opens from the queue, and the Recovery review breadcrumb reloads the queue', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/')
  const rows = page.getByRole('table').locator('tbody tr')
  await expect(rows).toHaveCount(2)

  await page.getByRole('link', { name: `Case ${first.id.slice(0, 8)}` }).click()
  await expect(page.getByRole('heading', { level: 1 })).toHaveText(`Case ${first.id.slice(0, 8)}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('To review')

  await page.getByRole('navigation', { name: 'Breadcrumb' }).getByRole('link', { name: 'Recovery review' }).click()
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Duplicate recovery review')
  await expect(rows).toHaveCount(2)
})

test("the browser's Back and Forward buttons load each page", async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', '/#/')
  await page.getByRole('link', { name: `Case ${first.id.slice(0, 8)}` }).click()
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()

  await page.goBack()
  await expect(page.getByRole('table').locator('tbody tr')).toHaveCount(2)
  await page.goForward()
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('To review')
})
