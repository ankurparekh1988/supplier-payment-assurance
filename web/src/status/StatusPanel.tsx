import Button from '@mui/material/Button'
import Box from '@mui/material/Box'
import { useCallback, useEffect, useRef, useState } from 'react'

type ServiceState = 'checking' | 'ready' | 'unavailable'

const LABELS: Record<ServiceState, string> = {
  checking: 'Checking service status…',
  ready: 'Service ready',
  unavailable: 'Service unavailable',
}

// Only an explicit 200 {"status":"ready"} counts as ready; anything else, including a
// network error or an unexpected body, is shown as unavailable.
async function fetchState(signal: AbortSignal): Promise<ServiceState> {
  try {
    const response = await fetch('/ready', { signal, cache: 'no-store' })
    if (!response.ok) return 'unavailable'
    const body: unknown = await response.json()
    const ready =
      typeof body === 'object' && body !== null && (body as { status?: unknown }).status === 'ready'
    return ready ? 'ready' : 'unavailable'
  } catch {
    return signal.aborted ? 'checking' : 'unavailable'
  }
}

export function StatusPanel() {
  const [state, setState] = useState<ServiceState>('checking')
  // One in-flight check at a time: starting a check aborts the previous one, so a slow
  // older response can never overwrite a newer result.
  const inFlight = useRef<AbortController | null>(null)

  const runCheck = useCallback(async () => {
    inFlight.current?.abort()
    const controller = new AbortController()
    inFlight.current = controller
    const next = await fetchState(controller.signal)
    if (!controller.signal.aborted) setState(next)
  }, [])

  // Initial state is already 'checking', so the first check only sets the result.
  useEffect(() => {
    void runCheck()
    return () => inFlight.current?.abort()
  }, [runCheck])

  const recheck = useCallback(() => {
    setState('checking')
    void runCheck()
  }, [runCheck])

  return (
    // A compact line: it matters when something is wrong, so it stays small otherwise.
    <Box component="section" aria-labelledby="status-heading" className="status-panel" sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
      <h2 id="status-heading" className="visually-hidden">
        Service status
      </h2>
      <span aria-hidden="true" className={`status-dot status-${state}`} />
      {/* Status is conveyed by text, not colour alone, and announced to screen readers. */}
      <p role="status" aria-live="polite" className={`status status-${state}`} data-state={state}>
        {LABELS[state]}
      </p>
      <Button size="small" variant="text" onClick={recheck}>
        Check again
      </Button>
    </Box>
  )
}
