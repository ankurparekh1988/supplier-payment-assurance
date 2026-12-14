import { describe, expect, test } from 'vitest'
import { formatDate, formatMoney, formatMonth, label, shortId } from './format'

describe('formatMoney', () => {
  test('groups thousands and keeps pence', () => expect(formatMoney('1250.00')).toBe('£1,250.00'))
  test('keeps the sign of a negative exposure', () => expect(formatMoney('-0.01')).toBe('-£0.01'))
  test('zero', () => expect(formatMoney('0.00')).toBe('£0.00'))
  test('the largest exposure exactly, where a float would round', () =>
    expect(formatMoney('99999999999999999.99')).toBe('£99,999,999,999,999,999.99'))
  test('refuses a value that is not an exact money string', () =>
    expect(() => formatMoney('1e3')).toThrow())
})

describe('labels', () => {
  test('a known decision code', () =>
    expect(label('decision', 'BUDGET_HOLDER_QUERY')).toBe('Query with budget holder'))
  test('a known status', () => expect(label('status', 'REVIEW_REQUIRED')).toBe('To review'))
  test('an unknown value is shown raw, not hidden', () =>
    expect(label('status', 'BRAND_NEW')).toBe('BRAND_NEW'))
  test('a role wire value', () => expect(label('role', 'assurance_analyst')).toBe('Assurance analyst'))
})

test('formatDate is en-GB and ignores the time zone', () => {
  expect(formatDate('2026-09-03')).toBe('03/09/2026')
  expect(formatDate('2026-09-03T23:30:00+00:00')).toBe('03/09/2026')
})

test('shortId keeps the first 8 characters', () =>
  expect(shortId('1a2b3c4d-0000-4000-8000-000000000000')).toBe('1a2b3c4d'))

test('formatMonth names the publication month', () => {
  expect(formatMonth('2026-09-01')).toBe('Sep 2026')
  expect(formatMonth('2027-01-01')).toBe('Jan 2027')
})
