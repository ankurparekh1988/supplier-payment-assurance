import { expect, reset, signInAs, test } from './fixtures.ts'

// The case page on laptops and monitors: a full-width summary, then the evidence (about
// 70%) beside the decision (about 30%), aligned at the top, from 1280px up to 2560px.

const SCREENS = [
  { width: 1280, height: 720 },
  { width: 1366, height: 768 },
  { width: 1536, height: 960 },
  { width: 1920, height: 1080 },
  { width: 2560, height: 1440 },
]
// The desktop sizes of the owner's screenshots, where the whole demo case fits one screen.
const ONE_SCREEN = new Set([1536, 1920, 2560])

for (const { width, height } of SCREENS) {
  test(`at ${width}×${height} the evidence and the decision sit side by side`, async ({ page }) => {
    await page.setViewportSize({ width, height })
    const [first] = await reset(page)
    await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
    const summary = page.getByRole('region', { name: 'Case facts' })
    const evidence = page.getByRole('region', { name: 'Case evidence' })
    const decision = page.getByRole('region', { name: 'Decision' })
    const rows = page.getByRole('tabpanel', { name: /Member payments/ }).locator('tbody tr')
    await expect(rows).toHaveCount(3)
    const [s, e, d] = [await summary.boundingBox(), await evidence.boundingBox(), await decision.boundingBox()]
    if (!s || !e || !d) throw new Error('layout boxes missing')
    // The summary spans both columns.
    expect(Math.abs(s.x - e.x)).toBeLessThanOrEqual(1)
    expect(Math.abs(s.x + s.width - (d.x + d.width))).toBeLessThanOrEqual(1)
    // Evidence and decision sit side by side, tops aligned, roughly 70/30.
    expect(Math.abs(e.y - d.y)).toBeLessThanOrEqual(1)
    expect(d.x).toBeGreaterThan(e.x + e.width)
    const share = d.width / (e.width + d.width)
    expect(share).toBeGreaterThan(0.24)
    expect(share).toBeLessThan(0.36)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    // Every evidence tab, the AI investigation last, shows in full without scrolling the tab row.
    const tabs = evidence.getByRole('tab')
    await expect(tabs).toHaveCount(5)
    const last = (await tabs.last().boundingBox())!
    expect(last.x + last.width).toBeLessThanOrEqual(e.x + e.width)
    // The payment filters stay inside the evidence panel.
    for (const name of ['Paid from', 'Paid to', 'Minimum amount', 'Maximum amount']) {
      const box = (await evidence.getByLabel(name).boundingBox())!
      expect(box.x + box.width, name).toBeLessThanOrEqual(e.x + e.width)
    }
    if (!ONE_SCREEN.has(width)) return
    // The last payment and the record button are on screen without scrolling.
    const lastRow = await rows.last().boundingBox()
    const record = await decision.getByRole('button', { name: 'Record decision' }).boundingBox()
    expect(lastRow && lastRow.y + lastRow.height).toBeLessThanOrEqual(height)
    expect(record && record.y + record.height).toBeLessThanOrEqual(height)
  })
}

test('the summary carries every case fact once', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  const summary = page.getByRole('region', { name: 'Case facts' })
  for (const term of ['Supplier', 'Case ID', 'Family', 'Severity', 'Status', 'Amount', 'Potential exposure', 'Payments', 'Evidence', 'Data source', 'Version']) {
    await expect(summary.locator('dt', { hasText: new RegExp(`^${term}$`) })).toHaveCount(1)
  }
  await expect(summary).toContainText(first.id)
  await expect(summary).toContainText('Synthetic records: not an actual council loss.')
  await expect(summary).toContainText('Leeds City Council expenditure format · Synthetic data')
  // Status and provenance appear in the summary only, not again under the heading.
  await expect(page.getByText('Leeds City Council expenditure format · Synthetic data')).toHaveCount(1)
})
