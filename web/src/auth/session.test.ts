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
