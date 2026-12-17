import { expect, reset, signInAs, test } from './fixtures.ts'

test('the AI investigation area is labelled planned and is inert', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  // It has its own evidence tab, with room for findings, citations and confidence later.
  await page.getByRole('tab', { name: 'AI investigation (planned)' }).click()
  const region = page.getByRole('region', { name: 'AI investigation — planned, not available yet' })
  await expect(region).toBeVisible()
  await expect(region).toContainText('Nothing here is generated today and no model is called.')
  await expect(region.locator('button, input, select, textarea, a')).toHaveCount(0)
  const calls: string[] = []
  page.on('request', (r) => calls.push(r.url()))
  await region.scrollIntoViewIfNeeded()
  await region.click()
  await page.waitForTimeout(500)
  expect(calls).toEqual([])
})
