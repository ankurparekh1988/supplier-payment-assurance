import { readFileSync } from 'node:fs'
import { expect, test } from 'vitest'
import { MAX_OFFSET, reachablePages } from './paging'

test('every page is offered while the last one starts within the API offset limit', () => {
  expect(reachablePages(45, 20)).toEqual({ count: 3, capped: false })
  expect(reachablePages(10_020, 20)).toEqual({ count: 501, capped: false })
})

test('pages that would start past the API offset limit are not offered', () => {
  // 10,021 cases at 20 a page: page 502 would start at 10,020, past the limit.
  expect(reachablePages(10_021, 20)).toEqual({ count: 501, capped: true })
  expect(reachablePages(20_000, 100)).toEqual({ count: 101, capped: true })
  expect((reachablePages(20_000, 50).count - 1) * 50).toBeLessThanOrEqual(MAX_OFFSET)
})

test("the limit is the API's own", () => {
  const spec = JSON.parse(readFileSync(new URL('../../../tests/snapshots/openapi.json', import.meta.url), 'utf8'))
  const offset = spec.paths['/api/v1/cases'].get.parameters.find((p: { name: string }) => p.name === 'offset')
  expect(offset.schema.maximum).toBe(MAX_OFFSET)
})
