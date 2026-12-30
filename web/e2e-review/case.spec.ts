import { column, expect, reset, signInAs, test } from './fixtures.ts'

const NOT_A_CASE = '0f0f0f0f-0000-4000-8000-000000000000'

test('the case file: facts, member payments from real rows, flags and history', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('heading', { level: 1 })).toHaveText(`Case ${first.id.slice(0, 8)}`)
  const facts = page.getByRole('region', { name: 'Case facts' })
  await expect(facts).toContainText('To review')
  await expect(facts).toContainText('£')
  await expect(facts).toContainText('Current')

  const members = page.getByRole('tabpanel', { name: /Member payments/ })
  await expect(members.getByRole('table')).toBeVisible()
  await expect(members.locator('tbody tr').first()).toContainText('Original')
  // A same-supplier case names its supplier once, in the facts, not on every row.
  await expect(facts).toContainText(/Acme Widgets Ltd|Beta Gadgets Ltd/)

  await page.getByRole('tab', { name: /Flags/ }).click()
  await expect(page.getByRole('tabpanel', { name: /Flags/ }).locator('tbody tr').first()).toBeVisible()

  await page.getByRole('tab', { name: /Decisions/ }).click()
  await expect(page.getByRole('tabpanel', { name: /Decisions/ })).toContainText('No decisions yet.')
})

test('arrow keys move between the evidence tabs', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const membersTab = page.getByRole('tab', { name: /Member payments/ })
  await membersTab.focus()
  await page.keyboard.press('ArrowRight')
  await expect(page.getByRole('tab', { name: /Flags/ })).toBeFocused()
  await expect(page.getByRole('tab', { name: /Flags/ })).toHaveAttribute('aria-selected', 'true')
  await page.keyboard.press('End')
  await expect(page.getByRole('tab', { name: 'AI investigation' })).toBeFocused()
  await page.keyboard.press('Home')
  await expect(membersTab).toBeFocused()
})

test('an unknown case is not found', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${NOT_A_CASE}`)
  await expect(page.getByRole('heading', { level: 1, name: 'Case not found' })).toBeVisible()
})

test("another tenant's real case is not found, with no hint it exists", async ({ page }) => {
  const cases = await reset(page, 'two-cases', true)
  const other = cases.find((c) => c.tenant === 'b')
  expect(other).toBeDefined()
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${other?.id}`)
  await expect(page.getByRole('heading', { level: 1, name: 'Case not found' })).toBeVisible()
})

test('an approver reads the case but gets no decision form', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'approver', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('heading', { level: 1 })).toHaveText(`Case ${first.id.slice(0, 8)}`)
  // The form follows the permissions the server reports, not a role name.
  await expect(page.getByText('Your role can read this case but not record a decision.')).toBeVisible()
  await expect(page.getByRole('radio')).toHaveCount(0)
})

test("a case whose evidence isn't current says so and offers no decision", async ({ page }) => {
  const [first] = await reset(page, 'stale')
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByText("This case's evidence isn't current.")).toBeVisible()
  await expect(page.getByRole('radio')).toHaveCount(0)
})

test('the Recovery review breadcrumb returns to the queue', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await page.getByRole('navigation', { name: 'Breadcrumb' }).getByRole('link', { name: 'Recovery review' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeFocused()
})

test('a same-supplier case names its supplier and source once; payments run original first, by date', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const facts = page.getByRole('region', { name: 'Case facts' })
  await expect(facts).toContainText(/Acme Widgets Ltd|Beta Gadgets Ltd/)
  await expect(facts).toContainText('Leeds City Council')
  const members = page.getByRole('tabpanel', { name: /Member payments/ })
  await expect(members.getByRole('columnheader', { name: 'Supplier' })).toHaveCount(0)
  await expect(members.getByRole('columnheader', { name: 'Source' })).toHaveCount(0)
  await expect(members.locator('tbody tr').first()).toBeVisible()
  const table = members.getByRole('table')
  const roles = await (await column(table, 'Role')).allTextContents()
  expect(roles[0]).toBe('Original')
  const dates = await (await column(table, 'Date')).allTextContents()
  const iso = dates.map((d) => d.split('/').reverse().join('-'))
  expect(iso.slice(1)).toEqual([...iso.slice(1)].sort())
  // The publication month, named, not a second copy of the date.
  await expect(members.getByRole('columnheader', { name: 'Published' })).toBeVisible()
  await expect((await column(table, 'Published')).first()).toHaveText(/^[A-Z][a-z]{2} \d{4}$/)
})

