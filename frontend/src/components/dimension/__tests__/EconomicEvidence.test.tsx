import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { SectionItem } from '@/api/types'
import { EconomicEvidence } from '../EconomicEvidence'
import { BusAppraisal } from '../BusAppraisal'

const useSections = vi.hoisted(() => vi.fn())
vi.mock('@/api/hooks', () => ({ useSections }))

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
  it('does not infer a public-expenditure denominator from a missing field', () => {
    render(<EconomicEvidence section={{
      ...appraisal, fields: {
        '/currency': { state: 'value', value: 'GBP' },
        '/pv_net_public_expenditure': { state: 'null', value: null, reason: 'This basis is unavailable.' },
      },
    }} />)
    expect(screen.getByText('This basis is unavailable.')).toBeVisible()
    expect(screen.queryByText(/positive discounted net public expenditure/i)).not.toBeInTheDocument()
  })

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
    fireEvent.click(screen.getByText('View data table'))
    expect(await screen.findByRole('table', { name: 'BCR gauge' })).toHaveTextContent('Central')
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
    expect(card?.querySelector('[data-field-state]')).toHaveTextContent(/^Unavailable ·/)
  }
})

const countries = [
  ['england', 'GBP'], ['netherlands', 'EUR'], ['ireland', 'EUR'], ['france', 'EUR'],
] as const

describe.each(countries)('%s generated economy evidence', (country, currency) => {
  const exhibit = (short: string, id: string, fields: NonNullable<SectionItem['fields']>): SectionItem => ({
    ...appraisal, section_id: id, stats: {}, chart_data: {},
    scheme_screen: {
      section_id: short, exhibit_id: id, fields, row_exhibits: {},
      scope: { country, region: 'selected-region', urban_rural: 'rural', pack: 'historical', mode: 'bus' },
    },
  })

  it('keeps zero, partial coverage, missing inputs and price years separate for j1', () => {
    render(<EconomicEvidence section={exhibit('j1', 'j1_economic_value', {
      '/unit': { state: 'value', value: `${currency}/year` },
      '/value': { state: 'null', value: null, reason: 'Unavailable full-scope demand.' },
      '/covered_annual_time_benefit_eur': { state: 'partial', value: 0, low: null, high: null, reason: 'Only calibrated areas covered.' },
      '/schedule_wait_iris': { state: 'value', value: 0 },
      '/time_method/source_title': { state: 'value', value: 'Scheduled intervals' },
      '/time_method/url': { state: 'value', value: 'https://example.org/time-method' },
      '/time_method/value/high_frequency_max_min': { state: 'value', value: 10 },
      '/opening_year': { state: 'value', value: 2030 },
      '/price_year': { state: 'value', value: 2025 },
    })} />)
    expect(screen.getByText('Unavailable full-scope demand.')).toBeVisible()
    expect(screen.getByText('Only calibrated areas covered.')).toBeVisible()
    expect(screen.getByText('0.00 EUR/year')).toBeVisible()
    expect(screen.getByRole('link', { name: 'Scheduled intervals' })).toBeVisible()
    expect(screen.getByText('High frequency max min')).toBeVisible()
    expect(screen.getByText('2030')).toBeVisible()
    expect(screen.getByText('Price year')).toBeVisible()
  })

  it('keeps the reviewed j2 endpoints, study and cost basis when the central ratio is null', () => {
    render(<EconomicEvidence section={exhibit('j2', 'j2_bcr', {
      '/value': { state: 'null', value: null, reason: 'No central ratio supplied.' },
      '/bcr': { state: 'range', low: 0, high: 1.53 },
      '/pv_net_public_expenditure': { state: 'value', value: 9500 },
      '/price_year': { state: 'value', value: 2025 },
      '/appraisal_source': { state: 'value', value: 'https://example.org/reviewed-study' },
      '/unstored_sources/0/parameter': { state: 'value', value: 'carbon_growth' },
      '/unstored_sources/0/status': { state: 'value', value: 'Cited but not stored' },
    })} />)
    expect(screen.getByText('0.00–1.53')).toBeVisible()
    expect(screen.getByText('No central ratio supplied.')).toBeVisible()
    expect(screen.getByText(/positive discounted net public expenditure/i)).toBeVisible()
    expect(screen.getByRole('link', { name: 'Appraisal study' })).toHaveAttribute('href', 'https://example.org/reviewed-study')
    expect(screen.getByText('Cited but not stored')).toBeVisible()
  })

  it('keeps the j3 physical result and range beside independent monetary reasons and model sources', () => {
    render(<EconomicEvidence section={exhibit('j3', 'j3_carbon', {
      '/value': { state: 'value', value: 0 },
      '/net_tonnes_saved': { state: 'range', low: -2, high: 3 },
      '/annual_carbon_benefit_eur': { state: 'null', value: null, reason: 'Missing valuation source.' },
      '/avoided_car_km': { state: 'partial', value: null, low: null, high: 50, reason: 'Lower endpoint unavailable.' },
      '/hypothetical_modal_transfer_percent': { state: 'range', low: 2.4, high: 3.8 },
      '/hypothetical_modal_transfer_note': { state: 'value', value: 'The TCSP 393 study does not identify the originating mode.' },
      '/unit': { state: 'value', value: 'tCO2e/year' },
      '/ademe_snapshot/file': { state: 'value', value: 'ademe.csv' },
      '/incremental_bus_factor/value': { state: 'value', value: 1.2 },
      '/incremental_bus_factor/unit': { state: 'value', value: 'kgCO₂e/vehicle-km' },
      '/aom_outturn/0/aom_id': { state: 'value', value: '0123' },
      '/aom_outturn/0/year': { state: 'value', value: 2023 },
      '/aom_outturn/0/scope': { state: 'value', value: 'Commercial bus' },
      '/aom_outturn/0/source_file': { state: 'value', value: 'outturn.csv' },
      '/aom_outturn/0/page': { state: 'value', value: 'p. 9' },
      '/aom_outturn/0/includes_deadhead': { state: 'value', value: false },
      '/aom_outturn/0/calibration_reason': { state: 'value', value: 'Outturn scope inconsistent.' },
    })} />)
    expect(screen.getByText('0.0 tCO₂e/year')).toBeVisible()
    expect(screen.getByText('-2.0–3.0 tCO₂e/year')).toBeVisible()
    expect(screen.getByText('Missing valuation source.')).toBeVisible()
    expect(screen.getByText('Lower endpoint unavailable.')).toBeVisible()
    const context = screen.getByRole('complementary')
    expect(context).not.toHaveTextContent('Hypothetical modal transfer')
    expect(context).not.toHaveTextContent('2.4–3.8')
    expect(context).not.toHaveTextContent('TCSP 393')
    expect(screen.getByText('ademe.csv')).toBeVisible()
    expect(screen.getByText('1.2 kgCO₂e/vehicle-km')).toBeVisible()
    const provenance = screen.getByRole('table', { name: 'AOM outturn provenance' })
    for (const text of ['0123', 'Commercial bus', 'outturn.csv', 'p. 9', 'No', 'Outturn scope inconsistent.']) {
      expect(provenance).toHaveTextContent(text)
    }
  })
})

