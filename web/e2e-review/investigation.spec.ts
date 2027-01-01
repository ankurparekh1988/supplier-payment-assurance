import type { Page } from '@playwright/test'
import { decisionCount, expect, reset, signInAs, test } from './fixtures.ts'

// The AI investigation tab against the real API, database, worker, validator and renderer.
// Only the model is scripted (tests/e2e/worker.py), so its drafts name "offline-fixture".

const panel = (page: Page) => page.getByRole('tabpanel', { name: 'AI investigation' })

async function openPanel(page: Page): Promise<void> {
  await page.getByRole('tab', { name: 'AI investigation' }).click()
  await expect(panel(page).getByRole('heading', { name: 'AI investigation' })).toBeVisible()
}

/** Run the offline worker until no investigation is waiting. */
async function work(page: Page, agent = true): Promise<void> {
  const response = await page.request.post('/__e2e/work', { data: { agent } })
  expect(((await response.json()) as { handled: string[] }).handled).toEqual(['done', 'done'])
}

/**
 * Hold the next investigation read. The server's answer is taken when `answer` resolves (on
 * arrival by default) and reaches the page only on `release`: an older answer, delivered late.
 */
function holdNextRead(page: Page, answer: Promise<void> = Promise.resolve()) {
  let arrived!: () => void
  let answered!: (body: string) => void
  let delivered!: () => void
  let release!: () => void
  const seen = new Promise<void>((r) => (arrived = r))
  const body = new Promise<string>((r) => (answered = r))
  const sent = new Promise<void>((r) => (delivered = r))
  const go = new Promise<void>((r) => (release = r))
  let taken = false
  void page.route(/\/api\/v1\/cases\/[^/]+\/investigation$/, async (route) => {
    if (route.request().method() !== 'GET' || taken) return route.fallback()
    taken = true
    arrived()
    await answer
    const response = await route.fetch()
    const text = await response.text()
    answered(text)
    await go
    await route.fulfill({ response, body: text })
    delivered()
  })
  return {
    seen,
    body,
    release: async () => {
      release()
      await sent
      // The answer is in the page; let it run its handlers and render.
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))
    },
  }
}

/** The draft and every link it carries are gone from the panel. */
async function noDraft(page: Page): Promise<void> {
  await expect(panel(page)).not.toContainText('AI-generated draft. Not a decision.')
  await expect(panel(page)).not.toContainText('The duplicate rule flagged this pair.')
  await expect(panel(page).getByRole('button', { name: /^Show (payment|flag|case facts)/ })).toHaveCount(0)
}

async function requestDraft(page: Page): Promise<void> {
  await openPanel(page)
  await panel(page).getByRole('button', { name: 'Request investigation' }).click()
  await expect(panel(page)).toContainText('Queued')
  await work(page)
  await expect(panel(page)).toContainText('AI-generated draft. Not a decision.')
}