test("each payment shows its supplier's company status on that date, once the company is linked", async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const members = page.getByRole('tabpanel', { name: /Member payments/ })
  const table = members.getByRole('table')
  await expect(members.getByRole('columnheader', { name: 'Company on payment date' })).toBeVisible()
  await expect(members.locator('tbody tr').first()).toBeVisible()
  for (const cell of await (await column(table, 'Company on payment date')).allTextContents()) {
    expect(cell).toBe('Not verified')
  }
  // Both suppliers confirmed through the real resolver: Acme's company was incorporated
  // on 4 September 2026, between its payments; Beta's long before.
  const linked = await page.request.post('/__e2e/link-companies')
  expect(await linked.json()).toEqual({ linked: 2 })
  await page.reload()
  await expect(members.locator('tbody tr').first()).toBeVisible()
  const cells = await (await column(table, 'Company on payment date')).allTextContents()
  const dates = (await (await column(table, 'Date')).allTextContents()).map((d) => d.split('/').reverse().join('-'))
  expect(cells.length).toBeGreaterThan(0)
  cells.forEach((cell, i) => {
    expect(cell).toMatch(/operator-confirmed · checked \d{2}\/\d{2}\/\d{4}$/)
    expect(cell).toMatch(/now active/)
    const status = cell.startsWith('Not yet incorporated') ? 'before' : cell.startsWith('Existed on this date') ? 'existed' : 'other'
    if (cell.includes('01500001')) expect(status).toBe(dates[i] < '2026-09-04' ? 'before' : 'existed')
    else expect(cell).toContain('01500002')
  })
})

test('payments sort by date or amount and filter by date and amount range', async ({ page }) => {
  await reset(page)
  // The three-payment case: £1,250.00 on 2, 5 and 8 September 2026.
  await signInAs(page, 'analyst')
  await page.getByRole('row', { name: /Acme Widgets Ltd/ }).getByRole('link').click()
  const members = page.getByRole('tabpanel', { name: /Member payments/ })
  const rowsIn = members.locator('tbody tr')
  await expect(rowsIn).toHaveCount(3)

  await members.getByRole('button', { name: /Date/ }).click()
  await expect(members.getByRole('columnheader', { name: /Date/ })).toHaveAttribute('aria-sort', 'ascending')
  await members.getByRole('button', { name: /Date/ }).click()
  await expect(members.getByRole('columnheader', { name: /Date/ })).toHaveAttribute('aria-sort', 'descending')
  await expect((await column(members.getByRole('table'), 'Date')).first()).toHaveText('08/09/2026')

  await members.getByRole('button', { name: /Amount/ }).click()
  await expect(members.getByRole('columnheader', { name: /Amount/ })).toHaveAttribute('aria-sort', 'ascending')

  await members.getByLabel('Paid from').fill('2026-09-04')
  await expect(rowsIn).toHaveCount(2)
  await expect(members).toContainText('Showing 2 of 3 payments')
  // Within the case's bounds but below every payment.
  await members.getByLabel('Maximum amount').fill('100')
  await expect(rowsIn).toHaveCount(0)
  await expect(members).toContainText('No payments match these filters.')
  await members.getByRole('button', { name: 'Clear filters' }).click()
  await expect(rowsIn).toHaveCount(3)
})

test('each decision is a compact, full-width option that names its effect', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const decision = page.getByRole('region', { name: 'Decision' })
  const query = decision.getByRole('radio', { name: /Query with budget holder/ })
  await decision.getByText('Query with budget holder').click()
  await expect(query).toBeChecked()
  const card = decision.locator('label.choice').filter({ hasText: 'Query with budget holder' })
  await expect(card).toContainText('keeps the case open')
  const [cardBox, panelBox] = [await card.boundingBox(), await decision.boundingBox()]
  expect(cardBox && panelBox && cardBox.width / panelBox.width).toBeGreaterThan(0.8)
  // A compact option: one radio row with its effect, not a tall card.
  expect(cardBox && cardBox.height).toBeLessThanOrEqual(64)
  // The two dismissals say what each one finds, not only that both dismiss.
  const option = (name: string) => decision.locator('label.choice').filter({ hasText: name })
  await expect(option('Not a duplicate')).toContainText('separate payments; dismisses the case')
  await expect(option('Credit cleared')).toContainText('was a duplicate, already refunded; dismisses the case')
})

