import { expect, test } from 'vitest'
import { parseRoute } from './routes'

const ID = '1a2b3c4d-0000-4000-8000-000000000000'

test('the queue', () => {
  expect(parseRoute('')).toEqual({ kind: 'queue', limit: undefined })
  expect(parseRoute('#/')).toEqual({ kind: 'queue', limit: undefined })
  expect(parseRoute('#/?limit=1')).toEqual({ kind: 'queue', limit: 1 })
})

test('an out-of-range limit falls back to the default', () => {
  expect(parseRoute('#/?limit=0')).toEqual({ kind: 'queue', limit: undefined })
  expect(parseRoute('#/?limit=101')).toEqual({ kind: 'queue', limit: undefined })
  expect(parseRoute('#/?limit=x')).toEqual({ kind: 'queue', limit: undefined })
})

test('a case by its UUID', () => expect(parseRoute(`#/cases/${ID}`)).toEqual({ kind: 'case', id: ID }))

test('the screening cases, and one by its UUID', () => {
  expect(parseRoute('#/cases/screening')).toEqual({ kind: 'screening' })
  expect(parseRoute(`#/cases/screening/${ID}`)).toEqual({ kind: 'screening-case', id: ID })
  expect(parseRoute('#/cases/screening/')).toEqual({ kind: 'not-found' })
  expect(parseRoute('#/cases/screening/not-a-uuid')).toEqual({ kind: 'not-found' })
})

test('anything else is not found', () => {
  expect(parseRoute('#/cases/not-a-uuid')).toEqual({ kind: 'not-found' })
  expect(parseRoute('#/nope')).toEqual({ kind: 'not-found' })
})

test('the anomaly cases, and one by its UUID', () => {
  expect(parseRoute('#/cases/anomalies')).toEqual({ kind: 'anomalies' })
  expect(parseRoute(`#/cases/anomalies/${ID}`)).toEqual({ kind: 'anomaly-case', id: ID })
  expect(parseRoute('#/cases/anomalies/not-a-uuid')).toEqual({ kind: 'not-found' })
})
