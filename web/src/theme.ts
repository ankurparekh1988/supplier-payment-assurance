// One Material UI theme in the Brackenford palette, light and dark from the system setting.
import { createTheme } from '@mui/material/styles'

export const theme = createTheme({
  cssVariables: { colorSchemeSelector: 'media' },
  colorSchemes: {
    light: {
      palette: {
        primary: { main: '#1f6f6b', contrastText: '#ffffff' },
        secondary: { main: '#8a6a1f' },
        error: { main: '#9b2c2c' },
        background: { default: '#f7f8fa', paper: '#ffffff' },
        text: { primary: '#1b2a41', secondary: '#47566b' },
      },
    },
    dark: {
      palette: {
        primary: { main: '#5cc5bd', contrastText: '#0f1724' },
        secondary: { main: '#d9b45a' },
        error: { main: '#f08c8c' },
        background: { default: '#0f1724', paper: '#18243a' },
        text: { primary: '#e8edf4', secondary: '#b6c2d3' },
      },
    },
  },
  typography: { fontFamily: "system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif", button: { textTransform: 'none' } },
  shape: { borderRadius: 8 },
  components: {
    MuiButton: { defaultProps: { disableElevation: true } },
    MuiTableCell: { styleOverrides: { head: { fontWeight: 600 } } },
  },
})