test('the analyst requests, the worker publishes and the draft links to paged members and flags', async ({ page, cspViolations }) => {
  const cases = await reset(page)
  // One row a page, for this test's own requests: a link must follow a real cursor.
  const cursors: string[] = []
  await page.route(/\/api\/v1\/cases\/[^/]+\/(members|flags)(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url())
    if (url.searchParams.has('cursor')) cursors.push(url.pathname.split('/').at(-1)!)
    url.searchParams.set('limit', '1')
    await route.continue({ url: url.href })
  })
  const posts: string[] = []
  page.on('request', (r) => {
    if (r.method() === 'POST' && r.url().endsWith('/investigation')) posts.push(r.headers()['idempotency-key'])
  })
  // The case with three payments, so it has more than one flag.
  const facts = page.getByRole('region', { name: 'Case facts' })
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${cases[0].id}`)
  await expect(facts).toBeVisible()
  let id = cases[0].id
  if (!(await facts.innerText()).includes('Acme')) {
    id = cases[1].id
    await page.goto(`/#/cases/${id}`)
    await expect(facts).toContainText('Acme')
  }

  await openPanel(page)
  await expect(panel(page)).toContainText('No AI draft.')
  expect(posts).toEqual([]) // opening the tab asks for nothing

  // The request reaches the server, but its answer is lost: the retry repeats the same key.
  await page.route('**/investigation', async (route) => {
    if (route.request().method() !== 'POST' || posts.length > 1) return route.continue()
    await route.fetch()
    await route.abort()
  })
  await panel(page).getByRole('button', { name: 'Request investigation' }).click()
  await panel(page).getByRole('button', { name: 'Try again' }).click()
  await expect(panel(page)).toContainText('Queued')
  // Nothing to click while it waits: the page follows the run by itself.
  await expect(panel(page).getByRole('button')).toHaveCount(0)
  await expect(panel(page).getByRole('status')).toContainText('This page updates by itself')
  expect(posts).toHaveLength(2)
  expect(posts[1]).toBe(posts[0])

  await work(page)
  await expect(panel(page)).toContainText('AI-generated draft. Not a decision.')
  await expect(panel(page)).toContainText('Possible duplicate')
  await expect(panel(page)).toContainText('offline-fixture')
  // The same reason about two pairs: each line leads to its own two payments.
  const reasons = panel(page).getByRole('listitem').filter({ hasText: 'The duplicate rule flagged this pair.' })
  await expect(reasons).toHaveCount(2)
  const pairs = await reasons.evaluateAll((all) =>
    all.map((li) => [...li.querySelectorAll('[aria-label^="Show payment"]')].map((e) => e.getAttribute('aria-label')).join()),
  )
  expect(pairs.every((p) => p.split(',').length === 2)).toBe(true)
  expect(new Set(pairs).size).toBe(2)

  // The flag is on a later page: the link loads pages until it finds it.
  const cited = panel(page).getByRole('listitem').filter({ hasText: 'The duplicate rule (' })
  await cited.first().getByRole('button', { name: 'Show flag' }).click()
  const flags = page.getByRole('tabpanel', { name: /Flags/ })
  await expect(flags.locator('tr.located')).toHaveCount(1)
  await expect(flags.locator('tr.located')).toBeFocused()
  expect(cursors).toContain('flags')
  const ends = await flags.locator('tr.located [aria-label]').evaluateAll((all) => all.map((e) => e.getAttribute('aria-label')!))
  expect(ends).toHaveLength(2)

  // A payment is found on a later page, and even when a filter hides it.
  const members = page.getByRole('tabpanel', { name: /Member payments/ })
  await page.getByRole('tab', { name: /Member payments/ }).click()
  await expect(members.locator('tbody tr')).toHaveCount(3)
  expect(cursors).toContain('members')
  await members.getByLabel('Minimum amount').fill('1250')
  await members.getByLabel('Paid to').fill('2026-09-02')
  await expect(members.locator('tbody tr')).toHaveCount(1)
  const later = ends[1]
  await openPanel(page)
  await panel(page).getByRole('button', { name: `Show payment ${later}` }).first().click()
  await expect(members.locator('tbody tr')).toHaveCount(3)
  await expect(members.locator('tr.located').getByLabel(later)).toBeVisible()
  await expect(members.locator('tr.located')).toBeFocused()

  // A case fact goes to the case's own facts.
  await openPanel(page)
  await panel(page).getByRole('button', { name: 'Show case facts' }).click()
  await expect(facts).toBeFocused()

  // The draft decided nothing and filled nothing in.
  expect(await decisionCount(page, id)).toBe(0)
  const decision = page.getByRole('region', { name: 'Decision' })
  await expect(decision.getByRole('radio', { checked: true })).toHaveCount(0)
  await expect(facts).toContainText('To review')
  expect(posts).toHaveLength(2)
  expect(cspViolations).toEqual([])
})

test('a colleague reads the same draft, a reader without the right sees state only, and the auditor is refused', async ({ page, browser }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await requestDraft(page)
  await expect(panel(page)).toContainText('by you.')
  for (const person of ['analyst2', 'approver']) {
    const context = await browser.newContext({ baseURL: new URL(page.url()).origin })
    const other = await context.newPage()
    await signInAs(other, person, 'fresh', `/#/cases/${first.id}`)
    await openPanel(other)
    await expect(panel(other)).toContainText('by a colleague.')
    if (person === 'analyst2') {
      // Covering for the requester: the same draft, with asking again offered but secondary.
      await expect(panel(other)).toContainText('AI-generated draft. Not a decision.')
      await expect(panel(other)).toContainText('The duplicate rule flagged this pair.')
      await expect(panel(other).getByRole('button', { name: 'Request a new investigation' })).toHaveCount(1)
      await expect(panel(other)).toContainText('This uses another AI run.')
    } else {
      await expect(panel(other)).toContainText('Reading it needs permission to request investigations.')
      await expect(panel(other)).not.toContainText('The duplicate rule flagged this pair.')
      await expect(panel(other).getByRole('button', { name: 'Request a new investigation' })).toHaveCount(0)
    }
    await context.close()
  }
  // Auditors are refused the whole case page for now, and the investigation API itself.
  const context = await browser.newContext({ baseURL: new URL(page.url()).origin })
  const auditor = await context.newPage()
  await signInAs(auditor, 'auditor', 'fresh', `/#/cases/${first.id}`)
  await expect(auditor.getByRole('heading', { level: 1, name: 'Case unavailable' })).toBeVisible()
  await expect(auditor.getByRole('tab', { name: 'AI investigation' })).toHaveCount(0)
  const { access_token: token } = (await (await auditor.request.get('/__e2e/token?person=auditor')).json()) as { access_token: string }
  const answer = await auditor.request.get(`/api/v1/cases/${first.id}/investigation`, { headers: { Authorization: `Bearer ${token}` } })
  expect(answer.status()).toBe(403)
  expect(await answer.text()).not.toContain('claims')
  await context.close()
})

test('a decision after the draft withholds it as out of date', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await requestDraft(page)
  const decision = page.getByRole('region', { name: 'Decision' })
  await decision.getByRole('radio', { name: /Query with budget holder/ }).check()
  await decision.getByRole('button', { name: 'Record decision' }).click()
  await expect(panel(page)).toContainText('This draft is out of date')
  await expect(panel(page)).not.toContainText('The duplicate rule flagged this pair.')
})

