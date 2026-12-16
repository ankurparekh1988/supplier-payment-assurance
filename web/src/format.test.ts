import { describe, expect, test } from 'vitest'
import { exposureNote, formatDate, formatMoment, formatMoney, formatMonth, label, organisationName, provenanceText, shortId } from './format'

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
  test('a role wire value', () => expect(label('role', 'assurance_analyst')).toBe('Payment assurance analyst'))
})

describe('organisationName', () => {
  test("the server's name for the tenant", () => expect(organisationName('Demo Organisation A')).toBe('Demo Organisation A'))
  // Never guessed from anything else, such as a data source.
  test('a neutral label when the server has none', () => expect(organisationName(null)).toBe('Your organisation'))
  test('a blank name counts as none', () => expect(organisationName('  ')).toBe('Your organisation'))
})

test('formatDate is en-GB and ignores the time zone', () => {
  expect(formatDate('2026-09-03')).toBe('03/09/2026')
  expect(formatDate('2026-09-03T23:30:00+00:00')).toBe('03/09/2026')
})

test('a moment shows in UK time, with GMT or BST named', () => {
  expect(formatMoment('2026-12-16T14:05:09+00:00')).toBe('16/12/2026 14:05:09 GMT')
  // Summer time: 13:05 UTC is 14:05 in London.
  expect(formatMoment('2026-07-01T13:05:00Z')).toBe('01/07/2026 14:05:00 BST')
  // Late evening UTC can be the next day in London.
  expect(formatMoment('2026-06-30T23:30:00Z')).toBe('01/07/2026 00:30:00 BST')
})

test('shortId keeps the first 8 characters', () =>
  expect(shortId('1a2b3c4d-0000-4000-8000-000000000000')).toBe('1a2b3c4d'))

test('formatMonth names the publication month', () => {
  expect(formatMonth('2026-09-01')).toBe('Sep 2026')
  expect(formatMonth('2027-01-01')).toBe('Jan 2027')
})

describe('provenanceText', () => {
  const leeds = [{ code: 'leeds-spending', name: 'Leeds City Council' }]
  test('published records name their publisher', () =>
    expect(provenanceText('PUBLISHED', leeds)).toBe('Leeds City Council · Published expenditure'))
  test('synthetic records say so, naming only the file format', () =>
    expect(provenanceText('SYNTHETIC', leeds)).toBe('Leeds City Council expenditure format · Synthetic data'))
  test('mixed', () => expect(provenanceText('MIXED', leeds)).toBe('Contains published and synthetic records'))
  // Unverified is never shown as published.
  test('unknown', () => expect(provenanceText('UNKNOWN', leeds)).toBe('Source provenance unavailable'))
  test('several sources are listed', () =>
    expect(provenanceText('PUBLISHED', [...leeds, { code: 'kent', name: 'Kent County Council' }])).toBe(
      'Leeds City Council, Kent County Council · Published expenditure',
    ))
})

describe('exposureNote', () => {
  test('published evidence: potential, not confirmed', () => expect(exposureNote('PUBLISHED')).toBe('Not confirmed loss.'))
  test('synthetic evidence is never an actual loss', () =>
    expect(exposureNote('SYNTHETIC')).toBe('Synthetic records: not an actual council loss.'))
  test('mixed', () => expect(exposureNote('MIXED')).toBe('Includes synthetic records: not an actual council loss.'))
  test('unknown or none', () => {
    expect(exposureNote('UNKNOWN')).toBe('Provenance unavailable: not a confirmed loss.')
    expect(exposureNote(null)).toBe('Provenance unavailable: not a confirmed loss.')
  })
})
