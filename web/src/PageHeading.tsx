// A page's h1. After a route change it takes focus, so keyboard and screen-reader users
// start at the new page; on the first load focus stays where the browser put it.
import Typography from '@mui/material/Typography'
import { type ReactNode, useEffect, useRef } from 'react'

export function PageHeading({ children, focus }: { children: ReactNode; focus: boolean }) {
  const ref = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    if (focus) ref.current?.focus()
  }, [focus])
  return (
    <Typography ref={ref} component="h1" variant="h1" tabIndex={-1} sx={{ mb: 0.5, outline: 'none' }}>
      {children}
    </Typography>
  )
}
