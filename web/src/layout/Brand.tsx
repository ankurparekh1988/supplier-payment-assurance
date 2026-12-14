// The product mark and name, shared by the header and the sign-in card: the product leads
// (20px), and Brackenford, the fictional software vendor, is a 12px line beneath it.
import Box from '@mui/material/Box'
import Typography from '@mui/material/Typography'
import { token } from '../tokens'

export function BrandMark({ size = 32 }: { size?: number }) {
  return (
    <Box
      aria-hidden="true"
      sx={{
        width: size, height: size, borderRadius: '6px', flexShrink: 0, display: 'grid', placeItems: 'center',
        bgcolor: token('brand-teal'), color: token('shell-text'), fontWeight: 600, fontSize: size * 0.5,
      }}
    >
      S
    </Box>
  )
}

export function BrandName() {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography component="p" sx={{ fontWeight: 600, fontSize: '20px', lineHeight: '28px', color: token('text') }} noWrap>
        Supplier Payment Assurance
      </Typography>
      <Typography component="p" sx={{ fontSize: '12px', lineHeight: '16px', color: token('text-muted') }} noWrap>
        By Brackenford Assurance
      </Typography>
    </Box>
  )
}
