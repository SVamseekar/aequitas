import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { SectionItem } from '@/api/types'
import { EconomicEvidence } from '../EconomicEvidence'

const appraisal: SectionItem = {
  section_id: 'j2_bcr',
  dimension: 'economic',
  stats: { bcr: null, appraisal_years: 15, reason: 'Scheme appraisal inputs are required.' },
  chart_data: {
    type: 'horizontal_bar', title: 'Population beyond 400 m',
    data: [{ label: 'People beyond 400 m', value: 1000 }],
  },
  narrative: '',
  suppressed: false,
}

describe('Benefit-cost ratio evidence', () => {
  it('shows why BCR is unavailable and replaces a stored population chart', () => {
    render(<EconomicEvidence section={appraisal} />)
    const summary = screen.getByRole('heading', { name: 'Benefit-cost ratio' }).parentElement
    expect(summary).toHaveTextContent('Unavailable')
    expect(screen.queryByRole('heading', { name: 'Appraisal period' })).toBeNull()
    expect(screen.getByTestId('chart-honest-empty')).toHaveTextContent('Appraisal unavailable: Scheme appraisal inputs are required.')
    expect(screen.queryByText(/beyond 400 m/i)).toBeNull()
  })

  it('uses the stored reason-only exhibit for a missing time benefit', () => {
    render(<EconomicEvidence section={{
      ...appraisal, section_id: 'j1_economic_value', stats: { annual_benefit: null },
      chart_data: { type: 'kpi_tiles', empty_reason: 'Appraisal unavailable: Needs scoped passenger demand.' },
    }} />)
    expect(screen.getByTestId('chart-honest-empty')).toHaveTextContent('Appraisal unavailable: Needs scoped passenger demand.')
  })

  it('renders a sourced zero ratio', async () => {
    render(<EconomicEvidence section={{
      ...appraisal, stats: { bcr: 0, vfm_band: 'Poor' },
      chart_data: { type: 'gauge', title: 'BCR gauge', markers: [{ label: 'Central', value: 0 }],
        bands: [{ label: 'Poor', min: 0, max: 1, color_hint: 'red' }] },
    }} />)
    const summary = screen.getByRole('heading', { name: 'Benefit-cost ratio' }).parentElement
    expect(summary).toHaveTextContent('0.00')
    expect(await screen.findByRole('img', { name: 'BCR gauge' })).toBeVisible()
  })
})

it('renders unavailable carbon cards when the modelled savings are missing', () => {
  render(<EconomicEvidence section={{
    ...appraisal, section_id: 'j3_carbon',
    stats: { co2_saving_tonnes: null, co2_value_k: null, modal_shift_trips: null, carbon_price: 259.87 },
    chart_data: {},
  }} />)

  for (const label of ['Net CO₂ saved', 'Indicative carbon value']) {
    const card = screen.getByRole('heading', { name: label }).parentElement
    expect(card?.querySelector('strong')).toHaveTextContent(/^Unavailable$/)
  }
})
