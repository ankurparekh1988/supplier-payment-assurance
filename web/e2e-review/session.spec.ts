import type { Page } from '@playwright/test'
import { decisionCount, expect, reset, signInAs, test } from './fixtures.ts'

// Session boundaries: an answer that arrives after sign-out, an account switch with an
// unconfirmed decision, and leaving a case mid-submit never show or send stale work.

const choose = (page: Page, name: string) => page.getByRole('radio', { name: new RegExp(`^${name}`) }).check()

async function signOut(page: Page): Promise<void> {
  await page.getByRole('navigation', { name: 'Account' }).getByRole('button').click()
  await page.getByRole('dialog', { name: 'Account' }).getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('button', { name: 'Sign in with Microsoft' })).toBeVisible()
}

function hold(): { held: Promise<void>; release: () => void } {
  let release = () => {}
  const held = new Promise<void>((r) => (release = r))
  return { held, release }
}

test('a case answer that arrives after sign-out is never shown', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst')
  const { held, release } = hold()
  await page.route(new RegExp(`/api/v1/cases/${first.id}$`), async (route) => {
    await held
    await route.continue()
  })
  const requested = page.waitForRequest(new RegExp(`/api/v1/cases/${first.id}$`))
  await page.goto(`/#/cases/${first.id}`)
  await requested
  await signOut(page)
  release()
  await page.waitForTimeout(500)
  await expect(page.getByRole('region', { name: 'Case facts' })).toHaveCount(0)
  await expect(page.locator('body')).not.toContainText('£1,250.00')
})

