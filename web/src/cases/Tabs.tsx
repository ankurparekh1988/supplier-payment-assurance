// Material UI tabs (arrow keys, Home and End move between tabs); each panel renders, and so
// loads, only once its tab has been opened. The page holds the selection, so a link in one
// panel can open another.
import MuiTab from '@mui/material/Tab'
import MuiTabs from '@mui/material/Tabs'
import { type ReactNode, useState } from 'react'

export type Tab = { id: string; label: string; panel: () => ReactNode }

type Props = { tabs: Tab[]; label: string; selected: string; onSelect: (id: string) => void }

export function Tabs({ tabs, label, selected, onSelect }: Props) {
  const [opened, setOpened] = useState<ReadonlySet<string>>(() => new Set([selected]))
  if (!opened.has(selected)) setOpened(new Set(opened).add(selected))

  return (
    <div className="tabs">
      <MuiTabs
        value={selected}
        onChange={(_, id: string) => onSelect(id)}
        aria-label={label}
        // As before: an arrow key opens the tab it moves to.
        selectionFollowsFocus
        sx={{ borderBottom: 1, borderColor: 'divider' }}
      >
        {tabs.map((t) => (
          // 8px sides and no minimum width, so every tab fits a 1280px laptop even in a wider
          // fallback font (no Segoe UI on the machine), without a scrolling tab row.
          <MuiTab key={t.id} value={t.id} id={`tab-${t.id}`} aria-controls={`panel-${t.id}`} label={t.label} sx={{ minWidth: 0, px: 1 }} />
        ))}
      </MuiTabs>
      {tabs.map((t) => (
        <div
          key={t.id}
          role="tabpanel"
          id={`panel-${t.id}`}
          aria-labelledby={`tab-${t.id}`}
          hidden={t.id !== selected}
          tabIndex={0}
          className="tab-panel"
        >
          {opened.has(t.id) && t.panel()}
        </div>
      ))}
    </div>
  )
}
