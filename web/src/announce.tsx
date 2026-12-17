// One polite live region for the whole app: route changes, recorded decisions, refusals.
// It deliberately has no role="status": the service-status panel is the page's only one.
import { createContext, type ReactNode, useCallback, useContext, useState } from 'react'

const Announce = createContext<(text: string) => void>(() => {})

export function Announcer({ children }: { children: ReactNode }) {
  const [text, setText] = useState('')
  // Clear first, so the same message twice is announced twice.
  const announce = useCallback((next: string) => {
    setText('')
    requestAnimationFrame(() => setText(next))
  }, [])
  return (
    <Announce.Provider value={announce}>
      {children}
      <div className="visually-hidden" aria-live="polite" data-testid="announcer">
        {text}
      </div>
    </Announce.Provider>
  )
}

export const useAnnounce = (): ((text: string) => void) => useContext(Announce)