const nationalMethods = [
  ['england', 'England'], ['netherlands', 'Netherlands'], ['ireland', 'Ireland'], ['france', 'France'],
] as const

it.each(nationalMethods)('reports loading, error and range-only national appraisal for %s', (country, name) => {
  const priority: SectionItem = { ...appraisal, section_id: 'j4_investment_priority', stats: {}, chart_data: {} }
  const idle = { isPending: false, isError: false }
  const setQuery = (result: object) => useSections.mockImplementation(
    (_dimension, _region, _area, currentCountry) => currentCountry === country ? result : idle,
  )
  setQuery({ ...idle, isPending: true })
  const view = render(<EconomicEvidence section={priority} />)
  const row = () => within(screen.getByRole('rowheader', { name }).closest('tr')!)
  expect(row().getByRole('status')).toHaveTextContent('Loading evidence')
  setQuery({ ...idle, isError: true })
  view.rerender(<EconomicEvidence section={priority} />)
  expect(row().getByRole('alert')).toHaveTextContent('Could not load the national appraisal')
  setQuery({ ...idle, data: { sections: [{ ...appraisal, fields: {
    '/bcr': { state: 'null', value: null, reason: 'Central appraisal unavailable.' },
    '/bcr_range': { state: 'range', low: 1, high: 1.9 },
  } }] } })
  view.rerender(<EconomicEvidence section={priority} />)
  expect(row().getByText('1.00–1.90')).toBeVisible()
  expect(row().getByText('Central appraisal unavailable.')).toBeVisible()
  expect(useSections).toHaveBeenCalledWith('economic', 'all', 'all', country, '', 'bus')
})

it('shows a study, vintage, qualification and mixed opening-year flows without sensitivity cases', () => {
  render(<BusAppraisal appraisal={{ kind: 'reviewed', fields: {
    '/scheme_evidence/source_title': { state: 'value', value: 'Regional study' },
    '/scheme_evidence/url': { state: 'value', value: 'https://example.org/appraisal' },
    '/scheme_evidence/table_page': { state: 'value', value: 'Table 7' },
    '/scheme_evidence/source_price_year': { state: 'value', value: 2019 },
    '/price_year': { state: 'value', value: 2025 },
    '/opening_year': { state: 'value', value: 2030 },
    '/currency': { state: 'value', value: 'EUR' },
    '/additional_trips': { state: 'value', value: 0 },
    '/operating_cost': { state: 'null', value: null, reason: 'Schedules do not identify operating cost.' },
    '/qualifications/0': { state: 'value', value: 'Applies to the scoped service only.' },
  } }} />)
  expect(screen.getByRole('link', { name: 'Regional study' })).toBeVisible()
  expect(screen.getByText('Source price year')).toBeVisible()
  expect(screen.getByText('Price year')).toBeVisible()
  expect(screen.getByText('Applies to the scoped service only.')).toBeVisible()
  const flows = within(screen.getByRole('table', { name: 'Opening-year appraisal' }))
  expect(flows.getByText('0.00 journeys/year')).toBeVisible()
  expect(flows.getByText('Schedules do not identify operating cost.')).toBeVisible()
  expect(screen.queryByRole('table', { name: 'Appraisal sensitivity' })).not.toBeInTheDocument()
})
