import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { SectionItem } from '@/api/types'
import { sectionPresentation } from '@/lib/sectionPresentation'
import ScatterRegressionChart from '../ScatterRegressionChart'

const section: SectionItem = {
  section_id: 'd1_coverage_deprivation', dimension: 'correlations', narrative: '', suppressed: false,
  stats: { r: 0.3, strength: 'weak', unavailable: { p_value: 'The pack did not supply a probability.' } },
  chart_data: { type: 'scatter_regression', data: [{ x: 1, y: 2, id: 'observed' }] },
}

describe.each(['england', 'ireland', 'netherlands', 'france'])('%s prepared scatter significance', country => {
  it.each([undefined, null])('uses the stored chart probability when the summary has %s', pValue => {
    const { chartData } = sectionPresentation({
      ...section,
      stats: { ...section.stats, ...(pValue === null ? { p_value: null } : {}) },
      chart_data: { ...section.chart_data, p_value: 0.02 },
    }, country)
    render(<ScatterRegressionChart chartData={chartData} />)
    expect(screen.getByRole('img')).toHaveTextContent(country === 'netherlands' ? 'p = 0.020' : 'p = 0.0200')
    expect(screen.queryByText('The pack did not supply a probability.')).not.toBeInTheDocument()
  })

  it('gives an observed summary probability precedence over the stored chart value', () => {
    const { chartData } = sectionPresentation({
      ...section, stats: { ...section.stats, p_value: 0 },
      chart_data: { ...section.chart_data, p_value: 0.02 },
    }, country)
    expect(chartData.p_value).toBe(0)
  })

  it('shows the field reason when neither source has a probability', () => {
    const { chartData } = sectionPresentation(section, country)
    render(<ScatterRegressionChart chartData={chartData} />)
    expect(screen.getByText('The pack did not supply a probability.').closest('[data-field-state]'))
      .toHaveAttribute('data-field-state', 'null')
  })

  it('reports very small probabilities at the shared threshold', () => {
    render(<ScatterRegressionChart chartData={{ ...section.chart_data, r: 0.3, p_value: 0.00006, pearson_country: country }} />)
    expect(screen.getByRole('img')).toHaveTextContent('p < 0.0001')
  })
})

describe('ScatterRegressionChart source precision', () => {
  it('compares a p-value with the threshold after rounding', () => {
    render(<ScatterRegressionChart chartData={{ r: 0.29996, p_value: 0.00096, pearson_country: 'netherlands',
      data: [{ x: 1, y: 2, id: 'observed' }] }} />)
    expect(screen.getByRole('img')).toHaveTextContent('r = 0.300, p = 0.001')
  })
  it('retains coefficient precision and omits missing regression coefficients', () => {
    render(<ScatterRegressionChart chartData={{ r: -0.3127, p_value: 0, pearson_country: 'ireland',
      regression_line: { slope: null, intercept: null },
      data: [{ id: 'Observed', x: 10, y: 2 }, { id: 'Observed zero', x: 20, y: 0 }, { id: 'Missing', x: null, y: null }],
    }} />)
    const plot = screen.getByRole('img')
    expect(plot).toHaveTextContent('r = -0.3127')
    expect(plot).toHaveTextContent('p < 0.0001')
    expect(plot.querySelectorAll('[aria-label="dot"] circle')).toHaveLength(2)
    expect(plot.querySelectorAll('[aria-label="line"] path')).toHaveLength(0)
  })
  it('reports unavailable rather than drawing an empty relationship plot', () => {
    render(<ScatterRegressionChart chartData={{ data: [{ x: null, y: null }] }} />)
    expect(screen.getByText('No paired observations available for this plot.')).toBeInTheDocument()
  })
})
