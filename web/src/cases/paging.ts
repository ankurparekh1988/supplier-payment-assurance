// Numbered queue pages within the API's offset limit: a page is offered only if the server
// will serve it. The total stays exact; search and filters reach cases beyond the last page.

/** The furthest offset the case list accepts (the API's OFFSET_MAX). */
export const MAX_OFFSET = 10_000

/** How many numbered pages can be reached, and whether some cases lie beyond them. */
export function reachablePages(total: number, size: number): { count: number; capped: boolean } {
  const all = Math.ceil(total / size)
  const reachable = Math.floor(MAX_OFFSET / size) + 1
  return { count: Math.min(all, reachable), capped: all > reachable }
}
