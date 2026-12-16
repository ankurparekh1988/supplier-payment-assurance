// Today's date in the UK, as the date fields compare it (YYYY-MM-DD).
export function todayIso(): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/London' }).format(new Date())
}
