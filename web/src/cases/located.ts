// Following a citation: the place it names in this case, and bringing that place into view.
import { type RefObject, useEffect, useRef } from 'react'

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
