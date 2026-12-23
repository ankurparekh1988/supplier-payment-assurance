// Following a citation: the place it names in this case, and bringing that place into view.
import { type RefObject, useEffect, useRef } from 'react'
import { shortId } from '../format'

/** Where a citation leads. A new object each time, so the same link can be followed again. */
export type Place = { kind: 'case' } | { kind: 'payment'; id: string } | { kind: 'flag'; payments: readonly string[] }

/** Scroll to and focus the target once for each place followed, as soon as it is on the page. */
export function useLocated(place: Place | null, target: RefObject<HTMLElement | null>): void {
  const done = useRef<Place | null>(null)
  // After every render: the row may arrive with a later page, or once a filter is cleared.
  useEffect(() => {
    if (place === null || done.current === place || target.current === null) return
    done.current = place
    target.current.scrollIntoView({ block: 'center' })
    target.current.focus({ preventScroll: true })
  })
}

/** Where a citation's search stands: found, still paging, or not in the rows loaded. */
export function searchState(found: boolean, rows: number | null, next: string | null): 'found' | 'searching' | 'absent' {
  if (found) return 'found'
  return rows === null || next !== null ? 'searching' : 'absent'
}

/** Why a citation found nothing here: the draft can describe a newer case than this page. */
export function notLoaded(place: Exclude<Place, { kind: 'case' }>): string {
  const what = place.kind === 'payment' ? `Payment ${shortId(place.id)}` : `The flag on payments ${place.payments.map(shortId).join(' and ')}`
  return `${what} isn't in this case as loaded. The case may have changed since; reload the page to follow the citation.`
}
