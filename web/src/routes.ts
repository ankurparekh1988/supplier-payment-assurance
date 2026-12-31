// Hash routes, so the server's static mount needs no catch-all: #/ is the queue,
// #/cases/<uuid> a case, #/cases/screening the screening cases and
// #/cases/screening/<uuid> one of them, #/cases/anomalies and #/cases/anomalies/<uuid> the
// anomaly cases. Anything else is "Page not found".
import { useEffect, useRef, useState } from 'react'

export type Route =
  | { kind: 'queue'; limit: number | undefined }
  | { kind: 'case'; id: string }
  | { kind: 'screening' }
  | { kind: 'screening-case'; id: string }
  | { kind: 'anomalies' }
  | { kind: 'anomaly-case'; id: string }
  | { kind: 'not-found' }

const UUID = '([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
const CASE = new RegExp(`^#/cases/${UUID}$`)
const SCREENING_CASE = new RegExp(`^#/cases/screening/${UUID}$`)
const ANOMALY_CASE = new RegExp(`^#/cases/anomalies/${UUID}$`)

/** Parse a location hash into a route. */
export function parseRoute(hash: string): Route {
  const [path, query = ''] = hash.split('?')
  if (path === '' || path === '#' || path === '#/') {
    const limit = Number(new URLSearchParams(query).get('limit'))
    return { kind: 'queue', limit: Number.isInteger(limit) && limit >= 1 && limit <= 100 ? limit : undefined }
  }
  if (path === '#/cases/screening') return { kind: 'screening' }
  const screening = SCREENING_CASE.exec(path)
  if (screening) return { kind: 'screening-case', id: screening[1] }
  if (path === '#/cases/anomalies') return { kind: 'anomalies' }
  const anomaly = ANOMALY_CASE.exec(path)
  if (anomaly) return { kind: 'anomaly-case', id: anomaly[1] }
  const match = CASE.exec(path)
  return match ? { kind: 'case', id: match[1] } : { kind: 'not-found' }
}

/**
 * The current route, and how many times it has changed since the app loaded.
 *
 * Args:
 *   onLeave: Runs synchronously on every route change, before the new route renders.
 */
export function useRoute(onLeave: () => void): { route: Route; changes: number } {
  const [state, setState] = useState(() => ({ route: parseRoute(window.location.hash), changes: 0 }))
  const leave = useRef(onLeave)
  leave.current = onLeave
  useEffect(() => {
    const onChange = (): void => {
      leave.current()
      setState((s) => ({ route: parseRoute(window.location.hash), changes: s.changes + 1 }))
    }
    window.addEventListener('hashchange', onChange)
    return () => window.removeEventListener('hashchange', onChange)
  }, [])
  return state
}

export const caseHref = (id: string): string => `#/cases/${id}`
export const SCREENING_HREF = '#/cases/screening'
export const screeningCaseHref = (id: string): string => `${SCREENING_HREF}/${id}`
export const ANOMALIES_HREF = '#/cases/anomalies'
export const anomalyCaseHref = (id: string): string => `${ANOMALIES_HREF}/${id}`
