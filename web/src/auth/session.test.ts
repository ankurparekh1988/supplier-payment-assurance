import { expect, test } from 'vitest'
import { Session } from './session'

test('bump aborts the old signal and moves the epoch on', () => {
  const session = new Session()
  const first = session.signal
  const epoch = session.epoch
  session.bump('route')
  expect(first.aborted).toBe(true)
  expect(session.signal.aborted).toBe(false)
  expect(session.epoch).toBe(epoch + 1)
})

test('the session remembers why it was last bumped, so a route change can be told from a sign-out', () => {
  const session = new Session()
  expect(session.reason).toBeNull()
  session.bump('route')
  expect(session.reason).toBe('route')
  session.bump('sign-out')
  expect(session.reason).toBe('sign-out')
})
