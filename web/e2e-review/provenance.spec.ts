import { expect, reset, signInAs, test } from './fixtures.ts'

// The demo's records are synthetic: every place that names the source says so, and no
// figure is presented as a council's actual loss.

test('the queue labels synthetic records and their exposure', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const evidence = page.getByRole('region', { name: 'Case evidence' })
  await expect(evidence).toContainText('Synthetic records: not an actual council loss.')
  await expect(evidence).toContainText('Evidence: Leeds City Council expenditure format · Synthetic data')
  const sources = page.getByRole('table', { name: /Cases/ }).locator('td[data-label="Data source"]')
  await expect(sources).toHaveText(['Leeds City Council expenditure format · Synthetic data', 'Leeds City Council expenditure format · Synthetic data'])
})

test('a case says its records are synthetic, beside its status', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const facts = page.getByRole('region', { name: 'Case facts' })
  await expect(facts).toContainText('Leeds City Council expenditure format · Synthetic data')
  await expect(facts).toContainText('Synthetic records: not an actual council loss.')
  await expect(page.locator('.provenance').first()).toHaveText('Leeds City Council expenditure format · Synthetic data')
})
