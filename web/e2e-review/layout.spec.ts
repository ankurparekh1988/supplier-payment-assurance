import { expect, reset, signInAs, test } from './fixtures.ts'

// The enterprise shell: a sign-in card, a side navigation with honest "planned" entries,
// breadcrumbs on inner pages and the account popover.

test('signed out, the page is a sign-in card with a Microsoft button and no navigation', async ({ page }) => {
  await reset(page, 'none')
  await page.goto('/')
  const card = page.getByRole('region', { name: 'Sign in to Supplier Payment Assurance' })
  await expect(card).toBeVisible()
  await expect(card.getByRole('button', { name: 'Sign in with Microsoft' })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Sections' })).toHaveCount(0)
  await expect(page.getByRole('status')).toHaveText('Service ready')
})

test("the side navigation shows the analyst's areas only; only the recovery review is a link", async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const nav = page.getByRole('navigation', { name: 'Sections' })
  // The analyst reads invoices and reviews cases: Finance and Payment assurance, in
  // lifecycle order; compliance screening and audit evidence aren't theirs.
  await expect(nav.locator('.nav-group-title')).toHaveText(['Finance', 'Payment assurance'])
  await expect(nav.getByRole('link', { name: /Recovery review/ })).toHaveAttribute('aria-current', 'page')
  // The planned area is labelled and goes nowhere.
  await expect(nav.getByRole('link')).toHaveCount(1)
  for (const name of ['Invoice controls']) {
    const item = nav.getByRole('listitem').filter({ hasText: name })
    await expect(item).toContainText('Planned')
    await expect(item.locator('a, button')).toHaveCount(0)
  }
  const calls: string[] = []
  page.on('request', (r) => calls.push(r.url()))
  await nav.getByText('Invoice controls').click()
  await page.waitForTimeout(300)
  expect(calls).toEqual([])
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  // Service status moved into the navigation's foot, still reported in text.
  await expect(page.getByRole('status')).toHaveText('Service ready')
})

test('each role sees the areas its permissions allow, and an administrator no business area', async ({ page }) => {
  const nav = page.getByRole('navigation', { name: 'Sections' })
  const areas = {
    reviewer: ['Payment assurance', 'Compliance'],
    auditor: ['Finance', 'Payment assurance', 'Independent audit'],
    clerk: ['Finance'],
    admin: [],
  }
  for (const [person, groups] of Object.entries(areas)) {
    await reset(page)
    await signInAs(page, person)
    await expect(page.getByRole('banner')).toBeVisible()
    await expect(nav.locator('.nav-group-title'), person).toHaveText(groups)
  }
  await expect(nav).toContainText('No business areas for your role.')
})

test('the product name leads; the vendor mark sits beneath it', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const header = await page.getByRole('banner').innerText()
  expect(header.indexOf('Supplier Payment Assurance')).toBeGreaterThanOrEqual(0)
  expect(header.indexOf('Supplier Payment Assurance')).toBeLessThan(header.indexOf('Brackenford Assurance'))
})

test('a case page has breadcrumbs back to the recovery review', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const crumbs = page.getByRole('navigation', { name: 'Breadcrumb' })
  await expect(crumbs.getByText(`Case ${first.id.slice(0, 8)}`)).toHaveAttribute('aria-current', 'page')
  // On a case, the recovery review is the current section rather than the current page.
  await expect(page.getByRole('navigation', { name: 'Sections' }).getByRole('link', { name: /Recovery review/ })).toHaveAttribute(
    'aria-current',
    'true',
  )
  await expect(crumbs).toContainText('Payment assurance')
  await crumbs.getByRole('link', { name: 'Recovery review' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeFocused()
})

test('the account popover shows the person, role and organisation, and signs out', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await page.getByRole('navigation', { name: 'Account' }).getByRole('button').click()
  const popover = page.getByRole('dialog', { name: 'Account' })
  await expect(popover).toContainText('Payment assurance analyst · Leeds (Representative Demo)')
  await expect(popover).toContainText('Analyst')
  await popover.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('button', { name: 'Sign in with Microsoft' })).toBeVisible()
})

test("after signing out, another organisation's user sees none of the first one's data", async ({ page }) => {
  const cases = await reset(page, 'two-cases', true)
  const a = cases.filter((c) => c.tenant === 'a').map((c) => c.id.slice(0, 8))
  const [b] = cases.filter((c) => c.tenant === 'b')
  const rows = page.getByRole('table', { name: /Cases/ }).locator('tbody tr')
  await signInAs(page, 'analyst')
  await expect(page.getByRole('main')).toContainText('Organisation: Leeds (Representative Demo)')
  await expect(rows).toHaveCount(a.length)
  await page.getByRole('navigation', { name: 'Account' }).getByRole('button').click()
  await page.getByRole('dialog', { name: 'Account' }).getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('button', { name: 'Sign in with Microsoft' })).toBeVisible()

  // Tenant B's analyst, in the same tab: B's own name, in the header and workspace, and B's case only.
  await signInAs(page, 'analyst_b')
  const main = page.getByRole('main')
  await expect(main).toContainText('Organisation: Camden (Representative Demo)')
  await expect(page.getByRole('banner')).toContainText('Camden (Representative Demo)')
  await expect(rows).toHaveCount(1)
  await expect(rows.first()).toContainText(b.id.slice(0, 8))
  await expect(page.locator('body')).not.toContainText('Leeds (Representative Demo)')
  for (const id of a) await expect(main).not.toContainText(id)
  // A's case by its address is not found for B, with no hint it exists.
  await page.goto(`/#/cases/${cases.find((c) => c.tenant === 'a')?.id}`)
  await expect(page.getByRole('heading', { level: 1, name: 'Case not found' })).toBeVisible()
})

test.describe('on a phone', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('the navigation opens from the menu button and closes on choosing the recovery review', async ({ page }) => {
    const [first] = await reset(page)
    await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
    await expect(page.getByRole('navigation', { name: 'Sections' })).toBeHidden()
    await page.getByRole('button', { name: 'Open navigation' }).click()
    const nav = page.getByRole('navigation', { name: 'Sections' })
    await nav.getByRole('link', { name: /Recovery review/ }).click()
    await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
    await expect(nav).toBeHidden()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  })
})
