import { expect, reset, signInAs, test } from './fixtures.ts'

// Refusals the UI states plainly. The approver's read-only case, the administrator's queue
// refusal and the expired session are already covered in case.spec, queue.spec and seam.spec.

test("the server refuses an approver's decision even when sent directly", async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'approver')
  const token = (await (await page.request.get('/__e2e/token?person=approver')).json()) as { access_token: string }
  const response = await page.request.post(`/api/v1/cases/${first.id}/decisions`, {
    headers: { Authorization: `Bearer ${token.access_token}`, 'Idempotency-Key': crypto.randomUUID() },
    data: { decision: 'NOT_DUPLICATE', expected_version: first.version, revision_no: first.revision_no },
  })
  expect(response.status()).toBe(403)
})

test("an auditor's case view is refused until auditor access is built (SPA-32)", async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'auditor', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByText("Your role can't view cases.")).toBeVisible()
  await expect(page.getByRole('region', { name: 'Case facts' })).toHaveCount(0)
})

test('a case the service cannot answer offers a retry that loads it', async ({ page }) => {
  const [first] = await reset(page)
  await page.route(new RegExp(`/api/v1/cases/${first.id}$`), (route) => route.fulfill({ status: 503, json: { code: 'service_unavailable' } }), { times: 1 })
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByText("The case couldn't be loaded.")).toBeVisible()
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
})
