import { expect, test } from 'vitest'
import type { AccountInfo } from '@azure/msal-browser'
import { stepUpAccount } from './msal'
import { SignInRequired } from './session'

const person = (homeAccountId: string) => ({ homeAccountId }) as AccountInfo

test('a fresh sign-in as the person already signed in is accepted', () => {
  expect(stepUpAccount(person('a'), person('a')).homeAccountId).toBe('a')
})

test('a fresh sign-in as another account is refused, so no decision or read runs as them', () => {
  expect(() => stepUpAccount(person('a'), person('b'))).toThrow(SignInRequired)
})