test('an older draft response after a non-final decision is dropped and its links cleared', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await openPanel(page)
  await panel(page).getByRole('button', { name: 'Request investigation' }).click()
  await expect(panel(page)).toContainText('Queued')
  // The read that would show the draft is held while the analyst records a query.
  let answer!: () => void
  const held = holdNextRead(page, new Promise<void>((r) => (answer = r)))
  await held.seen // the page checks by itself
  await work(page)
  answer()
  expect(await held.body).toContain('"content":"available"')
  const decision = page.getByRole('region', { name: 'Decision' })
  await decision.getByRole('radio', { name: /Query with budget holder/ }).check()
  await decision.getByRole('button', { name: 'Record decision' }).click()
  await expect(panel(page)).toContainText('This draft is out of date')
  await held.release()
  await expect(panel(page)).toContainText('This draft is out of date')
  await noDraft(page)
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('an older draft response after a re-request is dropped and its links cleared', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await requestDraft(page)
  await expect(panel(page).getByRole('button', { name: /^Show payment/ }).first()).toBeVisible()
  // The re-request hides the first draft at once; its own read is answered only once the
  // second draft is published, then held while a newer read (after a query) goes past it.
  let answer!: () => void
  const held = holdNextRead(page, new Promise<void>((r) => (answer = r)))
  await panel(page).getByRole('button', { name: 'Request a new investigation' }).click()
  await held.seen
  await noDraft(page)
  await work(page)
  answer()
  expect(await held.body).toContain('"content":"available"')
  const decision = page.getByRole('region', { name: 'Decision' })
  await decision.getByRole('radio', { name: /Query with budget holder/ }).check()
  await decision.getByRole('button', { name: 'Record decision' }).click()
  await expect(panel(page)).toContainText('This draft is out of date')
  await held.release()
  await expect(panel(page)).toContainText('This draft is out of date')
  await noDraft(page)
})

test('a cited flag whose page fails resumes from that page, loading each page once', async ({ page }) => {
  const cases = await reset(page)
  const pages: string[] = []
  let failures = 0
  await page.route(/\/api\/v1\/cases\/[^/]+\/flags(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url())
    url.searchParams.set('limit', '1')
    const cursor = url.searchParams.get('cursor')
    // The first later page fails once; every page that answers is counted.
    if (cursor !== null && failures === 0) {
      failures += 1
      return route.fulfill({ status: 503, contentType: 'application/problem+json', body: '{"type":"about:blank","title":"Service unavailable","status":503,"code":"service_unavailable"}' })
    }
    pages.push(cursor ?? 'first')
    await route.continue({ url: url.href })
  })
  const facts = page.getByRole('region', { name: 'Case facts' })
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${cases[0].id}`)
  await expect(facts).toBeVisible()
  if (!(await facts.innerText()).includes('Acme')) {
    await page.goto(`/#/cases/${cases[1].id}`)
    await expect(facts).toContainText('Acme')
  }
  await requestDraft(page)
  const cited = panel(page).getByRole('listitem').filter({ hasText: 'The duplicate rule (' })
  const flags = page.getByRole('tabpanel', { name: /Flags/ })
  // As in the first test, this flag lies past the first one-row page.
  await cited.first().getByRole('button', { name: 'Show flag' }).click()
  await flags.getByRole('button', { name: 'Try again' }).click()
  await expect(flags.locator('tr.located')).toHaveCount(1)
  await expect(flags.locator('tr.located')).toBeFocused()
  expect(failures).toBe(1)
  expect(pages.length).toBe(new Set(pages).size)
})

test('a manual decision works with no draft', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await openPanel(page)
  await panel(page).getByRole('button', { name: 'Request investigation' }).click()
  await expect(panel(page)).toContainText('Queued')
  await work(page, false)
  await expect(panel(page)).toContainText("No AI draft. The investigation didn't finish: the AI agent isn't available here.")
  const decision = page.getByRole('region', { name: 'Decision' })
  await decision.getByRole('radio', { name: /Not a duplicate/ }).check()
  await decision.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: Not a duplicate')).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
})

test('a run that takes too long stops the checks and offers one', async ({ page }) => {
  const [first] = await reset(page)
  await page.clock.install()
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await openPanel(page)
  await panel(page).getByRole('button', { name: 'Request investigation' }).click()
  await expect(panel(page)).toContainText('Queued')
  // One check at a time: each is answered before the next is due.
  for (let i = 0; i < 100; i++) {
    const checked = page.waitForResponse((r) => r.url().endsWith('/investigation') && r.request().method() === 'GET', { timeout: 1500 }).catch(() => null)
    await page.clock.fastForward('00:05')
    if ((await checked) === null) break
  }
  await expect(panel(page)).toContainText('taking longer than usual')
  await work(page)
  await panel(page).getByRole('button', { name: 'Check again' }).click()
  await expect(panel(page)).toContainText('AI-generated draft. Not a decision.')
})
