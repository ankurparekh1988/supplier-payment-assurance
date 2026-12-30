import { expect, reset, signInAs, test } from './fixtures.ts'

// One synthetic screening case: tenant A's "Synthetic Sanctioned Trading Ltd" against the
// synthetic list's entry SYN0001, a name-only Possible match designated 01/03/2022.

test('a compliance reviewer dismisses a possible match as a false positive', async ({ page }) => {
  await reset(page, 'screening')
  await signInAs(page, 'reviewer')
  const nav = page.getByRole('navigation', { name: 'Sections' })
  await nav.getByRole('link', { name: /Supplier screening/ }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Supplier screening' })).toBeVisible()
  await expect(nav.getByRole('link', { name: /Supplier screening/ })).toHaveAttribute('aria-current', 'page')
  await expect(page.getByRole('combobox', { name: 'Status' })).toHaveValue('OPEN')
  await expect(page.getByText('1 case · strong matches first')).toBeVisible()
  // Strong and possible matches are told apart in words, not only by colour.
  const possible = page.getByRole('region', { name: /Possible matches/ })
  await expect(possible).toContainText('Synthetic Sanctioned Trading Ltd')
  await expect(possible).toContainText('SYN0001')
  await expect(possible).toContainText('Possible match')
  await expect(page.getByRole('region', { name: /Strong matches/ })).toHaveCount(0)

  await possible.getByRole('link', { name: /^Screening case / }).click()
  await expect(page.getByRole('heading', { level: 1, name: /^Screening case / })).toBeVisible()
  await expect(nav.getByRole('link', { name: /Supplier screening/ })).toHaveAttribute('aria-current', 'true')
  const facts = page.getByRole('region', { name: 'Case facts' })
  await expect(facts).toContainText('Synthetic Sanctioned Trading Ltd')
  await expect(facts.getByText('Open', { exact: true })).toBeVisible()
  const evidence = page.getByRole('tabpanel', { name: 'Compliance' })
  await expect(evidence).toContainText('Name only: no identifier agrees.')
  await expect(evidence).toContainText('01/03/2022')
  await expect(evidence).toContainText(/28\/12\/2026 \(load \d+\)/)
  await expect(evidence).toContainText('1 payment totalling £1,250.00 on or after 01/03/2022.')

  const record = page.getByRole('button', { name: 'Record decision' })
  await page.getByRole('radio', { name: /^False positive/ }).check()
  // A comment is required before the decision can be sent.
  await expect(record).toBeDisabled()
  await page.getByRole('textbox', { name: 'Comment' }).fill('Different company: synthetic test')
  await record.click()
  await expect(page.getByText('Decision recorded: False positive')).toBeVisible()
  await expect(facts.getByText('False positive', { exact: true })).toBeVisible()
  await expect(page.getByText('This case is decided.')).toBeVisible()

  await page.getByRole('tab', { name: 'Decisions (1)' }).click()
  const history = page.getByRole('tabpanel', { name: /Decisions/ })
  await expect(history).toContainText('False positive')
  await expect(history).toContainText('Different company: synthetic test')
  await expect(history).toContainText('Compliance reviewer')
})

test('an analyst has no screening entry and is refused on the route', async ({ page }) => {
  await reset(page, 'screening')
  await signInAs(page, 'analyst', 'fresh', '/#/cases/screening')
  await expect(page.getByText("Your role can't view screening cases.")).toBeVisible()
  const nav = page.getByRole('navigation', { name: 'Sections' })
  await expect(nav.getByRole('link', { name: /Recovery review/ })).toBeVisible()
  await expect(nav).not.toContainText('Supplier screening')
  await expect(page.getByRole('table')).toHaveCount(0)
})
