// The API views this UI reads, typed by hand from the OpenAPI views and checked at runtime:
// a response that doesn't match is shown as an error, never half-rendered.
import columns from './columns.json'

type Guard<T> = (x: unknown) => x is T
type Obj = Record<string, unknown>

const isObj = (x: unknown): x is Obj => typeof x === 'object' && x !== null && !Array.isArray(x)
const str = (x: unknown): x is string => typeof x === 'string'
const num = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x)
const bool = (x: unknown): x is boolean => typeof x === 'boolean'
const nullable = <T>(g: Guard<T>) => (x: unknown): x is T | null => x === null || g(x)
const list = <T>(g: Guard<T>) => (x: unknown): x is T[] => Array.isArray(x) && x.every(g)
const record = <T>(g: Guard<T>) => (x: unknown): x is Record<string, T> =>
  isObj(x) && Object.values(x).every(g)

function shape<T>(fields: Record<string, Guard<unknown>>): Guard<T> {
  return (x: unknown): x is T => isObj(x) && Object.entries(fields).every(([k, g]) => g(x[k]))
}

export const MEMBER_COLUMNS: readonly string[] = columns.members
export const FLAG_COLUMNS: readonly string[] = columns.flags

export type Me = {
  tenant_id: string
  tenant_name: string | null
  roles: string[]
  /** What the roles allow, from the server's permission table; navigation follows it. */
  permissions: string[]
  engagement: Obj | null
  fresh_auth_at: string | null
  /** Minutes without a request before the server ends the session. */
  idle_minutes: number
}
export const isMe = shape<Me>({
  tenant_id: str, tenant_name: nullable(str), roles: list(str), permissions: list(str), engagement: nullable(isObj), fresh_auth_at: nullable(str),
  idle_minutes: (x: unknown): x is number => Number.isInteger(x) && (x as number) > 0,
})

/** Where records came from, from each payment's own import (never guessed by the UI). */
export type Provenance = 'PUBLISHED' | 'SYNTHETIC' | 'MIXED' | 'UNKNOWN'
const PROVENANCES: readonly string[] = ['PUBLISHED', 'SYNTHETIC', 'MIXED', 'UNKNOWN']
const isProvenance = (x: unknown): x is Provenance => typeof x === 'string' && PROVENANCES.includes(x)

/** A data source as the server names it; the UI holds no council names of its own. */
export type SourceRef = { code: string; name: string }
const isSourceRef = shape<SourceRef>({ code: str, name: str })

export type TenantSummary = {
  state: string
  coverage: string | null
  potential_exposure: string | null
  label: string
  counts: Record<string, number>
  covered_targets: number
  gap_targets: number
  historical: Record<string, string> | null
  sources: SourceRef[]
  /** The latest build's months combined; null before any build. */
  provenance: Provenance | null
  /** potential_exposure split by each case's live status; empty when that figure is null. */
  exposure_by_status: Record<string, string>
  /** The second, separate figure; never added to potential_exposure. */
  post_dissolution: PostDissolution
}

/** Payments after the supplier company's dissolution, gross; null fields unless current. */
export type PostDissolution = {
  gross_value: string | null
  payments: number | null
  credit_unresolved: number | null
  current: boolean
  label: string
}
const isPostDissolution = shape<PostDissolution>({
  gross_value: nullable(str), payments: nullable(num), credit_unresolved: nullable(num), current: bool, label: str,
})

export const isTenantSummary = shape<TenantSummary>({
  state: str, coverage: nullable(str), potential_exposure: nullable(str), label: str,
  counts: record(num), covered_targets: num, gap_targets: num, historical: nullable(record(str)),
  sources: list(isSourceRef), provenance: nullable(isProvenance), exposure_by_status: record(str),
  post_dissolution: isPostDissolution,
})

export type CaseSummary = {
  id: string
  family: string
  status: string
  severity: string
  amount: string
  members: number
  potential_exposure: string
  evidence_current: boolean
  incomplete_reasons: string[]
  version: number
  revision_no: number
  sources: SourceRef[]
  suppliers: string[]
  /** Its payments and credits: all published, all synthetic, both (MIXED), or unverified. */
  provenance: Provenance
}
export const isCaseSummary = shape<CaseSummary>({
  id: str, family: str, status: str, severity: str, amount: str, members: num,
  potential_exposure: str, evidence_current: bool, incomplete_reasons: list(str), version: num,
  revision_no: num, sources: list(isSourceRef), suppliers: list(str), provenance: isProvenance,
})

