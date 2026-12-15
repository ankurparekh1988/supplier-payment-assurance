// The shared find-and-filter row: every control is the same height on one line, labels sit
// on the outline for text and select fields alike, and a note goes below the row so it
// never pushes a control out of line. Later screens reuse it rather than their own margins.
import Box from '@mui/material/Box'
import type { ReactNode } from 'react'

type Props = { label: string; note?: ReactNode; children: ReactNode }

export function FilterToolbar({ label, note, children }: Props) {
  return (
    <Box role="toolbar" aria-label={label} sx={{ my: 2 }}>
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1.5, alignItems: 'center' }}>{children}</Box>
      {note && (
        <p className="caption" style={{ margin: '8px 0 0' }}>
          {note}
        </p>
      )}
    </Box>
  )
}

/** A group of controls inside the toolbar (a form), laid out like the toolbar itself. */
export const GROUP = { display: 'flex', flexWrap: 'wrap', gap: 1.5, alignItems: 'center' } as const
