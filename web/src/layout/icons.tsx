// The two icons the shell needs, drawn inline instead of adding an icon package. The menu
// path is a Material Design icon (Apache 2.0); the Microsoft mark follows Microsoft's
// sign-in button guidance.
import SvgIcon, { type SvgIconProps } from '@mui/material/SvgIcon'

const icon = (d: string) =>
  function Icon(props: SvgIconProps) {
    return (
      <SvgIcon {...props}>
        <path d={d} />
      </SvgIcon>
    )
  }

export const MenuIcon = icon('M3 18h18v-2H3zm0-5h18v-2H3zm0-7v2h18V6z')
export function MicrosoftLogo(props: SvgIconProps) {
  return (
    <SvgIcon viewBox="0 0 21 21" {...props}>
      <rect x="1" y="1" width="9" height="9" fill="#f25022" />
      <rect x="11" y="1" width="9" height="9" fill="#7fba00" />
      <rect x="1" y="11" width="9" height="9" fill="#00a4ef" />
      <rect x="11" y="11" width="9" height="9" fill="#ffb900" />
    </SvgIcon>
  )
}
