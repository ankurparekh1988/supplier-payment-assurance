import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, test } from 'vitest'
import type { Draft } from '../api/contracts'
import { DraftView, Sentence } from './InvestigationPanel'
import { type Ask, checkAgainIn, hasCurrentDraft, reasonEvidence, reduceAsk, requestedText, sentenceParts, statusText } from './investigation'

const sending: Ask = { kind: 'sending', key: 'k1' }

test('a click sends one fresh key, and a second click while it is sending changes nothing', () => {
  expect(reduceAsk({ kind: 'idle' }, { type: 'ask', key: 'k1' })).toEqual(sending)
  expect(reduceAsk(sending, { type: 'ask', key: 'k2' })).toEqual(sending)
})

test('an ambiguous answer keeps the key, and the retry sends the same one', () => {
  for (const [code, status] of [['network', 0], ['unexpected', 200], ['service_unavailable', 503]] as const) {
    const unknown = reduceAsk(sending, { type: 'error', code, status })
    expect(unknown).toEqual({ kind: 'unknown', key: 'k1' })
    expect(reduceAsk(unknown, { type: 'ask', key: 'k2' })).toEqual(unknown)
    expect(reduceAsk(unknown, { type: 'retry' })).toEqual(sending)
  }
})

test('a definite answer ends the attempt, so the next click gets its own key', () => {
  const refused = reduceAsk(sending, { type: 'error', code: 'conflict_version', status: 409 })
  expect(refused).toEqual({ kind: 'refused', code: 'conflict_version' })
  expect(reduceAsk(refused, { type: 'ask', key: 'k2' })).toEqual({ kind: 'sending', key: 'k2' })
  expect(reduceAsk(sending, { type: 'done' })).toEqual({ kind: 'idle' })
})

test('a waiting run is checked every few seconds, for a few minutes', () => {
  expect(checkAgainIn(0)).toBe(3_000)
  expect(checkAgainIn(4 * 60_000)).toBe(3_000)
  // Each check extends the server session, so an unattended page must stop asking.
  expect(checkAgainIn(5 * 60_000)).toBeNull()
})

test('every state is told in words, with its reason when there is one', () => {
  expect(statusText('NOT_REQUESTED', null)).toBe('No AI draft. Nobody has requested an investigation of this case.')
  expect(statusText('QUEUED', null)).toContain('Queued')
  expect(statusText('RUNNING', null)).toContain('Running')
  expect(statusText('DEFERRED_BUDGET', null)).toBe("No AI draft. The investigation was deferred: today's or this month's AI budget is used.")
  expect(statusText('DEFERRED_DISABLED', null)).toBe('No AI draft. The investigation was deferred: AI investigations are switched off.')
  expect(statusText('INCOMPLETE', 'agent_not_available')).toBe("No AI draft. The investigation didn't finish: the AI agent isn't available here.")
  expect(statusText('INCOMPLETE', 'case_changed')).toContain('the case changed while it ran')
  expect(statusText('FAILED', 'actor_revoked')).toContain('the requester no longer has access')
  // An unknown reason is shown as it is, never hidden.
  expect(statusText('INCOMPLETE', 'model_limit')).toBe("No AI draft. The investigation didn't finish (model limit).")
  expect(statusText('SOMETHING_NEW', null)).toBe('No AI draft. State: something new.')
})

test("a sentence is the server's, with each payment it names split out as a link", () => {
  const [a, b, c] = ['937caa3d-c683-4a8c-a39a-1465f1378f74', 'cd392bae-4ee9-4777-b94e-7a059a2c1166', '0f0f0f0f-0000-4000-8000-000000000000']
  expect(sentenceParts(`Payment ${b} is after payment ${a}.`, [a, b])).toEqual([
    'Payment ', { payment: b }, ' is after payment ', { payment: a }, '.',
  ])
  expect(sentenceParts('The case status is review required.', [])).toEqual(['The case status is review required.'])
  // A cited payment the sentence doesn't name still gets its link, at the end.
  expect(sentenceParts('Invoice reference', [c])).toEqual(['Invoice reference', ' ', { payment: c }])
})

