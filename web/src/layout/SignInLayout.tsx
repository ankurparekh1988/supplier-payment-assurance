// Before sign-in: one centred card on a quiet page, the service status and the footnote.
import Box from '@mui/material/Box'
import Paper from '@mui/material/Paper'
import Typography from '@mui/material/Typography'
import type { ReactNode } from 'react'
import { StatusPanel } from '../status/StatusPanel'
import { Footnote } from './AppShell'
import { BrandMark } from './Brand'

export function SignInLayout({ children }: { children: ReactNode }) {
  return (
    <Box
      component="main"
      id="main"
      tabIndex={-1}
      sx={{ minHeight: '100vh', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 3, p: 2, outline: 'none' }}
    >
      {children}
      <StatusPanel />
      <Box sx={{ maxWidth: 420, textAlign: 'center' }}>
        <Footnote />
      </Box>
    </Box>
  )
}

type CardProps = { title: string; children: ReactNode; action?: ReactNode }

/** The sign-in card; the same card carries the session-ended and refusal states. */
export function SignInCard({ title, children, action }: CardProps) {
  return (
    <Paper
      component="section"
      variant="outlined"
      aria-labelledby="sign-in-heading"
      sx={{ p: { xs: 3, sm: 4 }, width: '100%', maxWidth: 420, textAlign: 'center' }}
    >
      <Box sx={{ display: 'flex', justifyContent: 'center', mb: 1.5 }}>
        <BrandMark size={48} />
      </Box>
      <Typography id="sign-in-heading" component="h1" variant="h2" tabIndex={-1} sx={{ mb: 0.5, outline: 'none' }}>
        {title}
      </Typography>
      <Typography className="caption" component="p" sx={{ mb: 1.5 }}>
        By Brackenford Assurance
      </Typography>
      <Typography color="text.secondary" sx={{ mb: action ? 3 : 0 }}>
        {children}
      </Typography>
      {action}
    </Paper>
  )
}
