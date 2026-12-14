// Reserved for the AI investigation (SPA-23/24). Static text only: no controls, no sample
// content, no network call. Nothing here may suggest the capability works today.
import Paper from '@mui/material/Paper'
import Typography from '@mui/material/Typography'

export function PlannedInvestigation() {
  return (
    <Paper component="section" variant="outlined" className="planned" aria-labelledby="planned-heading" sx={{ p: 2, mt: 3, borderStyle: 'dashed' }}>
      <Typography id="planned-heading" component="h2" variant="h6" sx={{ mt: 0 }}>
        AI investigation — planned, not available yet
      </Typography>
      <Typography color="text.secondary">
        A later release adds a model-drafted investigation with citations to the evidence above and a
        labelled confidence. Nothing here is generated today and no model is called.
      </Typography>
    </Paper>
  )
}
