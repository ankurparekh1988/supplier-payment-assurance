// The idle rule. The server ends a session after its idle limit without a request; the page
// counts the person's own input too, so someone reading a long case isn't signed out. Input
// since the last answer is passed on to the server as a keep-alive, at most once a minute.

const MAX_KEEP_ALIVE_MS = 60_000
const MAX_CHECK_MS = 15_000

export type IdleStep = 'sign-out' | 'keep-alive' | 'wait'

type Clocks = {
  /** Now, ms since the epoch. */
  now: number
  /** When the server last answered a request. */
  lastAnswer: number
  /** When the person last moved, typed, scrolled or touched. */
  lastInput: number
  /** The server's idle limit, ms. */
  limit: number
}

/** What to do at one check: sign out, tell the server the person is still here, or nothing. */
export function idleStep({ now, lastAnswer, lastInput, limit }: Clocks): IdleStep {
  if (now - Math.max(lastAnswer, lastInput) >= limit) return 'sign-out'
  // A quarter of a short limit, so the keep-alive lands well before the server's deadline.
  const keepAlive = Math.min(MAX_KEEP_ALIVE_MS, limit / 4)
  return lastInput > lastAnswer && now - lastAnswer >= keepAlive ? 'keep-alive' : 'wait'
}

/** How often to check, ms: often enough for a short limit, cheap for a long one. */
export function checkEvery(limit: number): number {
  return Math.min(MAX_CHECK_MS, limit / 8)
}
