// Hash routes, so the server's static mount needs no catch-all: #/ is the queue and
// #/cases/<uuid> a case. Anything else is "Page not found".
import { useEffect, useRef, useState } from 'react'

export type Route = { kind: 'queue'; limit: number | undefined } | { kind: 'case'; id: string } | { kind: 'not-found' }

const CASE = /^#\/cases\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/

/** Parse a location hash into a route. */
export function parseRoute(hash: string): Route {
  const [path, query = ''] = hash.split('?')
  if (path === '' || path === '#' || path === '#/') {
    const limit = Number(new URLSearchParams(query).get('limit'))
    return { kind: 'queue', limit: Number.isInteger(limit) && limit >= 1 && limit <= 100 ? limit : undefined }
  }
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
