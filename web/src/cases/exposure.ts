// The summary's potential exposure split by live status: what is still open for review,
// and what each kind of decision took out of it. Sums run in pence, never floats.

const OPEN = new Set(['REVIEW_REQUIRED', 'INCOMPLETE'])
// Decided statuses in a fixed order, so the caption reads the same each time.
const DECIDED = ['CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN', 'SUPERSEDED']

const pence = (amount: string): number => Math.round(Number(amount) * 100)
const pounds = (p: number): string => (p / 100).toFixed(2)

/** The open cases' exposure, and each decided status's, in the API's decimal form. */
export function exposureSplit(byStatus: Record<string, string>): { open: string; decided: [string, string][] } {
  const open = Object.entries(byStatus).reduce((sum, [status, amount]) => sum + (OPEN.has(status) ? pence(amount) : 0), 0)
  const decided = DECIDED.filter((s) => byStatus[s] !== undefined).map((s): [string, string] => [s, byStatus[s]])
  return { open: pounds(open), decided }
}