test("the payment filters offer only the case's own dates and amounts, and explain a value outside them", async ({ page }) => {
  await reset(page)
  // The three-payment case: £1,250.00 on 2, 5 and 8 September 2026.
  await signInAs(page, 'analyst')
  await page.getByRole('row', { name: /Acme Widgets Ltd/ }).getByRole('link').click()
  const members = page.getByRole('tabpanel', { name: /Member payments/ })
  await expect(members.locator('tbody tr')).toHaveCount(3)
  await expect(members.getByLabel('Paid from')).toHaveAttribute('min', '2026-09-02')
  await expect(members.getByLabel('Paid to')).toHaveAttribute('max', '2026-09-08')
  await expect(members.getByLabel('Maximum amount')).toHaveAttribute('max', '1250.00')
  await members.getByLabel('Maximum amount').fill('5000')
  await expect(members.getByText('At most £1,250.00, the largest payment.')).toBeVisible()
  // A value outside the bounds is not applied, so every payment still shows.
  await expect(members.locator('tbody tr')).toHaveCount(3)
})

for (const [min, max] of [['-5', '1250'], ['-5', '2000'], ['-1250', '100']]) {
  test(`a negative minimum (${min}) is explained and not applied, with a maximum of ${max}`, async ({ page }) => {
    await reset(page)
    await signInAs(page, 'analyst')
    await page.getByRole('row', { name: /Acme Widgets Ltd/ }).getByRole('link').click()
    const members = page.getByRole('tabpanel', { name: /Member payments/ })
    const rowsIn = members.locator('tbody tr')
    await expect(rowsIn).toHaveCount(3)
    await members.getByLabel('Minimum amount').pressSequentially(min)
    await members.getByLabel('Maximum amount').pressSequentially(max)
    await expect(members.getByText('£0.00 or more.')).toBeVisible()
    // Only valid values filter: £100 leaves none, a valid or explained maximum leaves all three.
    await expect(rowsIn).toHaveCount(max === '100' ? 0 : 3)
  })
}

test("a case refreshed while an older page loads shows only the refreshed case's rows", async ({ page }) => {
  const cases = await reset(page)
  // One flag a page, so "Show more" sends a cursor request that can be held.
  let releaseOlder!: () => void
  const older = new Promise<void>((r) => (releaseOlder = r))
  let heldOlder!: () => void
  const held = new Promise<void>((r) => (heldOlder = r))
  let olderDone!: () => void
  const olderDelivered = new Promise<void>((r) => (olderDone = r))
  const firstPages: string[] = []
  let holding = false
  await page.route(/\/api\/v1\/cases\/[^/]+\/flags(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url())
    url.searchParams.set('limit', '1')
    if (!url.searchParams.has('cursor')) {
      const response = await route.fetch({ url: url.href })
      await route.fulfill({ response })
      firstPages.push(url.href) // answered
      return
    }
    if (!holding) return route.continue({ url: url.href })
    holding = false
    const response = await route.fetch({ url: url.href })
    heldOlder()
    await older
    await route.fulfill({ response })
    olderDone()
  })
  const facts = page.getByRole('region', { name: 'Case facts' })
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${cases[0].id}`)
  await expect(facts).toBeVisible()
  if (!(await facts.innerText()).includes('Acme')) {
    await page.goto(`/#/cases/${cases[1].id}`)
    await expect(facts).toContainText('Acme')
  }
  const flags = page.getByRole('tabpanel', { name: /Flags/ })
  await page.getByRole('tab', { name: /Flags/ }).click()
  await expect(flags.locator('tbody tr')).toHaveCount(1)
  const before = firstPages.length

  // Request A: the next page, held.
  holding = true
  await flags.getByRole('button', { name: 'Show more' }).click()
  await held
  // A decision refreshes the case, which starts request B for its first page.
  const decision = page.getByRole('region', { name: 'Decision' })
  await decision.getByRole('radio', { name: /Query with budget holder/ }).check()
  await decision.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded')).toBeVisible()
  // B is sent and answered while A is still held.
  await expect.poll(() => firstPages.length, { timeout: 10_000 }).toBe(before + 1)
  await expect(flags.locator('tbody tr')).toHaveCount(1)
  // A arrives after B: B's one row and its cursor stay.
  releaseOlder()
  await olderDelivered
  await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))
  await expect(flags.locator('tbody tr')).toHaveCount(1)
  await expect(flags.getByRole('button', { name: 'Show more' })).toBeEnabled()
})
