import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ScenarioBuilder } from '../ScenarioBuilder'
import { SectionCard } from '../SectionCard'
import { ScenarioComparison } from '../ScenarioComparison'
import { ScenarioOverview } from '../ScenarioOverview'
const request = vi.hoisted(() => vi.fn().mockResolvedValue({ sections: [] }))
vi.mock('@/api/client', () => ({ fetchJson: request }))
vi.mock('@/components/charts/ChartRenderer', () => ({ ChartRenderer: ({ chartData }: { chartData: Record<string, unknown> }) => <pre data-testid='actual-chart'>{JSON.stringify(chartData)}</pre> }))
vi.mock('@/components/shared/SelectedRegionsMap', () => ({ default: () => <div>Selected geographic boundary</div> }))
function Location() { return <output data-testid='location'>{useLocation().search}</output> }
function renderAt(child: React.ReactNode) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={['/app/england/scenarios?region=E12000005&pack=current&view=custom']}><Routes><Route path='/app/:country/scenarios' element={<>{child}<Location /></>} /></Routes></MemoryRouter></QueryClientProvider>)
}
describe('Scenario reference and source boundaries', () => {
  it('retains shareable controls while leaving unsupported model outputs unavailable', () => {
    renderAt(<ScenarioBuilder />)
    expect(screen.getByText('Illustrative control state; model outputs require selected assumptions.')).toBeTruthy()
    expect(screen.queryByText('BCR')).toBeNull()
    fireEvent.change(screen.getByRole('slider', { name: 'Frequency uplift' }), { target: { value: '25' } })
    expect(screen.getByTestId('location').textContent).toContain('freq_pct=25')
    expect(screen.getByTestId('location').textContent).toContain('region=E12000005')
    expect(screen.getAllByText('—')).toHaveLength(3)
  })
  it('does not insert a synthetic scenario or per-beneficiary value into stored comparison rows', () => {
    const rows = [{ Scenario: 'Frequency restoration', 'Population affected': 5689818 }, { Scenario: 'Evening', 'Population affected': 8392662 }, { Scenario: 'Rural DRT', 'Population affected': 5243877 }, { Scenario: 'Combined', 'Population affected': 760008 }]
    renderAt(<SectionCard featured section={{ section_id: 'ps5_scenario_comparison', dimension: 'scenarios', suppressed: false, stats: {}, narrative: 'Stored indicative target populations, not new access gains.', chart_data: { type: 'table', data: rows } }} />)
    const payload = JSON.parse(screen.getByTestId('actual-chart').textContent!)
    expect(payload.data).toHaveLength(4)
    expect(JSON.stringify(payload)).not.toContain('Cost/beneficiary')
    expect(JSON.stringify(payload)).not.toContain('My Custom Scenario')
  })
  it('reads country-specific stored comparison rows without supplying England costs', () => {
    const rows = [{ id: 'ps1', title: 'Restore TFI frequency', people: 2538351 }, { id: 'ps2', title: 'Evening TFI', people: 2433930 }, { id: 'ps3', title: 'Rural RTP', people: 1473648 }, { id: 'ps4', title: 'Combined Connecting Ireland', people: 2314347 }]
    renderAt(<ScenarioComparison country='ireland' section={{ section_id: 'ps5_scenario_comparison', dimension: 'scenarios', suppressed: false, stats: { rows }, chart_data: {}, narrative: '' }} />)
    expect(screen.getByRole('table', { name: 'Stored scenario comparison' })).toHaveTextContent('Restore TFI frequency')
    expect(screen.getByRole('table', { name: 'Stored scenario comparison' })).toHaveTextContent('2,538,351')
    expect(screen.getByRole('table', { name: 'Stored scenario comparison' })).toHaveTextContent('Unavailable')
    expect(screen.getAllByText('No stored values for this measure.')).toHaveLength(2)
  })
  it('gives annual costs a common axis only when their comparability, price years and opening years agree', () => {
    const first = { id: 'ps1', name: 'Restore NAP frequency', population: 820, cost_m: 1.5, price_year: 2022, opening_year: 2027 }
    const second = { ...first, id: 'ps2', name: 'Evening service', cost_m: 0.2 }
    const section = { section_id: 'ps5_scenario_comparison', dimension: 'scenarios', suppressed: false, chart_data: {}, narrative: '' }
    const comparison = (row: typeof second & { comparable?: boolean; reason?: string }) =>
      <ScenarioComparison country="france" section={{ ...section, stats: { rows: [first, row] } }} />
    const common = renderAt(comparison(second))
    const table = screen.getByRole('table', { name: 'Stored scenario comparison' })
    expect(within(table).getByRole('columnheader', { name: 'Price year' })).toBeInTheDocument()
    expect(within(table).getAllByRole('cell', { name: '2022' })).toHaveLength(2)
    expect(screen.getByRole('img', { name: 'Scenario cost comparison' })).toHaveTextContent('2022 prices')
    common.unmount()

    for (const [row, reason] of [
      [{ ...second, comparable: false, reason: 'The contract excludes transfer estimates.' }, /The contract excludes transfer estimates/],
      [{ ...second, price_year: 2025 }, /different price years/i],
      [{ ...second, opening_year: 2030 }, /different opening years/i],
    ] as const) {
      const view = renderAt(comparison(row))
      expect.soft(screen.queryByRole('img', { name: 'Scenario cost comparison' })).not.toBeInTheDocument()
      expect.soft(screen.queryAllByText(reason).length).toBeGreaterThan(0)
      expect(within(screen.getByRole('table', { name: 'Stored scenario comparison' })).getByRole('row', { name: /Evening service/ }))
        .toHaveTextContent('200,000 EUR/year')
      view.unmount()
    }
  })
  it('renders stored target population and unavailable estimates without unsupported narrative claims', () => {
    renderAt(<ScenarioOverview section={{ section_id: 'ps4_franchise', dimension: 'scenarios', suppressed: false,
      stats: { scenario: { name: 'Bus Services Act — franchise top-5 LADs', scope: '5 LADs (highest readiness scores)', population_affected: 760008, estimated_annual_cost_m: null, co2_saving_t_yr: null } },
      chart_data: {}, narrative: 'The recommended priority has the highest BCR.' }} />)
    expect(screen.getAllByText('760,008 people').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(2)
    expect(screen.getByText(/people meeting the stored targeting criterion/)).toBeInTheDocument()
    expect(screen.queryByText(/recommended priority/)).toBeNull()
    expect(screen.getByRole('link', { name: 'Open in network Studio' }).getAttribute('href')).toContain('region=E12000005')
    expect(screen.getByRole('link', { name: 'Open in network Studio' }).getAttribute('href')).toContain('pack=current')
  })
  it('exposes conflicting stored scenario populations without silently replacing either observation', () => {
    const source = { section_id: 'ps1_freq_restoration', dimension: 'scenarios', suppressed: false, stats: { scenario: { population_affected: 28704121.48854992 } }, chart_data: {}, narrative: '' }
    renderAt(<ScenarioComparison country='france' sources={[source]} section={{ ...source, section_id: 'ps5_scenario_comparison', stats: { rows: [{ id: 'ps1', title: 'Restore NAP weekday frequency', people: 0 }] } }} />)
    expect(screen.getByRole('alert')).toHaveTextContent('comparison stores 0 people')
    expect(screen.getByRole('alert')).toHaveTextContent('28,704,121.5')
    expect(within(screen.getByRole('table', { name: 'Stored scenario comparison' })).getByText('Conflicting target population records.')).toBeInTheDocument()
    expect(screen.queryByRole('img', { name: 'Scenario population comparison' })).not.toBeInTheDocument()
  })
})