/** ``total`` counts the cases matching the filters on an offset page; null with a cursor. */
export type CasePage = { items: CaseSummary[]; next_cursor: string | null; generation: number | null; total: number | null }
export const isCasePage = shape<CasePage>({
  items: list(isCaseSummary), next_cursor: nullable(str), generation: nullable(num), total: nullable(num),
})

export type DecisionView = {
  id: string
  decision: string
  final: boolean
  case_version: number
  revision_no: number
  actor_role: string
  decided_at: string
}
export const isDecisionView = shape<DecisionView>({
  id: str, decision: str, final: bool, case_version: num, revision_no: num, actor_role: str, decided_at: str,
})

export type CaseDetail = {
  case: CaseSummary
  anchor_payment_id: string
  superseded_by: string | null
  origin_case_id: string | null
  decisions: DecisionView[]
  decisions_total: number
  links: string[]
  links_total: number
}
export const isCaseDetail = shape<CaseDetail>({
  case: isCaseSummary, anchor_payment_id: str, superseded_by: nullable(str), origin_case_id: nullable(str),
  decisions: list(isDecisionView), decisions_total: num, links: list(str), links_total: num,
})

export type DecisionResponse = { decision_id: string; decision: string; final: boolean; replayed: boolean; case: CaseSummary }
export const isDecisionResponse = shape<DecisionResponse>({
  decision_id: str, decision: str, final: bool, replayed: bool, case: isCaseSummary,
})

export type Challenge = { nonce: string; expires_in: number }
export const isChallenge = shape<Challenge>({ nonce: str, expires_in: num })

export type MemberRow = {
  payment_id: string
  role: string
  gross: string
  reversal_status: string
  reversal_source: string
  credit_payment_id: string | null
  payment_date: string
  period: string
  record_number: number
  /** Null when the published record names no supplier (blank or redacted). */
  supplier_name: string | null
  source: string
  /** This payment's own record: PUBLISHED, SYNTHETIC or UNKNOWN. */
  provenance: Provenance
  source_name: string
  /** The supplier's linked Companies House company; all null when it has none. */
  company_number: string | null
  company_name: string | null
  /** Its current status, as published: never applied to a past date. */
  company_status: string | null
  company_incorporated_on: string | null
  company_dissolved_on: string | null
  company_checked_at: string | null
  company_link: 'AUTO_EXACT_CURRENT' | 'OPERATOR_CONFIRMED' | null
  /** From the company's dates only: did it exist on this payment's date? */
  company_on_payment_date: 'BEFORE_INCORPORATION' | 'EXISTED' | 'AFTER_DISSOLUTION' | 'UNKNOWN' | null
}
const isLink = (x: unknown): x is MemberRow['company_link'] =>
  x === null || x === 'AUTO_EXACT_CURRENT' || x === 'OPERATOR_CONFIRMED'
const isOnDate = (x: unknown): x is MemberRow['company_on_payment_date'] =>
  x === null || x === 'BEFORE_INCORPORATION' || x === 'EXISTED' || x === 'AFTER_DISSOLUTION' || x === 'UNKNOWN'
export const isMemberRow = shape<MemberRow>({
  payment_id: str, role: str, gross: str, reversal_status: str, reversal_source: str,
  credit_payment_id: nullable(str), payment_date: str, period: str, record_number: num,
  supplier_name: nullable(str), source: str, provenance: isProvenance, source_name: str,
  company_number: nullable(str), company_name: nullable(str), company_status: nullable(str),
  company_incorporated_on: nullable(str), company_dissolved_on: nullable(str),
  company_checked_at: nullable(str), company_link: isLink, company_on_payment_date: isOnDate,
})

export type FlagRow = {
  pair_key: string
  rule: string
  disposition: string
  earlier_payment_id: string
  later_payment_id: string
  reversal_status: string
  credit_payment_id: string | null
  severity: string
}
export const isFlagRow = shape<FlagRow>({
  pair_key: str, rule: str, disposition: str, earlier_payment_id: str, later_payment_id: str,
  reversal_status: str, credit_payment_id: nullable(str), severity: str,
})

