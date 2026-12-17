// The fixed palette (SPA-11 design §16.2). styles.css declares these as CSS custom
// properties; Material UI needs the literal values, so the theme reads them from here. A
// unit test keeps the two identical. Components use the tokens, never their own colours.
export const TOKENS = {
  light: {
    'brand-navy': '#1B2A41', 'brand-teal': '#1F6F6B', 'brand-gold': '#8A6A1F',
    page: '#F7F8FA', surface: '#FFFFFF', 'surface-subtle': '#EEF1F5',
    text: '#1B2A41', 'text-muted': '#47566B', border: '#D5DCE5',
    shell: '#FFFFFF', 'shell-text': '#1B2A41', 'shell-muted': '#47566B',
    primary: '#1F6F6B', 'primary-hover': '#195A57', 'on-primary': '#FFFFFF',
    success: '#1F6F6B', 'success-bg': '#E6F2EF', warning: '#8A6A1F', 'warning-bg': '#FBF3DC',
    danger: '#9B2C2C', 'danger-bg': '#FBEAEA', info: '#315F88', 'info-bg': '#E8F0F8',
    disabled: '#66758A',
  },
  dark: {
    'brand-navy': '#1B2A41', 'brand-teal': '#1F6F6B', 'brand-gold': '#8A6A1F',
    page: '#0F1724', surface: '#18243A', 'surface-subtle': '#223149',
    text: '#E8EDF4', 'text-muted': '#B6C2D3', border: '#3B4B63',
    shell: '#1B2A41', 'shell-text': '#FFFFFF', 'shell-muted': '#B6C2D3',
    primary: '#5CC5BD', 'primary-hover': '#79D2CB', 'on-primary': '#0F1724',
    success: '#5CC5BD', 'success-bg': '#173C3B', warning: '#D9B45A', 'warning-bg': '#3D3320',
    danger: '#F08C8C', 'danger-bg': '#42292E', info: '#9BBDE5', 'info-bg': '#233B55',
    disabled: '#8493A8',
  },
} as const

export type Token = keyof (typeof TOKENS)['light']

/** A token as CSS, for sx props: `token('border')` is `var(--border)`. */
export const token = (name: Token): string => `var(--${name})`

export const FONT = '"Segoe UI", Arial, sans-serif'
