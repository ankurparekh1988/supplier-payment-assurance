import { expect, reset, signInAs, test } from './fixtures.ts'

test('an analyst signs in through the real API and sees the cases page, CSP intact', async ({ page, cspViolations }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Account' })).toContainText('Payment assurance analyst')
  const csp = (await page.request.get('/')).headers()['content-security-policy']
  expect(csp).toContain("frame-src 'none'")
  expect(cspViolations).toEqual([])
})

test('a first sign-in is one click: the server session starts without asking again', async ({ page }) => {
  await reset(page, 'none')
  await page.addInitScript(() => sessionStorage.setItem('e2e.sign-in-as', 'analyst2'))
  await page.goto('/')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Sign in again' })).toHaveCount(0)
})

test('an expired session asks for one sign-in, then opens the case list', async ({ page }) => {
  const [first] = await reset(page)
  await signInAs(page, 'analyst', 'expired', `/#/cases/${first.id}`)
  await page.getByRole('button', { name: 'Sign in again' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Duplicate recovery review' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Sign in again' })).toHaveCount(0)
})

test('the signed-in account sits at the top right of the header', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const account = page.getByRole('banner').getByRole('navigation', { name: 'Account' })
  await expect(account).toContainText('Payment assurance analyst')
  // The organisation is the server's name for the tenant.
  await expect(account).toContainText('Leeds (Representative Demo)')
  const box = await account.boundingBox()
  const width = page.viewportSize()?.width ?? 0
  expect(box && box.x + box.width).toBeGreaterThan(width * 0.75)
  expect(box && box.y).toBeLessThan(80)
})

test('a slow case load shows a spinner, not loading text', async ({ page }) => {
  const [first] = await reset(page)
  await page.route(`**/api/v1/cases/${first.id}`, async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 1500))
    await route.continue()
  })
  await signInAs(page, 'analyst', 'fresh', `/#/cases/${first.id}`)
  await expect(page.getByRole('progressbar', { name: 'Loading the case' })).toBeVisible()
  await expect(page.getByText('Loading the case…')).toHaveCount(0)
  await expect(page.getByRole('region', { name: 'Case facts' })).toBeVisible()
  await expect(page.getByRole('progressbar')).toHaveCount(0)
})

test('the pop-up callback window never loads the app or calls the API', async ({ page, context }) => {
  await page.goto('/')
  await expect(page.getByRole('status')).toHaveText('Service ready')
  // The app opens the response URL itself, as Microsoft's redirect does: a genuine opener.
  const calls: string[] = []
  context.on('request', (request) => {
    const path = new URL(request.url()).pathname
    if (!(path.startsWith('/api') || path === '/ready')) return
    // Navigation requests have no frame yet; API calls always come from a page.
    if (request.isNavigationRequest() || request.frame().page() !== page) calls.push(path)
  })
  const [popup] = await Promise.all([
    page.waitForEvent('popup'),
    page.evaluate(() => void window.open('/?code=not-a-real-code&state=x', 'signin')),
  ])
  await popup.waitForLoadState('load')
  expect(await popup.evaluate(() => window.opener !== null)).toBe(true)
  await popup.waitForTimeout(1_000)
  expect(calls).toEqual([])
  await expect(popup.locator('#root')).toBeEmpty()
})

test('a build without sign-in configuration shows status, no sign-in and no Microsoft calls', async ({ page }) => {
  const microsoft: string[] = []
  page.on('request', (request) => {
    if (request.url().includes('login.microsoftonline.com')) microsoft.push(request.url())
  })
  await page.goto('http://127.0.0.1:4173/')
  await expect(page.getByText("Sign-in isn't set up for this deployment.")).toBeVisible()
  await expect(page.getByRole('button', { name: 'Check again' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Sign in' })).toHaveCount(0)
  expect(microsoft).toEqual([])
})
