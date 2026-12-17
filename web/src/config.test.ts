import { expect, test } from 'vitest'
import { readEntraConfig } from './config'

const A = '10000000-0000-4000-8000-000000000001'
const B = 'a0000000-0000-4000-8000-0000000000b2'
const C = 'a0000000-0000-4000-8000-0000000000a1'

test('nothing set: absent', () => expect(readEntraConfig({})).toEqual({ kind: 'absent' }))

test('only some set: invalid, naming the first missing variable', () =>
  expect(readEntraConfig({ VITE_ENTRA_DIRECTORY_ID: A })).toEqual({
    kind: 'invalid',
    variable: 'VITE_ENTRA_SPA_CLIENT_ID',
  }))

test('a value that is not a canonical UUID: invalid', () =>
  expect(
    readEntraConfig({
      VITE_ENTRA_DIRECTORY_ID: A,
      VITE_ENTRA_SPA_CLIENT_ID: B.toUpperCase(),
      VITE_ENTRA_API_CLIENT_ID: C,
    }),
  ).toEqual({ kind: 'invalid', variable: 'VITE_ENTRA_SPA_CLIENT_ID' }))

test('all three: ready', () =>
  expect(
    readEntraConfig({
      VITE_ENTRA_DIRECTORY_ID: A,
      VITE_ENTRA_SPA_CLIENT_ID: B,
      VITE_ENTRA_API_CLIENT_ID: C,
    }),
  ).toEqual({ kind: 'ready', config: { directoryId: A, spaClientId: B, apiClientId: C } }))

test('empty strings count as not set', () =>
  expect(
    readEntraConfig({ VITE_ENTRA_DIRECTORY_ID: '', VITE_ENTRA_SPA_CLIENT_ID: '', VITE_ENTRA_API_CLIENT_ID: '' }),
  ).toEqual({ kind: 'absent' }))
