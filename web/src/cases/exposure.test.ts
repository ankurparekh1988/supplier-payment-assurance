import { expect, test } from 'vitest'
import { exposureSplit } from './exposure'

test('open exposure is the open cases only; decided ones are named beside it, to the penny', () => {
  expect(
    exposureSplit({ REVIEW_REQUIRED: '0.10', INCOMPLETE: '0.20', CONFIRMED_BY_HUMAN: '1250.00', DISMISSED_BY_HUMAN: '2150.00' }),
  ).toEqual({ open: '0.30', decided: [['CONFIRMED_BY_HUMAN', '1250.00'], ['DISMISSED_BY_HUMAN', '2150.00']] })
})

test('with every case decided, the open figure is a real zero', () => {
  expect(exposureSplit({ DISMISSED_BY_HUMAN: '3400.00' })).toEqual({ open: '0.00', decided: [['DISMISSED_BY_HUMAN', '3400.00']] })
})
