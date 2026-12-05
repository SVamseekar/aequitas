import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { describe, expect, it, vi, afterEach } from 'vitest'
import type { SectionItem, SectionScope } from '@/api/types'
import { DimensionPage } from '../DimensionPage'

const { useSections } = vi.hoisted(() => ({ useSections: vi.fn() }))
vi.mock('@/api/hooks', async () => ({
  ...await vi.importActual<typeof import('@/api/hooks')>('@/api/hooks'),
  useSections,
}))
vi.mock('../EquityEvidence', () => ({ EquityEvidence: ({ section }: { section: { section_id: string } }) => <div data-testid='selected-exhibit'>{section.section_id}</div> }))
vi.mock('../SectionCard', () => ({ SectionCard: ({ section }: { section: { section_id: string } }) => <div data-testid='selected-exhibit'>{section.section_id}</div> }))
afterEach(() => vi.unstubAllGlobals())

const equitySections: SectionItem[] = [
  { section_id: 'f1_gini', dimension: 'equity', stats: { gini: 0.5741 }, chart_data: {}, narrative: 'Distribution evidence', suppressed: false },
  { section_id: 'f2_disparity_ratio', dimension: 'equity', stats: { ratio: 0.45 }, chart_data: {}, narrative: 'Deprivation evidence', suppressed: false },
]

function renderAt(route: string, sections = equitySections) {
  useSections.mockReturnValue({ isLoading: false, error: null, data: { sections } })
  return render(<MemoryRouter initialEntries={[route]}><Routes><Route path='/app/:country/:dimensionSlug' element={<DimensionPage />} /></Routes></MemoryRouter>)
}

describe('focused analytical views and export scope', () => {
  it('renders only the chosen actual exhibit and lets the analyst change views', () => {
    renderAt('/app/england/equity?view=f2_disparity_ratio&region=E12000002')
    expect(screen.getByTestId('selected-exhibit').textContent).toBe('f2_disparity_ratio')
    fireEvent.click(screen.getByRole('link', { name: 'Distribution' }))
    expect(screen.getByTestId('selected-exhibit').textContent).toBe('f1_gini')
    expect(screen.getByRole('link', { name: 'Distribution' }).getAttribute('href')).toContain('region=E12000002')
  })
  it('reports an unavailable extended exhibit without substituting another chart', () => {
    renderAt('/app/ireland/equity?view=f6_equitable_regions')
    expect(screen.queryByTestId('selected-exhibit')).toBeNull()
    expect(screen.getByText(/This exhibit is unavailable/)).toBeTruthy()
  })
  it('prevents an England-only PDF endpoint from exporting a different country', () => {
    renderAt('/app/france/equity')
    expect(screen.getByRole('button', { name: 'Export PDF' }).hasAttribute('disabled')).toBe(true)
  })
  it('prevents a current-warehouse PDF endpoint from silently exporting another date', () => {
    renderAt('/app/england/equity?pack=2026-09-25')
    expect(screen.getByRole('button', { name: 'Export PDF' }).hasAttribute('disabled')).toBe(true)
  })
  it('makes an unauthorized export failure visible to the user', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 401 }))
    renderAt('/app/england/equity')
    fireEvent.click(screen.getByRole('button', { name: 'Export PDF' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Export failed (401)')
  })
})

it('resolves a short exhibit alias and retains a historic regional URL', () => {
  renderAt('/app/france/equity?exhibit=f2&region=corse&urban_rural=rural&as_of=2026-09-25&mode=all')
  expect(screen.getByTestId('selected-exhibit')).toHaveTextContent('f2_disparity_ratio')
  const link = screen.getByRole('link', { name: 'Deprivation' })
  expect(link).toHaveAttribute('aria-current', 'page')
  const href = link.getAttribute('href') ?? ''
  for (const filter of ['region=corse', 'urban_rural=rural', 'as_of=2026-09-25', 'mode=all']) expect(href).toContain(filter)
})

it('does not replace a requested exhibit missing from the pack with the default', () => {
  renderAt('/app/france/equity?exhibit=f5&region=corse')
  expect(screen.queryByTestId('selected-exhibit')).toBeNull()
  expect(screen.getByText(/This exhibit is unavailable/)).toBeVisible()
})

const economyCountries: SectionScope['country'][] = ['france', 'netherlands', 'ireland']

describe.each(economyCountries)('%s economy exhibits', country => {
  const scope: SectionScope = { country, region: 'all', urban_rural: 'rural', pack: '2026-09-25', mode: 'bus' }

  it('routes A7 to investment gap evidence with a target, range and missing annual cost reason', () => {
    renderAt(`/app/${country}/access?exhibit=a7&urban_rural=rural&as_of=2026-09-25`, [{
      section_id: 'a7_investment_gap', dimension: 'accessibility', stats: {}, chart_data: {}, narrative: '', suppressed: false,
      fields: {
        '/total_annual_cost_m': { state: 'null', value: null, reason: 'Annual service calendar unavailable.' },
      },
      scheme_screen: {
        section_id: 'a7', exhibit_id: 'a7_investment_gap', scope, row_exhibits: {},
        fields: {
          '/target_trips_per_capita': { state: 'value', value: 0.125 },
          '/unit': { state: 'value', value: 'EUR per reference weekday' },
          '/opex_eur': { state: 'range', low: 0, high: 250 },
        },
      },
    }])

    expect(screen.getByRole('heading', { name: 'Gap to the service target' })).toBeVisible()
    expect(screen.getByText('0.125 trips per capita')).toBeVisible()
    expect(screen.getByText('0.00–250.00 EUR per reference weekday')).toBeVisible()
    expect(screen.getByText('Annual service calendar unavailable.')).toBeVisible()
  })

  it('routes J3 to carbon evidence with a physical value, range and missing valuation reason', () => {
    renderAt(`/app/${country}/economy?view=j3_carbon&urban_rural=rural&as_of=2026-09-25`, [{
      section_id: 'j3_carbon', dimension: 'economic', stats: {}, chart_data: {}, narrative: '', suppressed: false,
      scheme_screen: {
        section_id: 'j3', exhibit_id: 'j3_carbon', scope, row_exhibits: {},
        fields: {
          '/value': { state: 'value', value: 0 },
          '/unit': { state: 'value', value: 'tCO2e/year' },
          '/net_tonnes_saved': { state: 'range', low: -2, high: 3 },
          '/annual_carbon_benefit_eur': { state: 'null', value: null, reason: 'Missing valuation source.' },
        },
      },
    }])

    expect(screen.getByRole('heading', { name: 'Carbon inputs and valuation' })).toBeVisible()
    expect(screen.getByText('0.0 tCO₂e/year')).toBeVisible()
    expect(screen.getByText('-2.0–3.0 tCO₂e/year')).toBeVisible()
    expect(screen.getByText('Missing valuation source.')).toBeVisible()
  })
})
