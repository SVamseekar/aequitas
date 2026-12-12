import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { SectionScope } from '@/api/types'
import { AccessSupportingEvidence } from './AccessSupportingEvidence'

const countries: SectionScope['country'][] = ['england', 'netherlands', 'ireland', 'france']

describe.each(countries)('%s investment gap', country => {
  it('renders target, population, range and partial priced coverage with a table for the chart', async () => {
    render(<AccessSupportingEvidence section={{
      section_id: 'a7_investment_gap', dimension: 'access', stats: {}, narrative: '', suppressed: false,
      fields: {
        '/people_gap': { state: 'value', value: 0 },
        '/people_gap_label': { state: 'value', value: 'Residents in areas below target' },
        '/total_annual_cost_m': { state: 'null', value: null, reason: 'Annual service calendar unavailable.' },
      },
      chart_data: { type: 'horizontal_bar', title: 'Regional service gap', data: [{ label: 'Region A', value: 0 }] },
      scheme_screen: {
        section_id: 'a7', exhibit_id: 'a7_investment_gap', row_exhibits: {},
        scope: { country, region: 'region-a', urban_rural: 'rural', pack: 'historical', mode: 'bus' },
        fields: {
          '/unit': { state: 'value', value: 'EUR per reference weekday' },
          '/target_trips_per_capita': { state: 'value', value: 0.125 },
          '/target_method': { state: 'value', value: 'Population-weighted national median' },
          '/opex_eur': { state: 'range', low: 0, high: 250 },
          '/covered_opex_eur': { state: 'partial', value: null, low: 0, high: null, reason: 'Priced patterns only.' },
          '/missing_route_length_iris_count': { state: 'value', value: 2 },
        },
      },
    }} />)
    expect(screen.getByText('0.125 trips per capita')).toBeVisible()
    expect(screen.getByText('Population-weighted national median')).toBeVisible()
    expect(screen.getByText('Residents in areas below target')).toBeVisible()
    expect(screen.getByText('0 people')).toBeVisible()
    expect(screen.getByText('0.00–250.00 EUR per reference weekday')).toBeVisible()
    expect(screen.getByText('Priced patterns only.')).toBeVisible()
    expect(screen.getByText('Annual service calendar unavailable.')).toBeVisible()
    await act(async () => {
      const disclosure = screen.getByText('View data table').closest('details')!
      disclosure.open = true
      fireEvent(disclosure, new Event('toggle'))
    })
    expect(within(screen.getByRole('table', { name: 'Regional service gap' })).getByText('Region A')).toBeVisible()
  })
})

it('keeps the legacy stop coverage gap separate from unavailable annual cost', () => {
  render(<AccessSupportingEvidence section={{
    section_id: 'a7_investment_gap', dimension: 'access', narrative: '', suppressed: false, chart_data: {},
    stats: { national_pct_covered: 90, local_pct_covered: 89, people_gap: 100, note: 'No cited operating cost for this scope.' },
  }} />)
  expect(screen.getByRole('heading', { name: 'Gap to national stop coverage' })).toBeVisible()
  expect(screen.getByText('100 people')).toBeVisible()
  expect(screen.getByText('Indicative annual cost')).toBeVisible()
  expect(screen.getByText('No cited operating cost for this scope.')).toBeVisible()
})

it.each([
  ['Gap to national median weekday service', 'Gap to national median weekday service'],
  [undefined, 'Gap to the service target'],
  ['', 'Gap to the service target'],
])('heads the service gap with stats.title %j', (title, heading) => {
  render(<AccessSupportingEvidence section={{
    section_id: 'a7_investment_gap', dimension: 'access', narrative: '', suppressed: false,
    chart_data: {}, stats: { title, target: 0.15 },
  }} />)
  expect(screen.getByRole('heading', { level: 2, name: heading })).toBeVisible()
})

it('keeps the stored trip shortfall unit and missing-cost reason for current England a7', () => {
  render(<AccessSupportingEvidence section={{
    section_id: 'a7_investment_gap', dimension: 'access', narrative: '', suppressed: false,
    chart_data: { type: 'table', title: 'Gap to target', x_label: 'Trip shortfall (trips)', data: [{ label: 'Region A', value: 1 }] },
    stats: { target: 0.15, total_annual_cost_m: null },
    fields: { '/total_annual_cost_m': { state: 'null', value: null, reason: 'No sourced unit cost.' } },
  }} />)
  expect(screen.getByText('No sourced unit cost.')).toBeVisible()
  expect(screen.queryByText(/£500|proxy cost/i)).not.toBeInTheDocument()
})
