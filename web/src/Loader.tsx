// A spinner while data loads, so people can see work is under way and don't reload. Screen
// readers hear its label; there is no visible loading text.
import Box from '@mui/material/Box'
import CircularProgress from '@mui/material/CircularProgress'

/**
 * An indeterminate progress spinner.
 *
 * Args:
 *   label: What is loading, read out by assistive technology.
 */
export function Loader({ label }: { label: string }) {
  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', py: 4 }}>
      <CircularProgress aria-label={label} size={32} />
    </Box>
  )
}
