import { describe, expect, it } from 'vitest'
import { barY, plot } from '../plot'

describe('shared plot entry point', () => {
  it('leaves no aria-label on unroled SVG groups or lines and keeps mark names', () => {
    const chart = plot({ marks: [barY([{ x: 'a', y: 1 }], { x: 'x', y: 'y' })] })
    expect(chart.querySelectorAll('g[aria-label], line[aria-label]')).toHaveLength(0)
    expect(chart.querySelectorAll('[data-mark="bar"] rect')).toHaveLength(1)
  })
})
