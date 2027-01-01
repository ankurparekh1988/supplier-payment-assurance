import { describe, expect, test } from 'vitest'
import { canChooseAnother, type DecisionState, type PendingOperation, reduce } from './decision'

const op: PendingOperation = {
  epoch: 1,
  account: 'a1',
  tenant: 't1',
  caseId: 'c1',
  body: { decision: 'NOT_DUPLICATE', expected_version: 3, revision_no: 1 },
  key: 'k1',
}
const submitting: DecisionState = { kind: 'submitting', op }
const unknown: DecisionState = { kind: 'unknown', op }

describe('unknown outcomes', () => {
  test('a network error keeps the exact operation and blocks a changed decision', () => {
    const next = reduce(submitting, { type: 'error', code: 'network' })
    expect(next).toEqual({ kind: 'unknown', op })
    expect(canChooseAnother(next)).toBe(false)
  })
  test('a 5xx is unknown too', () =>
    expect(reduce(submitting, { type: 'error', code: 'service_unavailable' })).toEqual(unknown))
  test('an unchanged readback is not resolution', () =>
    expect(reduce(unknown, { type: 'readback', version: 3, revision_no: 1 })).toEqual(unknown))
  test('a moved readback resolves as changed, never as recorded', () => {
    const next = reduce(unknown, { type: 'readback', version: 4, revision_no: 1 })
    expect(next).toEqual({ kind: 'changed' })
    expect(canChooseAnother(next)).toBe(true)
  })
  test('a moved revision resolves too', () =>
    expect(reduce(unknown, { type: 'readback', version: 3, revision_no: 2 })).toEqual({ kind: 'changed' }))
  test('retry resubmits the same operation', () =>
    expect(reduce(unknown, { type: 'retry' })).toEqual(submitting))
  test('a retry that needs step-up keeps the key', () =>
    expect(reduce(submitting, { type: 'error', code: 'step_up_required' })).toEqual({ kind: 'needs-step-up', op }))
  test('reauth_required keeps the operation for a deliberate retry, no automatic resubmit', () =>
    expect(reduce(submitting, { type: 'error', code: 'reauth_required' })).toEqual(unknown))
})

describe('step-up', () => {
  const needs: DecisionState = { kind: 'needs-step-up', op }
  test('the challenge nonce is kept for the click', () =>
    expect(reduce(needs, { type: 'challenge', nonce: 'n1' })).toEqual({ kind: 'needs-step-up', op, nonce: 'n1' }))
  test('a cancelled popup keeps the key for another try', () => {
    const next = reduce({ kind: 'needs-step-up', op, nonce: 'n1' }, { type: 'cancelled' })
    expect(next).toEqual({ kind: 'needs-step-up', op, cancelled: true })
    expect(canChooseAnother(next)).toBe(false)
  })
  test('stepped up: submit the same operation', () =>
    expect(reduce({ kind: 'needs-step-up', op, nonce: 'n1' }, { type: 'stepped-up' })).toEqual(submitting))
})

describe('answers', () => {
  test('replayed', () =>
    expect(reduce(submitting, { type: 'recorded', replayed: true })).toEqual({ kind: 'recorded', replayed: true }))
  test('conflict_version and not_decidable are changed underneath', () => {
    expect(reduce(submitting, { type: 'error', code: 'conflict_version' })).toEqual({ kind: 'changed' })
    expect(reduce(submitting, { type: 'error', code: 'not_decidable' })).toEqual({ kind: 'changed' })
  })
  test('a refusal records nothing and frees the panel', () => {
    const next = reduce(submitting, { type: 'error', code: 'evidence_not_current' })
    expect(next).toEqual({ kind: 'refused', code: 'evidence_not_current' })
    expect(canChooseAnother(next)).toBe(true)
  })
  test('a submit while one is in flight is ignored', () =>
    expect(reduce(submitting, { type: 'submit', op: { ...op, key: 'k2' } })).toEqual(submitting))
})

describe('identity binding', () => {
  test('another account discards the operation unsent', () =>
    expect(reduce(unknown, { type: 'session', account: 'a2', tenant: 't1' })).toEqual({ kind: 'idle' }))
  test('another tenant discards it too', () =>
    expect(reduce({ kind: 'needs-step-up', op }, { type: 'session', account: 'a1', tenant: 't2' })).toEqual({ kind: 'idle' }))
  test('the same identity keeps it', () =>
    expect(reduce(unknown, { type: 'session', account: 'a1', tenant: 't1' })).toEqual(unknown))
  test('signed out discards it', () =>
    expect(reduce(unknown, { type: 'session', account: null, tenant: null })).toEqual({ kind: 'idle' }))
})

test('any 5xx is unknown, whatever its code', () =>
  expect(reduce(submitting, { type: 'error', code: 'conflict', status: 500 })).toEqual(unknown))

describe('a screening decision on the same machine', () => {
  type Body = { decision: 'CONFIRMED' | 'FALSE_POSITIVE'; comment: string; expected_version: number }
  const screening: PendingOperation<Body> = { ...op, body: { decision: 'FALSE_POSITIVE', comment: 'Different company', expected_version: 2 } }
  const waiting: DecisionState<Body> = { kind: 'unknown', op: screening }
  test('an unchanged version is not resolution; there is no revision to compare', () =>
    expect(reduce(waiting, { type: 'readback', version: 2 })).toEqual(waiting))
  test('a moved version resolves as changed', () => expect(reduce(waiting, { type: 'readback', version: 3 })).toEqual({ kind: 'changed' }))
  test('a retry keeps the same comment and key', () =>
    expect(reduce(waiting, { type: 'retry' })).toEqual({ kind: 'submitting', op: screening }))
})
