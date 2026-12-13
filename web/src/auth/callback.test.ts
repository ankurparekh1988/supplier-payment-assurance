import { expect, test } from 'vitest'
import { isPopupCallback } from './callback'

test('a pop-up returning a code or an error is a callback', () => {
  expect(isPopupCallback({ search: '?code=x&state=y', hash: '' }, {})).toBe(true)
  expect(isPopupCallback({ search: '', hash: '#code=x&state=y' }, {})).toBe(true)
  expect(isPopupCallback({ search: '', hash: '#error=access_denied' }, {})).toBe(true)
})

test('the app itself, or a link opened directly, is not', () => {
  expect(isPopupCallback({ search: '?code=x', hash: '' }, null)).toBe(false)
  expect(isPopupCallback({ search: '', hash: '#/cases/1a2b' }, {})).toBe(false)
  expect(isPopupCallback({ search: '?barcode=1', hash: '' }, {})).toBe(false)
})
