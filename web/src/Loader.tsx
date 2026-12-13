// A spinner while data loads, so people can see work is under way and don't reload. Screen
// readers hear its label; there is no visible loading text.

/**
 * An indeterminate progress spinner.
 *
 * Args:
 *   label: What is loading, read out by assistive technology.
 */
export function Loader({ label }: { label: string }) {
  return (
    <div className="loader" role="progressbar" aria-label={label}>
      <span className="spinner" aria-hidden="true" />
    </div>
  )
}
