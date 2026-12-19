// Shared Observable Plot entry point: every chart imports Plot from here.
import { plot as observablePlot, type PlotOptions } from '@observablehq/plot'

export * from '@observablehq/plot'

// Plot labels mark groups with aria-label, which ARIA prohibits on unroled SVG elements.
// Keep the mark name as data-mark; the chart wrapper's role="img" carries the accessible name.
function unlabelMarks(root: Element) {
  root.querySelectorAll('g[aria-label], line[aria-label]').forEach(node => {
    node.setAttribute('data-mark', node.getAttribute('aria-label') ?? '')
    node.removeAttribute('aria-label')
  })
}

export function plot(options: PlotOptions) {
  const chart = observablePlot(options)
  unlabelMarks(chart)
  // Pointer tips redraw their group and then fire "input".
  chart.addEventListener('input', () => unlabelMarks(chart))
  return chart
}
