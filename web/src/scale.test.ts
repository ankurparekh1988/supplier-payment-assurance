/// <reference types="node" />
// The fixed visual specification (SPA-11 §16.2) allows only its type sizes and its
// 4/8/12/16/24/32px spacing steps; this keeps one-off values from creeping in.
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from 'vitest'

const ROOT = fileURLToPath(new URL('.', import.meta.url))
const TYPE_SIZES = new Set([12, 14, 16, 18, 20, 28])
// Theme spacing is 8px a unit, so these are 4, 8, 12, 16, 24 and 32px.
const SPACING_UNITS = new Set([0, 0.5, 1, 1.5, 2, 3, 4])

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name)
    if (statSync(path).isDirectory()) return sources(path)
    return /\.(tsx|css)$/.test(name) && !/\.test\./.test(name) ? [path] : []
  })
}

const files = sources(ROOT).map((path) => ({ path: path.slice(ROOT.length), text: readFileSync(path, 'utf-8') }))

test('every font size is on the fixed type scale', () => {
  const off = files.flatMap(({ path, text }) =>
    [...text.matchAll(/font-?size:\s*'?(\d+)px/gi)].filter((m) => !TYPE_SIZES.has(Number(m[1]))).map((m) => `${path}: ${m[0]}`),
  )
  expect(off).toEqual([])
})

test('every theme spacing value is a step of the fixed scale', () => {
  const off = files.flatMap(({ path, text }) =>
    [...text.matchAll(/\b(?:p|px|py|pt|pb|pl|pr|m|mx|my|mt|mb|ml|mr|gap):\s*(-?\d+(?:\.\d+)?)\b/g)]
      .filter((m) => !SPACING_UNITS.has(Math.abs(Number(m[1]))))
      .map((m) => `${path}: ${m[0]}`),
  )
  expect(off).toEqual([])
})
