import { expect, test } from 'vitest'
import type { Me, ScreeningDetail, ScreeningHit } from '../api/contracts'
import { agreedText, paidText, screeningNotDecidable } from './ScreeningCasePage'
import { commentReady, COMMENT_MAX } from './ScreeningDecisionPanel'
import { screeningError, subjectText } from './ScreeningQueuePage'

const hit = { agreed: [] } as Pick<ScreeningHit, 'agreed'>
const detail = (over: Partial<ScreeningDetail> = {}): ScreeningDetail =>
  ({
    case: { status: 'OPEN' },
    paid_while_matched: { payments: 1, total: '1250.00', since: '2022-03-01' },
    ...over,
  }) as ScreeningDetail
const me = (permissions: string[]): Me => ({ permissions }) as unknown as Me

test('paid while matched: counted, none, or unknown when the entry is undated', () => {
  expect(paidText(detail())).toBe('1 payment totalling £1,250.00 on or after 01/03/2022.')
  expect(paidText(detail({ paid_while_matched: { payments: 3, total: '10250.50', since: '2022-03-01' } }))).toBe(
    '3 payments totalling £10,250.50 on or after 01/03/2022.',
  )
  expect(paidText(detail({ paid_while_matched: { payments: 0, total: '0.00', since: '2022-03-01' } }))).toBe(
    'No current payments on or after 01/03/2022.',
  )
  expect(paidText(detail({ paid_while_matched: null }))).toBe('Undated: payments after designation unknown.')
})

test('what agreed besides the name', () => {
  expect(agreedText(hit)).toBe('Name only: no identifier agrees.')
  expect(agreedText({ agreed: [{ kind: 'COMPANY_NUMBER', value: '00000001' }, { kind: 'BIRTH_MONTH', value: '1970-05' }] })).toBe(
    'Company number 00000001, Birth month 1970-05',
  )
})

test('who matched, by kind', () => {
  expect(subjectText({ subject_kind: 'SUPPLIER', subject_form: 'Synthetic Sanctioned Trading Ltd' })).toBe('Synthetic Sanctioned Trading Ltd')
  expect(subjectText({ subject_kind: 'OFFICER', subject_form: 'Synthetic Officer One' })).toBe('Officer: Synthetic Officer One')
})

test('the form shows only to a reviewer who can decide an open case', () => {
  expect(screeningNotDecidable(me(['screening.read', 'screening.decide']), detail())).toBeNull()
  expect(screeningNotDecidable(me(['screening.read']), detail())).toMatch(/not record a decision/)
  expect(screeningNotDecidable(me(['screening.read', 'screening.decide']), detail({ case: { status: 'FALSE_POSITIVE' } } as Partial<ScreeningDetail>))).toMatch(
    /decided/,
  )
})

test('a comment needs text besides spaces, within the limit', () => {
  expect(commentReady('')).toBe(false)
  expect(commentReady('   ')).toBe(false)
  expect(commentReady('Different company')).toBe(true)
  expect(commentReady('x'.repeat(COMMENT_MAX))).toBe(true)
  expect(commentReady('x'.repeat(COMMENT_MAX + 1))).toBe(false)
})

test('a refusal of the screening list in words', () => {
  expect(screeningError('forbidden')).toBe("Your role can't view screening cases.")
  expect(screeningError('network')).toBe("The screening cases couldn't be loaded.")
})
