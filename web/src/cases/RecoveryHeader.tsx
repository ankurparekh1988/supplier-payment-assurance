// The Recovery queue's shared header pieces: the Duplicates and Anomalies switch, and the
// separate figures. The two figures are different measures that may overlap; neither page
// adds them.
import type { TenantSummary } from '../api/contracts'
import { ANOMALIES_HREF } from '../routes'
import Box from '@mui/material/Box'
import Paper from '@mui/material/Paper'
import Typography from '@mui/material/Typography'
import { summaryFigures } from './anomaly'

export function RecoverySwitch({ current }: { current: 'duplicates' | 'anomalies' }) {
  const links = [
    { id: 'duplicates', text: 'Duplicates', href: '#/' },
    { id: 'anomalies', text: 'Anomalies', href: ANOMALIES_HREF },
  ] as const
  return (
    <Box component="nav" aria-label="Recovery queues" sx={{ display: 'flex', gap: 3, mb: 2, borderBottom: 1, borderColor: 'divider' }}>
      {links.map((l) => (
        <Box
          key={l.id}
          component="a"
          href={l.href}
          aria-current={l.id === current ? 'page' : undefined}
          sx={{ py: 1, fontWeight: l.id === current ? 600 : 400, borderBottom: l.id === current ? 2 : 0, borderColor: 'primary.main', textDecoration: 'none' }}
        >
          {l.text}
        </Box>
      ))}
    </Box>
  )
}

/** Both figures, each with its own label, and the note that they are not added. */
export function SeparateFigures({ summary, only }: { summary: TenantSummary; only?: 'second' }) {
  const { figures, note } = summaryFigures(summary)
  const shown = only === 'second' ? figures.slice(1) : figures
  return (
    <Box component="section" aria-label="Separate figures" sx={{ mt: 2 }}>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: 'repeat(2, 1fr)' }}>
        {shown.map((f) => (
          <Paper key={f.title} variant="outlined" sx={{ p: 2, minWidth: 0 }}>
            <Typography component="h3" variant="h3">
              {f.title}
            </Typography>
            <p className="metric-value" style={{ margin: '8px 0' }}>
              {f.value}
            </p>
            <p className="caption" style={{ margin: 0 }}>
              {f.caption}
            </p>
          </Paper>
        ))}
      </Box>
      <p className="caption" style={{ margin: '8px 0 0' }}>
        {note}
      </p>
    </Box>
  )
}
