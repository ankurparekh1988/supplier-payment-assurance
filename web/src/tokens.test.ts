/// <reference types="node" />
// Vitest turns CSS imports into nothing, so the stylesheet is read as a file.
import { readFileSync } from 'node:fs'
import { expect, test } from 'vitest'
import { TOKENS } from './tokens'

const css = readFileSync(new URL('./styles.css', import.meta.url), 'utf-8')

/** The custom properties declared in one block of styles.css. */
function declared(block: string): Record<string, string> {
  return Object.fromEntries([...block.matchAll(/--([a-z-]+):\s*(#[0-9A-Fa-f]{6});/g)].map((m) => [m[1], m[2].toUpperCase()]))
}

test('styles.css declares exactly the 24 light tokens, with the theme values', () => {
  const light = css.slice(css.indexOf(':root {'), css.indexOf('}', css.indexOf(':root {')))
  expect(declared(light)).toEqual(TOKENS.light)
  expect(Object.keys(TOKENS.light)).toHaveLength(24)
})

test('the light shell is the white header of §16.2 (2026-12-15), the dark shell unchanged', () => {
  expect([TOKENS.light.shell, TOKENS.light['shell-text'], TOKENS.light['shell-muted']]).toEqual(['#FFFFFF', '#1B2A41', '#47566B'])
  expect([TOKENS.dark.shell, TOKENS.dark['shell-text'], TOKENS.dark['shell-muted']]).toEqual(['#1B2A41', '#FFFFFF', '#B6C2D3'])
})

test('and the 24 dark tokens', () => {
  const start = css.indexOf('@media (prefers-color-scheme: dark)')
  const dark = css.slice(start, css.indexOf('}\n}', start))
  expect(declared(dark)).toEqual(TOKENS.dark)
})
