// A page's frame: breadcrumbs back up the trail, the h1 and an optional subtitle.
import Breadcrumbs from '@mui/material/Breadcrumbs'
import Link from '@mui/material/Link'
import Typography from '@mui/material/Typography'
import type { ReactNode } from 'react'
import { PageHeading } from './PageHeading'

/** A step up the trail; without an href it names the area, not a page. */
export type Crumb = { label: string; href?: string }

/** Where the recovery review sits in the lifecycle navigation. */
export const RECOVERY: Crumb[] = [{ label: 'Payment assurance' }]
export const CASES: Crumb[] = [...RECOVERY, { label: 'Recovery review', href: '#/' }]
export const ANOMALIES: Crumb[] = [...RECOVERY, { label: 'Payment anomalies', href: '#/cases/anomalies' }]
/** Where supplier screening sits: Compliance, then its case list. */
export const COMPLIANCE: Crumb[] = [{ label: 'Compliance' }]
export const SCREENING: Crumb[] = [...COMPLIANCE, { label: 'Supplier screening', href: '#/cases/screening' }]

type Props = { title: string; subtitle?: ReactNode; trail?: Crumb[]; focus: boolean; children?: ReactNode }

export function PageContainer({ title, subtitle, trail, focus, children }: Props) {
  return (
    <>
      {trail && (
        <Breadcrumbs aria-label="Breadcrumb" sx={{ mb: 1, fontSize: '12px', lineHeight: '16px' }}>
          {trail.map((c) =>
            c.href ? (
              <Link key={c.label} href={c.href} underline="hover" color="inherit">
                {c.label}
              </Link>
            ) : (
              <span key={c.label}>{c.label}</span>
            ),
          )}
          <Typography color="text.primary" aria-current="page" sx={{ fontSize: 'inherit', lineHeight: 'inherit' }}>
            {title}
          </Typography>
        </Breadcrumbs>
      )}
      <PageHeading focus={focus}>{title}</PageHeading>
      {subtitle && (
        <Typography color="text.secondary" sx={{ mt: -0.5, mb: 2 }}>
          {subtitle}
        </Typography>
      )}
      {children}
    </>
  )
}
