// Reserved for the AI investigation (SPA-23/24), in its own evidence tab so findings,
// citations, confidence and explanations have room later. Static text only: no controls,
// no sample content, no network call. Nothing here may suggest the capability works today.
import Box from '@mui/material/Box'
import Chip from '@mui/material/Chip'
import Typography from '@mui/material/Typography'
import { token } from '../tokens'

export function PlannedInvestigation() {
  return (
    <Box component="section" className="planned" aria-labelledby="planned-heading" sx={{ py: 1 }}>
      <Typography id="planned-heading" component="h2" variant="h2" sx={{ mt: 0, mb: 1 }}>
        AI investigation — planned, not available yet
      </Typography>
      <Chip size="small" label="Planned" sx={{ bgcolor: token('info-bg'), color: token('info'), fontWeight: 400, fontSize: '12px', mb: 1.5 }} />
      <Typography color="text.secondary">
        A later release adds a model-drafted investigation with citations to this case's evidence and a
        labelled confidence. Nothing here is generated today and no model is called.
      </Typography>
    </Box>
  )
}