test("after an account switch, the first analyst's unconfirmed decision is never sent", async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await page.route('**/decisions', (route) => (route.request().method() === 'POST' ? route.abort() : route.fallback()), { times: 1 })
  await choose(page, 'Not a duplicate')
  const sent = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/decisions'))
  await page.getByRole('button', { name: 'Record decision' }).click()
  const key = await (await sent).headerValue('Idempotency-Key')
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible()
  await signOut(page)
  const keys: (string | null)[] = []
  page.on('request', (r) => r.method() === 'POST' && r.url().endsWith('/decisions') && keys.push(r.headers()['idempotency-key'] ?? null))
  // A full load as the second analyst in the same tab, then the same case.
  await signInAs(page, 'analyst2')
  await page.goto(`/#/cases/${first.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  // A clean form for the new person: nothing chosen, nothing locked, no retry.
  await expect(page.getByRole('button', { name: 'Try again' })).toHaveCount(0)
  await expect(page.getByRole('radio', { name: /^Not a duplicate/ })).not.toBeChecked()
  await choose(page, 'Credit cleared')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: Credit cleared')).toBeVisible()
  expect(keys).toHaveLength(1)
  expect(keys[0]).not.toBe(key)
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('leaving a case mid-submit shows no outcome on the next page', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const { held, release } = hold()
  await page.route('**/decisions', async (route) => {
    if (route.request().method() === 'POST') await held
    await route.fallback()
  })
  await choose(page, 'Not a duplicate')
  const sent = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/decisions'))
  await page.getByRole('button', { name: 'Record decision' }).click()
  await sent
  await page.getByRole('navigation', { name: 'Breadcrumb' }).getByRole('link', { name: 'Recovery review' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  release()
  await page.waitForTimeout(1000)
  await expect(page.getByText('Decision recorded')).toHaveCount(0)
  // Leaving cancels the page's request, so the server records it at most once.
  expect(await decisionCount(page, first.id)).toBeLessThanOrEqual(1)
})

test('a session that ends while the queue is open asks for sign-in, not a load error', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  // The page's own reads finish first, so the search is what meets the ended session.
  await expect(page.getByRole('table', { name: /Cases/ }).locator('tbody tr')).toHaveCount(2)
  await expect(page.getByRole('region', { name: 'Case evidence' })).toContainText('Up to date')
  // Fifteen idle minutes on the server.
  expect((await page.request.post('/__e2e/session', { data: { person: 'analyst', state: 'expired' } })).ok()).toBe(true)
  await page.getByRole('searchbox', { name: 'Search cases' }).fill('Acme')
  await page.getByRole('button', { name: 'Search', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Your session has ended' })).toBeVisible()
  await expect(page.getByText("The case list couldn't be loaded.")).toHaveCount(0)
  await page.getByRole('button', { name: 'Sign in again' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
})

test('after 15 still minutes the page is replaced by sign-in, and signing in again opens the case list', async ({ page }) => {
  const [first] = await reset(page)
  await page.clock.install()
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  // Reading without any request for most of the limit leaves the page in place.
  await page.clock.fastForward('14:00')
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  // Past the limit the data goes, with no click needed.
  await page.clock.fastForward('01:30')
  await expect(page.getByRole('heading', { name: 'Your session has ended' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Sign in again' }).click()
  // The person chooses where to go from the case list.
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  expect(new URL(page.url()).hash).toBe('#/')
})

test('opening a case link without a session signs in to the case list', async ({ page }) => {
  const [first] = await reset(page)
  await page.goto(`/#/cases/${first.id}`)
  await page.getByRole('button', { name: 'Sign in with Microsoft' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  expect(new URL(page.url()).hash).toBe('#/')
})

test('moving in the page keeps the session: the page tells the server, and only stillness signs out', async ({ page }) => {
  await reset(page)
  await page.clock.install()
  await signInAs(page, 'analyst')
  await expect(page.getByRole('table', { name: /Cases/ }).locator('tbody tr')).toHaveCount(2)
  await page.clock.fastForward('10:00')
  const kept = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/me' && r.ok())
  // Reading and moving the mouse, without anything that loads data.
  await page.mouse.move(200, 300)
  await page.mouse.move(400, 320)
  await page.clock.fastForward('01:00')
  await kept
  // Twenty-one minutes after sign-in, still in place.
  await page.clock.fastForward('10:00')
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Your session has ended' })).toHaveCount(0)
  // Fifteen still minutes after the last movement, the page goes.
  await page.clock.fastForward('06:00')
  await expect(page.getByRole('heading', { name: 'Your session has ended' })).toBeVisible()
})

test('a request resets the idle limit', async ({ page }) => {
  await reset(page)
  await page.clock.install()
  await signInAs(page, 'analyst')
  await expect(page.getByRole('table', { name: /Cases/ }).locator('tbody tr')).toHaveCount(2)
  await page.clock.fastForward('10:00')
  const answered = page.waitForResponse((r) => r.url().includes('/api/v1/cases?') && r.ok())
  await page.getByLabel('Severity').selectOption('HIGH')
  await answered
  await page.clock.fastForward('10:00')
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Your session has ended' })).toHaveCount(0)
})

test('signing in goes to Microsoft once and that sign-in starts the session', async ({ page }) => {
  await reset(page)
  const trips: string[] = []
  page.on('request', (r) => {
    const path = new URL(r.url()).pathname
    if (path === '/__e2e/step-up' || path.startsWith('/api/v1/step-up') || path.startsWith('/api/v1/sign-in')) trips.push(path)
  })
  await page.goto('/')
  await page.getByRole('button', { name: 'Sign in with Microsoft' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  // The nonce, one interactive sign-in carrying it, and the session: no second trip.
  expect(trips).toEqual(['/api/v1/sign-in/nonce', '/__e2e/step-up', '/api/v1/step-up/complete'])
})

test("a sign-in that can't start says so and can be tried again", async ({ page }) => {
  await reset(page)
  await page.route('**/api/v1/sign-in/nonce', (route) => route.abort(), { times: 1 })
  await page.goto('/')
  await page.getByRole('button', { name: 'Sign in with Microsoft' }).click()
  await expect(page.getByText("Sign-in couldn't start. Try again.")).toBeVisible()
  await page.getByRole('button', { name: 'Sign in with Microsoft' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
})

for (const [status, code, text] of [
  [400, 'tenant_required', "You belong to several organisations; choosing one isn't available yet."],
  [403, 'forbidden', "Your role can't use this service."],
] as const) {
  test(`a sign-in refused with ${code} says why`, async ({ page }) => {
    await reset(page)
    await page.route('**/api/v1/step-up/complete', (route) =>
      route.fulfill({ status, contentType: 'application/problem+json', body: JSON.stringify({ type: 'about:blank', title: 'x', status, code }) }),
    )
    await page.goto('/')
    await page.getByRole('button', { name: 'Sign in with Microsoft' }).click()
    await expect(page.getByRole('heading', { name: 'Access not available' })).toBeVisible()
    await expect(page.getByText(text)).toBeVisible()
  })
}
