// Public SPA sign-in configuration, fixed at build time. These are identifiers, not
// secrets; all three or none, so a half-configured build never pretends to sign in.

export type EntraConfig = { directoryId: string; spaClientId: string; apiClientId: string }

export type ConfigState =
  | { kind: 'ready'; config: EntraConfig }
  | { kind: 'absent' }
  | { kind: 'invalid'; variable: string }

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const NAMES = ['VITE_ENTRA_DIRECTORY_ID', 'VITE_ENTRA_SPA_CLIENT_ID', 'VITE_ENTRA_API_CLIENT_ID'] as const

/** Read the three Entra IDs; none set is "absent", partial or malformed is "invalid". */
export function readEntraConfig(env: Record<string, string | undefined>): ConfigState {
  const values = NAMES.map((name) => env[name] ?? '')
  if (values.every((v) => v === '')) return { kind: 'absent' }
  const bad = NAMES.find((_, i) => !UUID.test(values[i]))
  if (bad !== undefined) return { kind: 'invalid', variable: bad }
  const [directoryId, spaClientId, apiClientId] = values
  return { kind: 'ready', config: { directoryId, spaClientId, apiClientId } }
}