// The service drops the internal keyset column before sending rows.
export type DecisionRow = DecisionView
export const isDecisionRow = isDecisionView

export type LinkRow = { related_case_id: string }
export const isLinkRow = shape<LinkRow>({ related_case_id: str })

export type RowsPage<T> = { items: T[]; next_cursor: string | null }
export function isRowsPage<T>(x: unknown, row: Guard<T>): x is RowsPage<T> {
  return isObj(x) && list(row)(x.items) && nullable(str)(x.next_cursor)
}

/** The procedure clause a rule claim cites, as its rulebook states it. */
export type DraftRule = {
  corpus: 'synthetic' | 'published'
  label: string
  publisher: string
  title: string
  clause_id: string
  heading: string
  text: string
  version_label: string
  effective_from: string
  effective_to: string | null
  licence: string
  licence_url: string | null
  attribution: string
}
export type DraftClaim = {
  id: string
  predicate: string
  stance: string
  /** What the claim is about: the case's own facts, a flag, its payments, or a procedure rule. */
  target: 'case' | 'flag' | 'members' | 'rule'
  /** The server's sentence, filled from checked values; never the model's text. */
  sentence: string
  payments: string[]
  rule?: DraftRule | null
}
export type DraftReason = { code: string; sentence: string; claims: string[] }
/** Something missing, or a next step; `payments` are what its subject stands for (a flag's pair). */
export type DraftItem = { code: string; label: string; payment: string | null; payments: string[] }
export type Draft = {
  assessment: string
  claims: DraftClaim[]
  reasoning: DraftReason[]
  missing: DraftItem[]
  next_steps: DraftItem[]
  limitations: { code: string; label: string }[]
  model: string
  prompt_version: string
  generated_at: string
  revision_no: number
}
const oneOf = <T extends string>(...values: readonly T[]) => (x: unknown): x is T => (values as readonly unknown[]).includes(x)
const isDraftItem = shape<DraftItem>({ code: str, label: str, payment: nullable(str), payments: list(str) })
const isDraftRule = shape<DraftRule>({
  corpus: oneOf('synthetic', 'published'), label: str, publisher: str, title: str, clause_id: str, heading: str, text: str,
  version_label: str, effective_from: str, effective_to: nullable(str), licence: str, licence_url: nullable(str), attribution: str,
})
const optional = <T>(g: Guard<T>) => (x: unknown): x is T | null | undefined => x === undefined || x === null || g(x)
const isDraft = shape<Draft>({
  assessment: str,
  claims: list(shape<DraftClaim>({
    id: str, predicate: str, stance: str, target: oneOf('case', 'flag', 'members', 'rule'), sentence: str, payments: list(str),
    rule: optional(isDraftRule),
  })),
  reasoning: list(shape<DraftReason>({ code: str, sentence: str, claims: list(str) })),
  missing: list(isDraftItem), next_steps: list(isDraftItem),
  limitations: list(shape<{ code: string; label: string }>({ code: str, label: str })),
  model: str, prompt_version: str, generated_at: str, revision_no: num,
})

/** An investigation's state, as a request for one answers. */
export type InvestigationState = { case_id: string; state: string; run_no: number; reason_code: string | null; replayed: boolean }
const STATE = { case_id: str, state: str, run_no: num, reason_code: nullable(str), replayed: bool }
export const isInvestigationState = shape<InvestigationState>(STATE)

/** The state, when and whether by this reader it was asked for, and the draft or why it is withheld. */
export type Investigation = InvestigationState & {
  content: 'available' | 'permission_required' | 'out_of_date' | null
  current: boolean | null
  draft: Draft | null
  requested_at: string | null
  requested_by_you: boolean | null
}
export const isInvestigation = shape<Investigation>({
  ...STATE, content: nullable(oneOf('available', 'permission_required', 'out_of_date')), current: nullable(bool), draft: nullable(isDraft),
  requested_at: nullable(str), requested_by_you: nullable(bool),
})

export type Problem = { status: number; code: string }
export const isProblem = shape<Problem>({ status: num, code: str })

