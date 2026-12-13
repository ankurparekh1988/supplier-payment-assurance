import { expect, reset, signInAs, test } from './fixtures.ts'

test('an analyst signs in through the real API and sees the cases page, CSP intact', async ({ page, cspViolations }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  await expect(page.getByRole('heading', { level: 1, name: 'Cases' })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Account' })).toContainText('Assurance analyst')
  const csp = (await page.request.get('/')).headers()['content-security-policy']
  expect(csp).toContain("frame-src 'none'")
  expect(cspViolations).toEqual([])
})

test('a first sign-in creates the server session with a step-up click', async ({ page }) => {
  await reset(page, 'none')
  await page.addInitScript(() => sessionStorage.setItem('e2e.sign-in-as', 'analyst2'))
  await page.goto('/')
  await page.getByRole('button', { name: 'Sign in' }).click()
  const again = page.getByRole('button', { name: 'Sign in again' })
  await expect(again).toBeEnabled()
  await again.click()
  await expect(page.getByRole('heading', { level: 1, name: 'Cases' })).toBeVisible()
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
