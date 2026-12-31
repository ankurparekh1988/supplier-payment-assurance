import type { Page } from '@playwright/test'
import { expect, signInAs, test } from './fixtures.ts'

// Synthetic months June 2026 to January 2027: Acme's 6,000.00 on 15/09 is an unusual amount paid after
// its company's dissolution on 01/09, against six fortnightly 100.00 payments (one by procurement card);
// Beta's -300.00 credit has no matching payment. Unlinked suppliers' payments are counted as not evaluated.

type Anomaly = { id: string; version: number; amount: string }

async function anomalies(page: Page): Promise<Anomaly[]> {
  const response = await page.request.post('/__e2e/reset', { data: { world: 'anomalies' } })
  expect(response.ok()).toBe(true)
  return ((await response.json()) as { anomalies: Anomaly[] }).anomalies
}

const choose = (page: Page, name: string) => page.getByRole('radio', { name: new RegExp(`^${name}`) }).check()

test('the anomaly queue shows both figures apart and the payments not evaluated', async ({ page }) => {
  const found = await anomalies(page)
  expect(found.map((a) => a.amount)).toEqual(['6000.00', '-300.00'])
  await signInAs(page, 'analyst')
  const queues = page.getByRole('navigation', { name: 'Recovery queues' })
  await expect(queues.getByRole('link', { name: 'Duplicates' })).toHaveAttribute('aria-current', 'page')
  await expect(page.getByRole('region', { name: 'Separate figures' })).toContainText('Paid after dissolution (gross)')
  await queues.getByRole('link', { name: 'Anomalies' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Payment anomaly review' })).toBeVisible()
  const figures = page.getByRole('region', { name: 'Separate figures' })
  await expect(figures).toContainText('Potential duplicate exposure')
  await expect(figures).toContainText('£6,000.00')
  await expect(figures).toContainText('Separate measures: they may overlap; not added.')
  const gaps = page.getByRole('region', { name: 'Not evaluated' })
  await expect(gaps).toContainText('supplier not linked to a company')
  const rows = page.getByRole('table', { name: /Anomaly cases/ }).locator('tbody tr')
  await expect(rows).toHaveCount(2)
  await expect(rows.first()).toContainText('Paid after dissolution')
  await expect(rows.first()).toContainText('Unusual amount')
  await expect(rows.nth(1)).toContainText('No exposure measure')
})

test('an analyst queries the budget holder, then records no issue', async ({ page }) => {
  const [, credit] = await anomalies(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/anomalies/${credit.id}`)
  await expect(page.getByRole('heading', { level: 1, name: /^Anomaly case / })).toBeVisible()
  const rules = page.getByRole('tabpanel', { name: 'Rules' })
  await expect(rules).toContainText('Unmatched credit')
  await expect(rules).toContainText('Flagged')
  const facts = page.getByRole('region', { name: 'Case facts' })
  await choose(page, 'Budget holder query')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: Budget holder query')).toBeVisible()
  await expect(facts.getByText('To review', { exact: true })).toBeVisible()
  const version = facts.locator('div', { has: page.getByText('Version', { exact: true }) })
  await expect(version).toContainText(String(credit.version + 1))
  await choose(page, 'No issue')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Decision recorded: No issue')).toBeVisible()
  await expect(page.getByText('This case is decided.')).toBeVisible()
  await page.getByRole('tab', { name: 'Decisions (2)' }).click()
  const history = page.getByRole('tabpanel', { name: /Decisions/ })
  await expect(history).toContainText('Budget holder query')
  await expect(history).toContainText('No issue')
})

test('a compliance reviewer reads the case but has no decision form', async ({ page }) => {
  const [acme] = await anomalies(page)
  await signInAs(page, 'reviewer', 'fresh', `/#/cases/anomalies/${acme.id}`)
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('Acme Widgets Ltd')
  await expect(page.getByText('Your role can read this case but not record a decision.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Record decision' })).toHaveCount(0)
  const used = page.getByRole('table', { name: /Earlier payments the history rules used/ }).locator('tbody tr')
  await expect(used).toHaveCount(6)
  await expect(used.first()).toContainText('17/06/2026')
  await expect(used.first()).toContainText('£100.00')
  await expect(used.filter({ hasText: 'Procurement card' })).toHaveCount(1)
  await expect(used.filter({ hasText: 'Procurement card' })).toContainText('13/07/2026')
  await expect(page.getByText(/as published by Sep 2026/)).toBeVisible()
})

test('with no anomaly runs the queue claims nothing was evaluated', async ({ page }) => {
  expect((await page.request.post('/__e2e/reset', { data: { world: 'none' } })).ok()).toBe(true)
  await signInAs(page, 'analyst', 'fresh', '/#/cases/anomalies')
  const gaps = page.getByRole('region', { name: 'Not evaluated' })
  await expect(gaps).toContainText('No gaps recorded in available runs.')
  await expect(gaps).not.toContainText('evaluated every payment')
})

test('a decision on an older version is refused as changed, and the case reloads', async ({ page }) => {
  const [acme] = await anomalies(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/anomalies/${acme.id}`)
  await choose(page, 'Recovery requested')
  const other = await page.context().browser()!.newContext({ baseURL: new URL(page.url()).origin })
  const tab = await other.newPage()
  await signInAs(tab, 'analyst2', 'fresh', `/#/cases/anomalies/${acme.id}`)
  await choose(tab, 'Budget holder query')
  await tab.getByRole('button', { name: 'Record decision' }).click()
  await expect(tab.getByText('Decision recorded: Budget holder query')).toBeVisible()
  await other.close()
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByRole('alert').filter({ hasText: 'Someone changed this case while you were viewing it.' })).toBeVisible()
  await expect(page.getByRole('tab', { name: 'Decisions (1)' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Record decision' })).toBeVisible()
})