// Screening cases (compliance review). Scores and amounts stay exact strings.
export type ScreeningStatus = 'OPEN' | 'CONFIRMED' | 'FALSE_POSITIVE'
const isScreeningStatus = oneOf<ScreeningStatus>('OPEN', 'CONFIRMED', 'FALSE_POSITIVE')
const isSubjectKind = oneOf('SUPPLIER', 'OFFICER', 'PSC')
const isHitResult = oneOf('STRONG', 'POSSIBLE')
const isScore = (x: unknown): x is string => typeof x === 'string' && /^\d{1,3}\.\d{2}$/.test(x)

export type ScreeningCase = {
  id: string
  supplier_id: string
  /** One of the supplier's published spellings; null when none is readable. */
  supplier: string | null
  subject_kind: string
  subject_form: string
  unique_id: string
  entry_kind: string
  regime: string
  result: string
  score: string
  status: ScreeningStatus
  version: number
  opened_at: string
}
export const isScreeningCase = shape<ScreeningCase>({
  id: str, supplier_id: str, supplier: nullable(str), subject_kind: isSubjectKind, subject_form: str,
  unique_id: str, entry_kind: str, regime: str, result: isHitResult, score: isScore,
  status: isScreeningStatus, version: num, opened_at: str,
})

export type ScreeningPage = { items: ScreeningCase[]; total: number }
export const isScreeningPage = shape<ScreeningPage>({ items: list(isScreeningCase), total: num })

export type Agreed = { kind: string; value: string }
export type ScreeningHit = {
  id: string
  result: string
  score: string
  subject_kind: string
  subject_form: string
  matched_form: string
  agreed: Agreed[]
  relationship: string | null
  control_band: string[]
  source_date: string | null
  entry_kind: string
  regime: string
  designated_on: string | null
  list_generated_on: string
  load_sequence: number
  screened_at: string
}
export const isScreeningHit = shape<ScreeningHit>({
  id: str, result: isHitResult, score: isScore, subject_kind: isSubjectKind, subject_form: str,
  matched_form: str, agreed: list(shape<Agreed>({ kind: str, value: str })), relationship: nullable(str),
  control_band: list(str), source_date: nullable(str), entry_kind: str, regime: str,
  designated_on: nullable(str), list_generated_on: str, load_sequence: num, screened_at: str,
})

export type ScreeningDecision = {
  id: string
  decision: 'CONFIRMED' | 'FALSE_POSITIVE'
  comment: string
  case_version: number
  hit_id: string
  actor_role: string
  decided_at: string
}
export const isScreeningDecision = shape<ScreeningDecision>({
  id: str, decision: oneOf('CONFIRMED', 'FALSE_POSITIVE'), comment: str, case_version: num, hit_id: str,
  actor_role: str, decided_at: str,
})

export type ScreeningCheck = { check: string; state: string; reason: string | null }

export type ScreeningDetail = {
  case: ScreeningCase
  head: ScreeningHit
  hits: ScreeningHit[]
  hits_total: number
  decisions: ScreeningDecision[]
  decisions_total: number
  /** Current payments on or after the designation; null when the entry is undated. */
  supplier_result: string | null
  checks: ScreeningCheck[]
}
export const isScreeningDetail = shape<ScreeningDetail>({
  case: isScreeningCase, head: isScreeningHit, hits: list(isScreeningHit), hits_total: num,
  decisions: list(isScreeningDecision), decisions_total: num,
  supplier_result: nullable(str),
  checks: list(shape<ScreeningCheck>({ check: oneOf('DIRECT', 'IDENTITY', 'RELATED'), state: str, reason: nullable(str) })),
})

export type ScreeningDecisionResponse = { decision: ScreeningDecision; case: ScreeningCase; replayed: boolean }
export const isScreeningDecisionResponse = shape<ScreeningDecisionResponse>({
  decision: isScreeningDecision, case: isScreeningCase, replayed: bool,
})