test('two reasons with the same words each lead to their own evidence', () => {
  const claim = (id: string, target: 'flag' | 'members' | 'case', payments: string[]) => ({ id, predicate: 'p', stance: 'supports', target, sentence: 's', payments })
  const claims = [claim('k1', 'flag', ['a', 'b']), claim('k2', 'flag', ['a', 'c']), claim('k3', 'members', ['b', 'a'])]
  const reason = (...cited: string[]) => ({ code: 'flagged_by_rule', sentence: 'The duplicate rule flagged this pair.', claims: cited })
  expect(reasonEvidence(reason('k1'), claims)).toEqual({ payments: ['a', 'b'], places: [claims[0]] })
  expect(reasonEvidence(reason('k2'), claims)).toEqual({ payments: ['a', 'c'], places: [claims[1]] })
  // Payments shared by several claims are linked once; member claims need no other link.
  expect(reasonEvidence(reason('k1', 'k3'), claims)).toEqual({ payments: ['a', 'b'], places: [claims[0]] })
})

test('markup in a sentence is shown as text, never as an element', () => {
  const text = 'Paid to <b>x</b> <img src=x onerror=1>.'
  const html = renderToStaticMarkup(createElement(Sentence, { text, payments: [], onShow: () => {} }))
  expect(html).toBe('Paid to &lt;b&gt;x&lt;/b&gt; &lt;img src=x onerror=1&gt;.')
})

const A = '937caa3d-c683-4a8c-a39a-1465f1378f74'
const B = 'cd392bae-4ee9-4777-b94e-7a059a2c1166'
const C = '0f0f0f0f-0000-4000-8000-000000000000'
const draft = (revision_no: number): Draft => ({
  assessment: 'possible_duplicate', claims: [], reasoning: [], limitations: [],
  missing: [
    { code: 'invoice_reference', label: 'Invoice reference', payment: null, payments: [A, B] },
    { code: 'invoice_reference', label: 'Invoice reference', payment: null, payments: [A, C] },
  ],
  next_steps: [], model: 'offline-fixture', prompt_version: 'dup-investigate/2', generated_at: '2026-12-23T12:00:00Z', revision_no,
})
const shown = (d: Draft, revision: number): string =>
  renderToStaticMarkup(createElement(DraftView, { draft: d, runNo: 1, revision, onShow: () => {} }))

test('two lines about two flags each name their own payments', () => {
  const html = shown(draft(1), 1)
  const lines = html.split('<li>').slice(1).map((li) => [...li.matchAll(/aria-label="Show payment ([^"]+)"/g)].map((m) => m[1]))
  expect(lines).toEqual([[A, B], [A, C]])
  expect(html).not.toContain('This draft describes case revision')
})

test('an item stored before items named their payments keeps its one payment link', () => {
  const stored = { ...draft(1), missing: [{ code: 'invoice_reference', label: 'Invoice reference', payment: B, payments: [] }] }
  expect(shown(stored, 1)).toContain(`aria-label="Show payment ${B}"`)
})

test('a draft of another revision says so before its links are followed', () => {
  expect(shown(draft(2), 1)).toContain('This draft describes case revision 2; this page shows revision 1.')
})

test('who asked is you or a colleague, with when, and never a name', () => {
  const at = '2026-12-28T09:59:00Z'
  expect(requestedText({ requested_at: at, requested_by_you: true })).toBe('Requested 28/12/2026 09:59:00 GMT by you.')
  expect(requestedText({ requested_at: at, requested_by_you: false })).toBe('Requested 28/12/2026 09:59:00 GMT by a colleague.')
  expect(requestedText({ requested_at: null, requested_by_you: null })).toBeNull()
})

test('a current draft makes asking again the lesser choice', () => {
  const view = {
    case_id: 'c', state: 'DRAFTED', run_no: 1, reason_code: null, replayed: false,
    content: 'available', current: true, draft: null, requested_at: null, requested_by_you: null,
  } as const
  expect(hasCurrentDraft(view)).toBe(true)
  expect(hasCurrentDraft({ ...view, content: 'out_of_date', current: false })).toBe(false)
  expect(hasCurrentDraft({ ...view, content: 'permission_required', current: null })).toBe(false)
})
