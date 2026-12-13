// A page's h1. After a route change it takes focus, so keyboard and screen-reader users
// start at the new page; on the first load focus stays where the browser put it.
import { type ReactNode, useEffect, useRef } from 'react'

export function PageHeading({ children, focus }: { children: ReactNode; focus: boolean }) {
  const ref = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    if (focus) ref.current?.focus()
  }, [focus])
  return (
    <h1 ref={ref} tabIndex={-1}>
      {children}
    </h1>
  )
}