// Anomaly cases (rule flags on single payments). Amounts stay exact strings.
export const ANOMALY_STATUSES = ['REVIEW_REQUIRED', 'CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN', 'SUPERSEDED'] as const
export const ANOMALY_KINDS = ['UNMATCHED_CREDIT', 'POST_DISSOLUTION', 'UNUSUAL_AMOUNT', 'OFF_CYCLE'] as const
export const ANOMALY_DECISIONS = ['NO_ISSUE', 'CREDIT_CLEARED', 'RECOVERY_REQUESTED', 'BUDGET_HOLDER_QUERY'] as const
export type AnomalyStatus = (typeof ANOMALY_STATUSES)[number]
export type AnomalyKind = (typeof ANOMALY_KINDS)[number]
export type AnomalyDecisionCode = (typeof ANOMALY_DECISIONS)[number]
const isAnomalyStatus = oneOf(...ANOMALY_STATUSES)
const isAnomalyKind = oneOf(...ANOMALY_KINDS)
const isDecisionCode = oneOf(...ANOMALY_DECISIONS)

export type AnomalyCase = {
  id: string
  payment_id: string
  source: string
  source_name: string
  period: string
  payment_date: string
  supplier: string | null
  status: AnomalyStatus
  severity: string
  kinds: AnomalyKind[]
  amount: string
  /** Null when no rule that flagged it has an exposure measure, or once superseded. */
  exposure: string | null
  credit_unresolved: boolean
  evidence_current: boolean
  version: number
  /** Paid by procurement card, where the publisher says. */
  card_payment: boolean | null
}
export const isAnomalyCase = shape<AnomalyCase>({
  id: str, payment_id: str, source: str, source_name: str, period: str, payment_date: str,
  supplier: nullable(str), status: isAnomalyStatus, severity: oneOf('HIGH', 'MEDIUM', 'LOW'),
  kinds: list(isAnomalyKind), amount: str, exposure: nullable(str), credit_unresolved: bool,
  evidence_current: bool, version: num, card_payment: nullable(bool),
})

export type AnomalyPage = {
  items: AnomalyCase[]
  next_cursor: string | null
  /** Rows not evaluated, by KIND.REASON, over each month's latest run; whatever the filters. */
  gaps: Record<string, number>
}
export const isAnomalyPage = shape<AnomalyPage>({ items: list(isAnomalyCase), next_cursor: nullable(str), gaps: record(num) })

export type RuleOutcome = {
  kind: AnomalyKind
  verdict: 'FLAGGED' | 'CLEAR' | 'GAP' | 'NOT_APPLICABLE'
  gap: string | null
  evidence: Record<string, string>
}
const isRuleOutcome = shape<RuleOutcome>({
  kind: isAnomalyKind, verdict: oneOf('FLAGGED', 'CLEAR', 'GAP', 'NOT_APPLICABLE'), gap: nullable(str), evidence: record(str),
})

export type AnomalyDecisionRecord = {
  id: string
  decision: AnomalyDecisionCode
  final: boolean
  case_version: number
  actor_role: string
  decided_at: string
}
const isAnomalyDecisionRecord = shape<AnomalyDecisionRecord>({
  id: str, decision: isDecisionCode, final: bool, case_version: num, actor_role: str, decided_at: str,
})

export type AnomalyDetail = {
  case: AnomalyCase
  head_run_id: string
  /** The payment's reversal status in the head run, when a credit was looked for. */
  reversal: string | null
  credit_id: string | null
  rules: RuleOutcome[]
  decisions: AnomalyDecisionRecord[]
  /** The earlier payments both history rules used, as published by the as-of month. */
  history: HistoryPayment[]
}
export type HistoryPayment = { payment_id: string; payment_date: string; amount: string; card_payment: boolean | null }
const isHistoryPayment = shape<HistoryPayment>({ payment_id: str, payment_date: str, amount: str, card_payment: nullable(bool) })
export const isAnomalyDetail = shape<AnomalyDetail>({
  case: isAnomalyCase, head_run_id: str, reversal: nullable(str), credit_id: nullable(str),
  rules: list(isRuleOutcome), decisions: list(isAnomalyDecisionRecord), history: list(isHistoryPayment),
})

export type AnomalyDecisionResponse = {
  decision_id: string
  decision: AnomalyDecisionCode
  final: boolean
  replayed: boolean
  case: AnomalyCase
}
export const isAnomalyDecisionResponse = shape<AnomalyDecisionResponse>({
  decision_id: str, decision: isDecisionCode, final: bool, replayed: bool, case: isAnomalyCase,
})
