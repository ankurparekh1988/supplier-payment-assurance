import { expect, reset, signInAs, test } from './fixtures.ts'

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
  await expect(members.locator('tbody tr').first()).toContainText(/Acme Widgets Ltd|Beta Gadgets Ltd/)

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
  await expect(page.getByRole('tab', { name: /Linked cases/ })).toBeFocused()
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
  await expect(page.getByText('Only assurance analysts record decisions.')).toBeVisible()
  await expect(page.getByRole('radio')).toHaveCount(0)
})

test("a case whose evidence isn't current says so and offers no decision", async ({ page }) => {
  const [first] = await reset(page, 'stale')
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByText("This case's evidence isn't current.")).toBeVisible()
  await expect(page.getByRole('radio')).toHaveCount(0)
})

test('the back link returns to the queue', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await page.getByRole('link', { name: 'Back to cases' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Cases' })).toBeFocused()
})
