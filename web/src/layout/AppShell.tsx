// The signed-in layout (SPA-11 design §16): a light 64px header, a 248px side navigation
// (permanent on wide screens, a drawer on narrow ones) and the page, 24px from its edges.
import AppBar from '@mui/material/AppBar'
import Box from '@mui/material/Box'
import Container from '@mui/material/Container'
import Drawer from '@mui/material/Drawer'
import IconButton from '@mui/material/IconButton'
import List from '@mui/material/List'
import ListItem from '@mui/material/ListItem'
import ListItemButton from '@mui/material/ListItemButton'
import ListItemText from '@mui/material/ListItemText'
import ListSubheader from '@mui/material/ListSubheader'
import Toolbar from '@mui/material/Toolbar'
import Typography from '@mui/material/Typography'
import useMediaQuery from '@mui/material/useMediaQuery'
import type { Theme } from '@mui/material/styles'
import { type ReactNode, useState } from 'react'
import { StatusPanel } from '../status/StatusPanel'
import { token } from '../tokens'
import { BrandMark, BrandName } from './Brand'
import { MenuIcon } from './icons'

const WIDTH = 248

// The payment lifecycle (AMD-06, design §16.1). Only the recovery review is built; the
// rest is labelled planned and stays inert: no link, button, sample result or request.
// Each entry shows only to a person holding one of its permissions, as /me lists them from
// the server's own table; the server still refuses anything else.
const GROUPS: { title: string; name: string; note: string; needs: string[]; live?: true }[] = [
  { title: 'Finance', name: 'Invoice controls', note: 'Before payment · Planned', needs: ['invoice.register', 'invoice.read', 'hold.decide'] },
  { title: 'Payment assurance', name: 'Recovery review', note: 'After payment', needs: ['case.read'], live: true },
  { title: 'Compliance', name: 'Supplier screening', note: 'Planned', needs: ['screening.read'] },
  { title: 'Independent audit', name: 'Audit evidence', note: 'Planned', needs: ['evidence.export'] },
]

type Props = {
  /** Whether the queue itself is showing, or a page inside the recovery review. */
  current: 'queue' | 'section' | 'none'
  /** The signed-in person's permissions, from /me. */
  permissions: readonly string[]
  /** The signed-in organisation, as the server names the tenant; never an evidence source. */
  organisation: string
  account: ReactNode
  children: ReactNode
}

export function AppShell({ current, permissions, organisation, account, children }: Props) {
  const wide = useMediaQuery((theme: Theme) => theme.breakpoints.up('md'), { noSsr: true })
  const [open, setOpen] = useState(false)
  const visible = GROUPS.filter((g) => g.needs.some((p) => permissions.includes(p)))

  const navigation = (
    <Box sx={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      {wide && <Toolbar />}
      <Box component="nav" aria-label="Sections" sx={{ flexGrow: 1, overflowY: 'auto', py: 1 }}>
        {visible.length === 0 && <p className="caption" style={{ padding: '16px 24px', margin: 0 }}>No business areas for your role.</p>}
        {visible.map(({ title, name, note, live }) => (
          <List
            key={title}
            dense
            subheader={
              <ListSubheader
                component="div"
                className="nav-group-title"
                sx={{ bgcolor: 'transparent', color: token('text-muted'), fontSize: '12px', lineHeight: '16px', fontWeight: 600, textTransform: 'uppercase', pt: 2, pb: 1, px: 3 }}
              >
                {title}
              </ListSubheader>
            }
          >
            <ListItem disablePadding sx={{ px: 1 }}>
              {live ? (
                <ListItemButton
                  component="a"
                  href="#/"
                  selected={current !== 'none'}
                  aria-current={current === 'queue' ? 'page' : current === 'section' ? 'true' : undefined}
                  onClick={() => setOpen(false)}
                  sx={{
                    borderRadius: '6px',
                    borderLeft: '3px solid transparent',
                    '&.Mui-selected, &.Mui-selected:hover': { bgcolor: token('success-bg'), borderLeftColor: token('brand-gold') },
                  }}
                >
                  <NavText name={name} note={note} selected={current !== 'none'} />
                </ListItemButton>
              ) : (
                <Box sx={{ px: 2, py: 0.75, borderLeft: '3px solid transparent' }}>
                  <NavText name={name} note={note} />
                </Box>
              )}
            </ListItem>
          </List>
        ))}
      </Box>
      <Box sx={{ px: 3, py: 1.5, borderTop: 1, borderColor: 'divider' }}>
        <StatusPanel />
      </Box>
    </Box>
  )

  return (
    <Box sx={{ display: 'flex', minHeight: '100vh', bgcolor: token('page') }}>
      <AppBar
        position="fixed"
        color="inherit"
        elevation={0}
        sx={{ bgcolor: token('surface'), borderBottom: 1, borderColor: 'divider', zIndex: (theme) => theme.zIndex.drawer + 1 }}
      >
        <Toolbar sx={{ gap: 1.5, px: { xs: 2, sm: 3 } }}>
          {!wide && (
            <IconButton edge="start" aria-label="Open navigation" aria-expanded={open} onClick={() => setOpen(true)}>
              <MenuIcon />
            </IconButton>
          )}
          <BrandMark />
          <Box sx={{ flexGrow: 1, minWidth: 0 }}>
            <BrandName />
          </Box>
          {account}
        </Toolbar>
      </AppBar>

      <Drawer
        variant={wide ? 'permanent' : 'temporary'}
        open={wide || open}
        onClose={() => setOpen(false)}
        sx={{
          width: { md: WIDTH },
          flexShrink: 0,
          '& .MuiDrawer-paper': { width: WIDTH, boxSizing: 'border-box', bgcolor: token('surface'), borderColor: 'divider' },
        }}
      >
        {navigation}
      </Drawer>

      <Box component="main" id="main" tabIndex={-1} sx={{ flexGrow: 1, minWidth: 0, outline: 'none' }}>
        <Toolbar />
        {/* The workspace fills the width beside the navigation, so wide screens show more
            of each table instead of empty margins; the footnote lines up with it. */}
        <Container maxWidth={false} disableGutters sx={{ p: { xs: 2, sm: 3 } }}>
          {/* Everything below is this one organisation's data; the line says whose. */}
          <p className="caption" style={{ margin: '0 0 8px' }}>
            Organisation: <strong style={{ color: token('text'), fontWeight: 600 }}>{organisation}</strong>
          </p>
          {children}
        </Container>
        <Box component="footer" sx={{ px: { xs: 2, sm: 3 }, pb: 3 }}>
          <Footnote />
        </Box>
      </Box>
    </Box>
  )
}

function NavText({ name, note, selected = false }: { name: string; note: string; selected?: boolean }) {
  return (
    <ListItemText
      primary={name}
      secondary={note}
      slotProps={{
        primary: { sx: { fontSize: '14px', lineHeight: '20px', fontWeight: selected ? 600 : 400, color: selected ? token('primary') : token('text') } },
        secondary: { sx: { fontSize: '12px', lineHeight: '16px', color: token('text-muted') } },
      }}
    />
  )
}

export function Footnote() {
  return (
    <Typography className="caption" component="p">
      Brackenford Assurance is a fictional software vendor. Demo organisations are representative; their
      ledgers follow councils' published spending data, and no council is a customer, operator or endorser.
    </Typography>
  )
}
