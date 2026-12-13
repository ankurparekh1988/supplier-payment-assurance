// The ARIA tabs pattern: arrow keys, Home and End move between tabs; each panel renders
// (and so loads) only once its tab has been opened.
import { type ReactNode, useRef, useState } from 'react'

export type Tab = { id: string; label: string; panel: () => ReactNode }

export function Tabs({ tabs, label }: { tabs: Tab[]; label: string }) {
  const [selected, setSelected] = useState(0)
  const [opened, setOpened] = useState<Set<number>>(() => new Set([0]))
  const refs = useRef<(HTMLButtonElement | null)[]>([])

  const select = (index: number): void => {
    setSelected(index)
    setOpened((o) => new Set(o).add(index))
    refs.current[index]?.focus()
  }

  const onKey = (event: React.KeyboardEvent): void => {
    const last = tabs.length - 1
    const moves: Record<string, number> = {
      ArrowRight: selected === last ? 0 : selected + 1,
      ArrowLeft: selected === 0 ? last : selected - 1,
      Home: 0,
      End: last,
    }
    if (event.key in moves) {
      event.preventDefault()
      select(moves[event.key])
    }
  }

  return (
    <div className="tabs">
      <div role="tablist" aria-label={label} onKeyDown={onKey}>
        {tabs.map((t, i) => (
          <button
            key={t.id}
            ref={(el) => {
              refs.current[i] = el
            }}
            role="tab"
            type="button"
            id={`tab-${t.id}`}
            aria-selected={i === selected}
            aria-controls={`panel-${t.id}`}
            tabIndex={i === selected ? 0 : -1}
            onClick={() => select(i)}
          >
            {t.label}
          </button>
        ))}
      </div>
      {tabs.map((t, i) => (
        <div
          key={t.id}
          role="tabpanel"
          id={`panel-${t.id}`}
          aria-labelledby={`tab-${t.id}`}
          hidden={i !== selected}
          tabIndex={0}
        >
          {opened.has(i) && t.panel()}
        </div>
      ))}
    </div>
  )
}
