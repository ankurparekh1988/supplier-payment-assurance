import type { Page, Request } from '@playwright/test'
import { decisionCount, expect, reset, signInAs, test } from './fixtures.ts'

const choose = (page: Page, name: string) => page.getByRole('radio', { name: new RegExp(`^${name}`) }).check()
const decisionPosts = (page: Page): Request[] => {
  const posts: Request[] = []
  page.on('request', (r) => {
    if (r.method() === 'POST' && r.url().endsWith('/decisions')) posts.push(r)
  })
  return posts
}

test('a freshly signed-in analyst dismisses a case once', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: Not a duplicate')).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('Dismissed')
  await expect(page.getByText('This case is decided.')).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
  // The history gives the moment in UK time, with the zone named.
  await page.getByRole('tab', { name: 'Decisions (1)' }).click()
  await expect(page.getByRole('tabpanel', { name: /Decisions/ }).locator('tbody th').first()).toHaveText(/^\d{2}\/\d{2}\/\d{4} \d{2}:\d{2}:\d{2} (GMT|BST)$/)
})

test('the confirmation is a pop-up that closes on its own', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await choose(page, 'Query with budget holder')
  await page.getByRole('button', { name: 'Record decision' }).click()
  const toast = page.getByRole('alert').filter({ hasText: 'Decision recorded: Query with budget holder' })
  await expect(toast).toBeVisible()
  // Top right, where every decision outcome appears.
  const box = (await toast.boundingBox())!
  expect(box.y).toBeLessThan(120)
  expect(box.x + box.width).toBeGreaterThan(page.viewportSize()!.width * 0.75)
  await expect(toast).toBeHidden({ timeout: 10_000 })
  // Nothing stays behind above the decision area.
  await expect(page.getByText('Decision recorded')).toHaveCount(0)
})

test('a budget-holder query keeps the case open and moves its version', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await choose(page, 'Query with budget holder')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: Query with budget holder')).toBeVisible()
  const facts = page.getByRole('region', { name: 'Case facts' })
  await expect(facts).toContainText('To review')
  await expect(facts).toContainText(`${first.version + 1} (revision`)
  // The panel says when the budget holder was last asked, so a repeat is a deliberate choice.
  await expect(page.getByRole('region', { name: 'Decision' })).toContainText(
    /Last queried with the budget holder: \d{2}\/\d{2}\/\d{4} \d{2}:\d{2}:\d{2} (GMT|BST) \(1 query so far\)/,
  )
})

test('repeat queries stay allowed; the line names the latest and counts them', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const decision = page.getByRole('region', { name: 'Decision' })
  for (const count of ['1 query so far', '2 queries so far']) {
    await choose(page, 'Query with budget holder')
    await page.getByRole('button', { name: 'Record decision' }).click()
    await expect(decision).toContainText(`(${count})`)
  }
  const history = page.getByRole('tabpanel', { name: /Decisions/ })
  await page.getByRole('tab', { name: /Decisions/ }).click()
  const latest = (await history.locator('tbody tr th').first().textContent()) ?? ''
  await expect(decision).toContainText(`Last queried with the budget holder: ${latest}`)
})

test('a case never queried shows no last-query line', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('radio', { name: /^Not a duplicate/ })).toBeVisible()
  await expect(page.getByText('Last queried with the budget holder')).toHaveCount(0)
})

test('an older sign-in asks for a fresh one first, in the same click', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'stale', `/#/cases/${first.id}`)
  await choose(page, 'Duplicate: request recovery')
  const button = page.getByRole('button', { name: 'Sign in again and record' })
  await expect(button).toBeEnabled()
  await button.click()
  await expect(page.getByText('Decision recorded: Duplicate: request recovery')).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('Confirmed')
  expect(await decisionCount(page, first.id)).toBe(1)
})

test("the server's step-up answer wins over the pre-check, and the key is kept", async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'stale', `/#/cases/${first.id}`)
  // Make /me look fresh, so the pre-check is wrong and the server must refuse first.
  await page.route('**/api/v1/me', async (route) => {
    const response = await route.fetch()
    const body = { ...(await response.json()), fresh_auth_at: new Date().toISOString() }
    await route.fulfill({ response, json: body })
  })
  await page.reload()
  const posts = decisionPosts(page)
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  const again = page.getByRole('button', { name: 'Sign in again and record' })
  await expect(again).toBeEnabled()
  await again.click()
  await expect(page.getByText('Decision recorded: Not a duplicate')).toBeVisible()
  expect(posts).toHaveLength(2)
  const keys = await Promise.all(posts.map((p) => p.headerValue('Idempotency-Key')))
  expect(keys[0]).toBeTruthy()
  expect(keys[1]).toBe(keys[0])
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('a cancelled fresh sign-in records nothing; trying again works', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'stale', `/#/cases/${first.id}`)
  await page.evaluate(() => sessionStorage.setItem('e2e.mode', 'cancel'))
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Sign in again and record' }).click()
  // Told in a pop-up at the top right; the panel keeps only what to do next.
  const toast = page.getByRole('alert').filter({ hasText: "Fresh sign-in was cancelled; the decision wasn't recorded." })
  await expect(toast).toBeVisible()
  expect((await toast.boundingBox())!.y).toBeLessThan(120)
  await expect(page.getByRole('region', { name: 'Decision' })).toContainText('A fresh sign-in is needed to record this decision.')
  expect(await decisionCount(page, first.id)).toBe(0)
  await page.evaluate(() => sessionStorage.removeItem('e2e.mode'))
  await page.getByRole('button', { name: 'Sign in again and record' }).click()
  await expect(page.getByText('Decision recorded: Not a duplicate')).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('a double click records one decision', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const posts = decisionPosts(page)
  await choose(page, 'Query with budget holder')
  await page.getByRole('button', { name: 'Record decision' }).dblclick()
  await expect(page.getByText('Decision recorded: Query with budget holder')).toBeVisible()
  expect(posts).toHaveLength(1)
  expect(await decisionCount(page, first.id)).toBe(1)
})
