import type { Page, Request, Route } from '@playwright/test'
import { decisionCount, expect, reset, signInAs, test } from './fixtures.ts'

// An outcome the browser can't confirm (design §15.3): the choice stays locked to the
// same body and key; only a same-key retry or a moved readback resolves it.

const choose = (page: Page, name: string) => page.getByRole('radio', { name: new RegExp(`^${name}`) }).check()
const UNCONFIRMED = "We couldn't confirm the decision was saved. Try again: the same request is safe to repeat."
const isDecisionPost = (r: Request) => r.method() === 'POST' && r.url().endsWith('/decisions')
const detailOf = (id: string) => new RegExp(`/api/v1/cases/${id}$`)

function decisionPosts(page: Page): Request[] {
  const posts: Request[] = []
  page.on('request', (r) => isDecisionPost(r) && posts.push(r))
  return posts
}

/** Fail the next decision POST: after the server commits it, or before it arrives. */
async function dropNextDecision(page: Page, afterCommit: boolean): Promise<void> {
  let dropped = false
  await page.route('**/decisions', async (route: Route) => {
    if (dropped || route.request().method() !== 'POST') return route.fallback()
    dropped = true
    if (afterCommit) await route.fetch()
    await route.abort()
  })
}

test('lost before the server: the choice stays locked, and the retry records it once', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const posts = decisionPosts(page)
  await dropNextDecision(page, false)
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText(UNCONFIRMED)).toBeVisible()
  // The readback finds the case unchanged, which settles nothing.
  await page.waitForResponse(detailOf(first.id))
  await expect(page.getByRole('radio', { name: /^Credit cleared/ })).toBeDisabled()
  expect(await decisionCount(page, first.id)).toBe(0)
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByText('Decision recorded: Not a duplicate')).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
  const keys = await Promise.all(posts.map((p) => p.headerValue('Idempotency-Key')))
  expect(keys).toHaveLength(2)
  expect(keys[1]).toBe(keys[0])
})

test('committed but unconfirmed, with no readback: the same-key retry confirms it', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await dropNextDecision(page, true)
  await choose(page, 'Not a duplicate')
  // The readback fails too, so only the retry can settle the outcome.
  await page.route(detailOf(first.id), (route) => route.abort(), { times: 1 })
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText(UNCONFIRMED)).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByText('Recorded (confirmed on retry): Not a duplicate')).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('committed but unconfirmed: a moved readback shows the current case and its history', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const posts = decisionPosts(page)
  await dropNextDecision(page, true)
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  // Not reported as recorded: the page shows what the server now holds.
  await expect(page.getByText("We couldn't confirm your decision, and the case has changed since.", { exact: false })).toBeVisible()
  await expect(page.getByText('Decision recorded')).toHaveCount(0)
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('Dismissed')
  await expect(page.getByRole('tab', { name: 'Decisions (1)' })).toBeVisible()
  expect(posts).toHaveLength(1)
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('reloading after a lost answer shows the decided case and sends nothing', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await dropNextDecision(page, true)
  await choose(page, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await page.waitForResponse(detailOf(first.id))
  const posts = decisionPosts(page)
  await page.reload()
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('Dismissed')
  await expect(page.getByText('This case is decided.')).toBeVisible()
  await page.waitForTimeout(500)
  expect(posts).toHaveLength(0)
  expect(await decisionCount(page, first.id)).toBe(1)
})
