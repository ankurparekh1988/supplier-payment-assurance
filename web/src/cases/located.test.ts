import { expect, test } from 'vitest'
import { notLoaded, searchState } from './located'

test("a citation's search pages on until the row is found, then says when it isn't there", () => {
  expect(searchState(true, 3, 'c2')).toBe('found')
  expect(searchState(false, null, null)).toBe('searching') // the first page is still on its way
  expect(searchState(false, 3, 'c2')).toBe('searching')
  expect(searchState(false, 3, null)).toBe('absent')
})

test('a citation that finds nothing tells the analyst why and what to do', () => {
  const a = '937caa3d-c683-4a8c-a39a-1465f1378f74'
  const b = 'cd392bae-4ee9-4777-b94e-7a059a2c1166'
  expect(notLoaded({ kind: 'payment', id: a })).toBe(
    "Payment 937caa3d isn't in this case as loaded. The case may have changed since; reload the page to follow the citation.",
  )
  expect(notLoaded({ kind: 'flag', payments: [a, b] })).toContain('The flag on payments 937caa3d and cd392bae isn\'t in this case as loaded.')
})
