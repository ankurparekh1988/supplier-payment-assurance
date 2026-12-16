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
        sx={{ borderBottom: 1, borderColor: 'divider' }}
      >
        {tabs.map((t) => (
          // 8px sides and no minimum width, so every tab fits a 1280px laptop even in a wider
          // fallback font (no Segoe UI on the machine), without a scrolling tab row.
          <MuiTab key={t.id} id={`tab-${t.id}`} aria-controls={`panel-${t.id}`} label={t.label} sx={{ minWidth: 0, px: 1 }} />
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
