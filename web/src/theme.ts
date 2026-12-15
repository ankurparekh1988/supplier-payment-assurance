// One Material UI theme on the fixed tokens (tokens.ts) and type scale (SPA-11 design
// §16.2), light and dark from the system setting. Cards 8px, controls 6px, rows 44px.
import { createTheme } from '@mui/material/styles'
import { FONT, TOKENS } from './tokens'

const palette = (t: (typeof TOKENS)['light'] | (typeof TOKENS)['dark']) => ({
  primary: { main: t.primary, dark: t['primary-hover'], contrastText: t['on-primary'] },
  secondary: { main: t.warning },
  success: { main: t.success },
  warning: { main: t.warning },
  error: { main: t.danger },
  info: { main: t.info },
  background: { default: t.page, paper: t.surface },
  text: { primary: t.text, secondary: t['text-muted'], disabled: t.disabled },
  divider: t.border,
})

const CONTROL = 6

export const theme = createTheme({
  cssVariables: { colorSchemeSelector: 'media' },
  colorSchemes: { light: { palette: palette(TOKENS.light) }, dark: { palette: palette(TOKENS.dark) } },
  shape: { borderRadius: 8 },
  typography: {
    fontFamily: FONT,
    fontSize: 14,
    htmlFontSize: 16,
    fontWeightRegular: 400,
    fontWeightMedium: 600,
    fontWeightBold: 600,
    h1: { fontSize: '28px', lineHeight: '36px', fontWeight: 600 },
    h2: { fontSize: '18px', lineHeight: '26px', fontWeight: 600 },
    h3: { fontSize: '16px', lineHeight: '24px', fontWeight: 600 },
    body1: { fontSize: '14px', lineHeight: '20px' },
    body2: { fontSize: '14px', lineHeight: '20px' },
    button: { fontSize: '14px', lineHeight: '20px', fontWeight: 600, textTransform: 'none' },
    caption: { fontSize: '12px', lineHeight: '16px' },
    overline: { fontSize: '12px', lineHeight: '16px', fontWeight: 600, letterSpacing: '0.04em' },
  },
  components: {
    MuiButton: { defaultProps: { disableElevation: true }, styleOverrides: { root: { borderRadius: CONTROL }, sizeMedium: { minHeight: 40 } } },
    // Small fields and medium buttons share one 40px control height across screens.
    MuiOutlinedInput: { styleOverrides: { root: { borderRadius: CONTROL }, sizeSmall: { minHeight: 40 } } },
    MuiChip: { styleOverrides: { root: { borderRadius: CONTROL } } },
    // Page buttons are controls: 6px, not the 8px card radius they'd take from the shape.
    MuiPaginationItem: { styleOverrides: { rounded: { borderRadius: CONTROL } } },
    MuiPaper: { styleOverrides: { outlined: { borderColor: 'var(--border)' } } },
    MuiToolbar: { styleOverrides: { root: { minHeight: 64, '@media (min-width: 600px)': { minHeight: 64 } } } },
    MuiTableCell: {
      styleOverrides: {
        root: { fontSize: '14px', lineHeight: '20px', borderColor: 'var(--border)', height: 44 },
        head: { fontWeight: 600, backgroundColor: 'var(--surface-subtle)' },
      },
    },
  },
})
