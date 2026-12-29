// The investigation tab's rules, apart from its rendering: one key per deliberate request,
// kept while its outcome is unknown, and the words for every state the server reports.
import type { DraftClaim, DraftReason, Investigation } from '../api/contracts'
import { formatMoment } from '../format'

/** One request to investigate. `unknown`: it may have been made, so only its own key may repeat it. */
export type Ask =
  | { kind: 'idle' }
  | { kind: 'sending'; key: string }
  | { kind: 'unknown'; key: string }
  | { kind: 'refused'; code: string }

export type AskAction =
  | { type: 'ask'; key: string }
  | { type: 'retry' }
  | { type: 'done' }
  | { type: 'error'; code: string; status: number }

export function reduceAsk(state: Ask, action: AskAction): Ask {
  switch (action.type) {
    case 'ask':
      return state.kind === 'idle' || state.kind === 'refused' ? { kind: 'sending', key: action.key } : state
    case 'retry':
      return state.kind === 'unknown' ? { kind: 'sending', key: state.key } : state
    case 'done':
      return { kind: 'idle' }
    case 'error':
      if (state.kind !== 'sending') return state
      return action.code === 'network' || action.code === 'unexpected' || action.status >= 500
        ? { kind: 'unknown', key: state.key }
        : { kind: 'refused', code: action.code }
  }
}

const REASONS: Record<string, string> = {
  agent_not_available: "the AI agent isn't available here",
  case_changed: 'the case changed while it ran',
  evidence_not_current: "the case's evidence isn't current",
  case_closed: 'the case is closed',
  run_interrupted: 'the run was interrupted',
  ledger_unavailable: "the AI budget couldn't be checked",
  actor_revoked: 'the requester no longer has access',
  task_dead: 'it was retried too many times',
}

const words = (code: string): string => code.toLowerCase().replaceAll('_', ' ')
const because = (reason: string | null): string =>
  reason === null ? '' : reason in REASONS ? `: ${REASONS[reason]}` : ` (${words(reason)})`

export type Part = string | { payment: string }

/** A server sentence split at the payments it cites, so each can be shown as a link. */
export function sentenceParts(sentence: string, payments: readonly string[]): Part[] {
  const parts: Part[] = []
  let rest = sentence
  for (;;) {
    const next = payments.map((id) => ({ id, at: rest.indexOf(id) })).filter((f) => f.at >= 0).sort((x, y) => x.at - y.at).at(0)
    if (next === undefined) break
    parts.push(rest.slice(0, next.at), { payment: next.id })
    rest = rest.slice(next.at + next.id.length)
  }
  parts.push(rest)
  for (const id of payments) if (!sentence.includes(id)) parts.push(' ', { payment: id })
  return parts.filter((p) => p !== '')
}

/** What a reason rests on: every payment its claims name, once, and the claims with another place to show. */
export function reasonEvidence(reason: DraftReason, claims: readonly DraftClaim[]): { payments: string[]; places: DraftClaim[] } {
  const cited = claims.filter((c) => reason.claims.includes(c.id))
  return { payments: [...new Set(cited.flatMap((c) => c.payments))], places: cited.filter((c) => c.target !== 'members') }
}

/** Whether a run is still on its way, so there is an answer to check for. */
export const isWaiting = (state: string): boolean => state === 'QUEUED' || state === 'RUNNING'

const CHECK_EVERY = 3_000
const CHECK_FOR = 5 * 60_000

/**
 * How long until a waiting run is checked again. Every check extends the server session, so
 * checking ends after a few minutes: far longer than a run takes, and an unattended page
 * still reaches its idle limit.
 *
 * Args:
 *   waited: Milliseconds since this page began waiting.
 *
 * Returns:
 *   number | null: Milliseconds to the next check, or null to stop checking.
 */
export const checkAgainIn = (waited: number): number | null => (waited < CHECK_FOR ? CHECK_EVERY : null)

/** When the current run was asked for, and whether by this reader; never anyone's name. */
export function requestedText(view: Pick<Investigation, 'requested_at' | 'requested_by_you'>): string | null {
  if (view.requested_at === null) return null
  return `Requested ${formatMoment(view.requested_at)} by ${view.requested_by_you ? 'you' : 'a colleague'}.`
}

/** Whether a current draft is shown, so asking again is the lesser choice. */
export const hasCurrentDraft = (view: Investigation): boolean => view.content === 'available' && view.current === true

/** What a state without a draft means; an unknown state or reason is shown as it is. */
export function statusText(state: string, reason: string | null): string {
  switch (state) {
    case 'NOT_REQUESTED':
      return 'No AI draft. Nobody has requested an investigation of this case.'
    case 'QUEUED':
      return 'Queued. The investigation will start shortly.'
    case 'RUNNING':
      return 'Running. The AI is reviewing this case now.'
    case 'DRAFTED':
      return 'No AI draft to show. The investigation finished.'
    case 'DEFERRED_BUDGET':
      return "No AI draft. The investigation was deferred: today's or this month's AI budget is used."
    case 'DEFERRED_DISABLED':
      return 'No AI draft. The investigation was deferred: AI investigations are switched off.'
    case 'INCOMPLETE':
      return `No AI draft. The investigation didn't finish${because(reason)}.`
    case 'FAILED':
      return `No AI draft. The investigation failed${because(reason)}.`
    default:
      return `No AI draft. State: ${words(state)}.`
  }
}
