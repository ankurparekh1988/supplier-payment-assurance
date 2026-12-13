/** Whether this window is a sign-in pop-up coming back with a response for its opener. */
export function isPopupCallback(location: Pick<Location, 'search' | 'hash'>, opener: unknown): boolean {
  return opener !== null && opener !== undefined && /[?#&](code|error)=/.test(`${location.search}${location.hash}`)
}
