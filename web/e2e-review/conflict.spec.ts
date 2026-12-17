import type { Page } from '@playwright/test'
import { decisionCount, expect, reset, signInAs, test } from './fixtures.ts'

// Two analysts on one case: the second to submit is told the case changed, sees the
// current case, and the first decision is the only one recorded.

const choose = (page: Page, name: string) => page.getByRole('radio', { name: new RegExp(`^${name}`) }).check()

async function decideElsewhere(page: Page, caseId: string, decision: string): Promise<void> {
  const other = await page.context().browser()!.newContext({ baseURL: new URL(page.url()).origin })
  const tab = await other.newPage()
  await signInAs(tab, 'analyst2', 'fresh', `/#/cases/${caseId}`)
  await choose(tab, decision)
  await tab.getByRole('button', { name: 'Record decision' }).click()
  await expect(tab.getByText(`Decision recorded: ${decision}`)).toBeVisible()
  await other.close()
}

test('a decision on an older version is refused as changed, and the case reloads', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await choose(page, 'Not a duplicate')
  await decideElsewhere(page, first.id, 'Query with budget holder')
  await page.getByRole('button', { name: 'Record decision' }).click()
  // A pop-up that stays until closed, not a line inside the panel.
  const toast = page.getByRole('alert').filter({ hasText: 'Someone changed this case while you were viewing it.' })
  await expect(toast).toBeVisible()
  await expect(page.getByRole('region', { name: 'Decision' })).not.toContainText('Someone changed this case')
  await page.waitForTimeout(7000)
  await expect(toast).toBeVisible()
  await toast.getByRole('button', { name: 'Close' }).click()
  await expect(toast).toBeHidden()
  await expect(page.getByRole('tab', { name: 'Decisions (1)' })).toBeVisible()
  expect(await decisionCount(page, first.id)).toBe(1)
  // The reloaded case is still open, on its new version, and can be decided again.
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText(`${first.version + 1} (revision`)
  await expect(page.getByRole('button', { name: 'Record decision' })).toBeVisible()
})

test('a case decided by someone else meanwhile reloads as decided', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await choose(page, 'Credit cleared')
  await decideElsewhere(page, first.id, 'Not a duplicate')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(page.getByText('Someone changed this case while you were viewing it.', { exact: false })).toBeVisible()
  await expect(page.getByText('This case is decided.')).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toContainText('Dismissed')
  expect(await decisionCount(page, first.id)).toBe(1)
})
