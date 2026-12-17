import { expect, test } from 'vitest'
import { checkEvery, idleStep } from './idle'

const MIN = 60_000
const limit = 15 * MIN

test('signs out once the limit passes with neither an answer nor any input', () => {
  expect(idleStep({ now: 14 * MIN, lastAnswer: 0, lastInput: 0, limit })).toBe('wait')
  expect(idleStep({ now: 15 * MIN, lastAnswer: 0, lastInput: 0, limit })).toBe('sign-out')
})

test('input keeps the page, and the server is told at most once a minute', () => {
  // Moved 30 s after the last answer: too soon to tell the server.
  expect(idleStep({ now: 0.5 * MIN, lastAnswer: 0, lastInput: 0.5 * MIN, limit })).toBe('wait')
  expect(idleStep({ now: MIN, lastAnswer: 0, lastInput: 0.5 * MIN, limit })).toBe('keep-alive')
  // Moved at 14 minutes, checked at 15: not idle, and the server is told.
  expect(idleStep({ now: 15 * MIN, lastAnswer: 0, lastInput: 14 * MIN, limit })).toBe('keep-alive')
  // No input since the last answer: nothing to tell.
  expect(idleStep({ now: 5 * MIN, lastAnswer: 2 * MIN, lastInput: MIN, limit })).toBe('wait')
})

test('a short limit tells the server well inside it, and checks often enough', () => {
  const short = MIN
  expect(idleStep({ now: 15_000, lastAnswer: 0, lastInput: 10_000, limit: short })).toBe('keep-alive')
  expect(checkEvery(short)).toBeLessThanOrEqual(7_500)
  expect(checkEvery(limit)).toBe(15_000)
})
