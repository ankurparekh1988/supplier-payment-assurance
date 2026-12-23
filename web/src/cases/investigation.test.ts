import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, test } from 'vitest'
import { Sentence } from './InvestigationPanel'
import { type Ask, reasonEvidence, reduceAsk, sentenceParts, statusText } from './investigation'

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
