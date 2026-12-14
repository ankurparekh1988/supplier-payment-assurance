// Material UI tabs (arrow keys, Home and End move between tabs); each panel renders, and so
// loads, only once its tab has been opened.
import MuiTab from '@mui/material/Tab'
import MuiTabs from '@mui/material/Tabs'
import { type ReactNode, useState } from 'react'

export type Tab = { id: string; label: string; panel: () => ReactNode }

export function Tabs({ tabs, label }: { tabs: Tab[]; label: string }) {
  const [selected, setSelected] = useState(0)
  const [opened, setOpened] = useState<Set<number>>(() => new Set([0]))

  const select = (index: number): void => {
    setSelected(index)
    setOpened((o) => new Set(o).add(index))
  }

  return (
    <div className="tabs">
      <MuiTabs
        value={selected}
        onChange={(_, index: number) => select(index)}
        aria-label={label}
        // As before: an arrow key opens the tab it moves to.
        selectionFollowsFocus
        variant="scrollable"
        scrollButtons="auto"
        allowScrollButtonsMobile
        sx={{ borderBottom: 1, borderColor: 'divider' }}
      >
        {tabs.map((t) => (
          <MuiTab key={t.id} id={`tab-${t.id}`} aria-controls={`panel-${t.id}`} label={t.label} />
        ))}
      </MuiTabs>
      {tabs.map((t, i) => (
        <div
          key={t.id}
          role="tabpanel"
          id={`panel-${t.id}`}
          aria-labelledby={`tab-${t.id}`}
          hidden={i !== selected}
          tabIndex={0}
          className="tab-panel"
        >
          {opened.has(i) && t.panel()}
        </div>
      ))}
    </div>
  )
}
