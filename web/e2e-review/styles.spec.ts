// Material UI styles run under the strict policy only through this page load's nonce.
// Plain Playwright test: the injected style below is meant to raise a violation.
import { expect, test } from '@playwright/test'
import { reset, signInAs } from './fixtures.ts'

test('component styles apply, and a style without the nonce is still blocked', async ({ page }) => {
  await reset(page)
  await signInAs(page, 'analyst')
  const search = page.getByRole('button', { name: 'Search', exact: true })
  await expect(search).toBeVisible()
  // The theme's primary colour reached the button: the nonced styles ran.
  await expect(search).toHaveCSS('background-color', /rgb\((31, 111, 107|92, 197, 189)\)/)
  const applied = await page.evaluate(() => {
    const style = document.createElement('style')
    style.textContent = 'body { outline: 7px solid rgb(1, 2, 3) }'
    document.head.append(style)
    return getComputedStyle(document.body).outlineWidth
  })
  expect(applied).not.toBe('7px')
})
