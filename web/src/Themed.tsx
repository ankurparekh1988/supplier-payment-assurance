// The Material UI theme, with its runtime styles stamped with this page load's nonce: the
// server's policy (style-src) runs only styles that carry it.
import createCache from '@emotion/cache'
import { CacheProvider } from '@emotion/react'
import CssBaseline from '@mui/material/CssBaseline'
import { ThemeProvider } from '@mui/material/styles'
import type { ReactNode } from 'react'
import { theme } from './theme'

// Browsers hide a nonce attribute's value from page content; the property still reads it.
const nonce = document.querySelector<HTMLMetaElement>('meta[property="csp-nonce"]')?.nonce || undefined
const cache = createCache({ key: 'spa', nonce })

/** Theme, baseline styles and the nonced style cache for everything below. */
export function Themed({ children }: { children: ReactNode }) {
  return (
    <CacheProvider value={cache}>
      <ThemeProvider theme={theme}>
        <CssBaseline />
        {children}
      </ThemeProvider>
    </CacheProvider>
  )
}
