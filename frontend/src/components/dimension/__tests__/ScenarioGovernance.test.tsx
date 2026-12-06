import type { ReactNode } from 'react'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import type { FieldState, SchemeScreen, SectionItem, SectionScope } from '@/api/types'
import { PolicyEvidence } from '../PolicyEvidence'
import { ScenarioComparison } from '../ScenarioComparison'
import { ScenarioModel } from '../ScenarioModel'
import { ScenarioOverview } from '../ScenarioOverview'

vi.mock('@/components/shared/SelectedRegionsMap', () => ({ default: () => <div>Selected boundary</div> }))

const value = (value: number | string | boolean): FieldState => ({ state: 'value', value })
const range = (low: number, high: number): FieldState => ({ state: 'range', low, high })
const missing = (reason: string): FieldState => ({ state: 'null', value: null, reason })
const partial = (low: number, reason: string): FieldState => ({ state: 'partial', value: null, low, high: null, reason })
const exhibit = (section_id: string, overrides: Partial<SectionItem> = {}): SectionItem => ({
  section_id, dimension: 'scenarios', stats: {}, chart_data: {}, narrative: '', suppressed: false, ...overrides,
})
const countries = [
  { country: 'england', region: 'E12000005', currency: 'GBP', area: 'LSOAs' },
  { country: 'netherlands', region: 'UT', currency: 'EUR', area: 'Buurt areas' },
  { country: 'ireland', region: 'dublin', currency: 'EUR', area: 'Small Areas' },
  { country: 'france', region: 'corse', currency: 'EUR', area: 'IRIS' },
] as const
type Fixture = typeof countries[number]
function renderAt(fixture: Fixture, child: ReactNode) {
  return render(<MemoryRouter initialEntries={[
    `/app/${fixture.country}/scenarios?region=${fixture.region}&urban_rural=rural&as_of=2026-09-25&mode=all&view=ps2`,
  ]}><Routes><Route path="/app/:country/scenarios" element={child} /></Routes></MemoryRouter>)
}
function scheme(fixture: Fixture, section_id: string, exhibit_id: string, fields: SchemeScreen['fields'],
  row_exhibits: SchemeScreen['row_exhibits'] = {}): SchemeScreen {
  const scope: SectionScope = { country: fixture.country, region: fixture.region, urban_rural: 'rural', pack: '2026-09-25', mode: 'all' }
  return { section_id, exhibit_id, fields, scope, row_exhibits }
}

describe.each(countries)('$country typed scenario and governance evidence', fixture => {
  it('renders all four field states and retains the selected Studio scope', () => {
    const section = exhibit('ps2_evening_extension', {
      stats: { scenario: { population_affected: 99, bcr: 88 } },
      fields: {
        '/scenario/population_affected': value(0),
        '/scenario/bcr': missing('No scoped benefit forecast.'),
        '/scenario/annual_time_benefit': missing('No observed evening demand.'),
        '/scenario/estimated_annual_cost_m': missing('No central estimate for this cohort.'),
      },
      scheme_screen: scheme(fixture, 'ps2', 'ps2_evening_extension', {
        '/unit': value(`${fixture.currency}/year`), '/opex_eur': range(120, 300),
        '/added_vehicle_km': partial(40, 'Return mileage is missing.'),
        '/scoped_iris': value(5), '/opening_year': value(2027),
        '/aom_outturn/0/aom_id': value('Authority 1'),
        '/aom_outturn/0/year': value(2024),
        '/aom_outturn/0/includes_deadhead': value(false),
        '/aom_outturn/0/source_file': value('outturn.csv'),
      }),
    })
    renderAt(fixture, <ScenarioOverview section={section} />)
    expect(screen.getByText('0 people')).toBeInTheDocument()
    expect(screen.getByText(`120–300 ${fixture.currency}/year`)).toBeInTheDocument()
    expect(screen.getByText('Return mileage is missing.')).toBeInTheDocument()
    expect(screen.getByText('No scoped benefit forecast.')).toBeInTheDocument()
    expect(screen.getByText('No observed evening demand.')).toBeInTheDocument()
    expect(screen.getByText('No central estimate for this cohort.')).toBeInTheDocument()
    expect(screen.queryByText('88')).not.toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'AOM outturn provenance' })).toHaveTextContent('outturn.csv')
    const url = new URL(screen.getByRole('link', { name: 'Open in network Studio' }).getAttribute('href')!, 'https://example.test')
    expect(url.pathname).toBe(`/app/${fixture.country}/studio`)
    expect(url.searchParams.get('region')).toBe(fixture.region)
    expect(url.searchParams.get('urban_rural')).toBe('rural')
    expect(url.searchParams.get('pack')).toBe('2026-09-25')
    expect(url.searchParams.get('mode')).toBe('all')
    expect(url.searchParams.get('view')).toBeNull()
  })

  it('uses chart fields for the exact paired model cohort and shows field reasons in its table', () => {
    const section = exhibit('g5_scenario_model', {
      stats: { scenario: { population_affected: 999 } },
      fields: {
        '/scenario/scope': value(fixture.area),
        '/scenario/bcr': missing('Full appraisal inputs are missing.'),
        '/scenario/estimated_annual_cost_m': range(1, 2),
        '/scenario/co2_saving_t_yr': partial(10, 'Some vehicle-km are missing.'),
      },
      chart_data: { proportion: { categories: [fixture.region], series: [{ data: [999] }, { values: [100] }] } },
      chart_fields: { '/proportion/series/0/data/0': value(0) },
    })
    render(<ScenarioModel section={section} />)
    expect(screen.getByRole('img', { name: /Population affected: 0.0%/ })).toBeInTheDocument()
    const table = screen.getByRole('table', { name: 'Paired population' })
    expect(table).toHaveTextContent('0 people')
    expect(table).toHaveTextContent('100 people')
    expect(screen.queryByText('999')).not.toBeInTheDocument()
    expect(screen.getByText('Full appraisal inputs are missing.')).toBeInTheDocument()
    expect(screen.getByText('Some vehicle-km are missing.')).toBeInTheDocument()
    expect(screen.getByText(/1–2/)).toBeInTheDocument()
  })

  it('uses supplied governance tier labels, scope, provenance and typed chart states', () => {
    const section = exhibit('bsa3_tier_distribution', {
      fields: {
        '/tier_labels/1': value('Regional authority'), '/n_tier1': value(0),
        '/tier_labels/2': value('Joint authority'), '/n_tier2': range(2, 5),
        '/tier_labels/3': value('Local authority'), '/n_tier3': partial(7, 'Some authorities are unclassified.'),
        '/n_unclassified': missing('Classification register is incomplete.'),
        '/is_lad_level_unfiltered': value(true),
        '/provenance/0/name': value('Governance register'), '/provenance/0/year': value(2024),
        '/provenance/0/url': value('https://example.test/register'),
      },
    })
    render(<PolicyEvidence section={section} sections={[section]} />)
    const table = screen.getByRole('table', { name: 'Readiness tier distribution' })
    expect(table).toHaveTextContent('Regional authority')
    expect(table).toHaveTextContent('0')
    expect(table).toHaveTextContent('2–5')
    expect(table).toHaveTextContent('Some authorities are unclassified.')
    expect(table).toHaveTextContent('Classification register is incomplete.')
    expect(screen.getByText(/all area types/i)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Governance register' })).toHaveAttribute('href', 'https://example.test/register')
  })

  it('resolves short comparison IDs and exposes ranges, partials and null reasons in the annual table', () => {
    const section = exhibit('ps5_scenario_comparison', {
      fields: { '/scenarios/0/id': value('ps1'), '/scenarios/0/population': value(0) },
      scheme_screen: scheme(fixture, 'ps5', 'ps5_scenario_comparison', {
        '/rows/0/section_id': value('ps1'), '/rows/0/range': range(100, 200),
        '/rows/0/unit': value(`${fixture.currency}/year`), '/rows/0/opening_year': value(2028),
        '/rows/0/price_year': value(2025), '/rows/0/comparable': value(true),
        '/rows/1/section_id': value('ps2'), '/rows/1/range': partial(50, 'Only a lower bound is available.'),
        '/rows/1/unit': value(`${fixture.currency}/year`),
        '/rows/2/section_id': value('ps3'), '/rows/2/range': missing('No scoped demand forecast.'),
        '/rows/2/unit': value(`${fixture.currency}/year`),
      }, { ps1: 'ps1_freq_restoration', ps2: 'ps2_evening_extension', ps3: 'ps3_drt_rural' }),
    })
    render(<ScenarioComparison section={section} country={fixture.country} />)
    const table = screen.getByRole('table', { name: 'Stored scenario comparison' })
    expect(within(table).getAllByRole('row')).toHaveLength(4)
    expect(table).toHaveTextContent(`100–200 ${fixture.currency}/year`)
    expect(table).toHaveTextContent('Only a lower bound is available.')
    expect(table).toHaveTextContent('No scoped demand forecast.')
    expect(table).toHaveTextContent('2028')
    expect(table).toHaveTextContent('2025')
    expect(screen.queryByRole('table', { name: 'Annual operating cost ranking' })).not.toBeInTheDocument()
  })
})

describe('Scenario-specific evidence', () => {
  const france = countries[3]
  it('distinguishes scoped DRT costs from a published per-trip benchmark', () => {
    const section = exhibit('ps3_drt_rural', {
      fields: { '/scenario/scope': value('Rural areas only'), '/scenario/population_affected': value(15) },
      scheme_screen: scheme(france, 'ps3', 'ps3_drt_rural', {
        '/value': missing('No scoped DRT demand forecast.'),
        '/benchmark/published': range(6, 15),
        '/benchmark/unit': value('EUR per TAD trip'),
        '/benchmark/source': value('https://example.test/tad'),
        '/benchmark/published_price_base': value('unspecified'),
        '/benchmark_range': missing('The published TAD range has no common source price year.'),
        '/unstored_sources/0/parameter': value('tad_cost_benchmark'),
        '/unstored_sources/0/status': value('Receipt unavailable'),
      }),
    })
    renderAt(france, <ScenarioOverview section={section} />)
    expect(screen.getByText('6–15 EUR per TAD trip')).toBeInTheDocument()
    expect(screen.getByText('The published TAD range has no common source price year.')).toBeInTheDocument()
    expect(screen.getByText('No scoped DRT demand forecast.')).toBeInTheDocument()
    expect(screen.getByText('Rural areas only')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Published benchmark source' })).toHaveAttribute('href', 'https://example.test/tad')
    expect(screen.getByText('Receipt unavailable')).toBeInTheDocument()
  })

  it('keeps procurement and its source caveat apart from annual costs and rankings', () => {
    const section = exhibit('ps5_scenario_comparison', {
      scheme_screen: scheme(france, 'ps5', 'ps5_scenario_comparison', {
        '/rows/0/section_id': value('ps1'), '/rows/0/range': range(100, 200), '/rows/0/comparable': value(true),
        '/rows/1/section_id': value('ps2'), '/rows/1/range': range(150, 300), '/rows/1/comparable': value(true),
        '/rows/2/section_id': value('ps4'), '/rows/2/procurement_eur': range(900, 950),
        '/rows/2/operating_cost_change_eur': missing('No scoped operating cost change.'),
        '/rows/2/evidence_caveat': value('The rail compensation quote is transferred to bus tenders.'),
        '/ranking/0/section_id': value('ps2'), '/ranking/0/rank': range(1, 2),
        '/ranking/1/section_id': value('ps1'), '/ranking/1/rank': range(1, 2),
        '/ranking/2/section_id': value('ps4'), '/ranking/2/rank': value(1),
      }),
    })
    render(<ScenarioComparison section={section} country="france" />)
    expect(screen.getByRole('table', { name: 'Stored scenario comparison' })).not.toHaveTextContent('900')
    expect(screen.getByRole('img', { name: 'Scenario cost comparison' })).not.toHaveTextContent('900')
    const procurement = screen.getByRole('region', { name: 'One-off procurement' })
    expect(procurement).toHaveTextContent('900–950 EUR one-off')
    expect(procurement).toHaveTextContent('No scoped operating cost change.')
    expect(procurement).toHaveTextContent('The rail compensation quote is transferred to bus tenders.')
    const ranks = within(screen.getByRole('table', { name: 'Annual operating cost ranking' })).getAllByRole('row')
    expect(ranks).toHaveLength(3)
    expect(ranks[1]).toHaveTextContent('Evening NAP')
  })
})

describe('Legacy and scoped producer shapes', () => {
  it('uses a sourced reviewed annual change when the procurement screen has no recurring amount', () => {
    const scope = countries[3]
    const section = exhibit('ps5_scenario_comparison', {
      fields: {
        '/rows/0/id': value('ps4'),
        '/rows/0/name': value('Reviewed concession'),
        '/rows/0/operating_cost_change_eur': value(0),
        '/rows/0/appraisal/appraisal_source': value('https://example.test/reviewed-change'),
        '/rows/0/opening_year': value(2031),
        '/rows/0/price_year': value(2024),
        '/rows/1/id': value('ps3'),
        '/rows/1/operating_cost_change_eur': value(880),
      },
      scheme_screen: scheme(scope, 'ps5', 'ps5_scenario_comparison', {
        '/rows/0/section_id': value('ps4'), '/rows/0/procurement_eur': range(900, 950),
        '/rows/0/operating_cost_change_eur': missing('The tender screen contains no operating change.'),
        '/rows/0/price_year': missing('No price year in the tender screen.'),
        '/rows/1/section_id': value('ps3'),
        '/rows/1/operating_cost_change_eur': missing('No sourced annual change for DRT.'),
      }),
    })
    render(<ScenarioComparison section={section} country="france" />)
    const table = screen.getByRole('table', { name: 'Stored scenario comparison' })
    const reviewed = within(table).getByRole('row', { name: /Reviewed concession/ })
    expect(reviewed).toHaveTextContent('0 EUR/year')
    expect(reviewed).toHaveTextContent('2031')
    expect(reviewed).toHaveTextContent('2024')
    expect(within(reviewed).getByRole('link', { name: 'Annual operating cost source' }))
      .toHaveAttribute('href', 'https://example.test/reviewed-change')
    expect(screen.getByRole('region', { name: 'One-off procurement' })).toHaveTextContent('0 EUR/year')
    expect(table).toHaveTextContent('No sourced annual change for DRT.')
    expect(table).not.toHaveTextContent('880')
  })

  it('shows the matching Dutch and Irish appraisal reasons for missing comparison BCRs', () => {
    for (const [country, reason] of [
      ['netherlands', 'No published MKBA benefit inputs.'],
      ['ireland', 'No published CAF demand valuation.'],
    ]) {
      const source = exhibit('ps1_freq_restoration', { appraisal: { kind: 'unavailable', fields: {
        '/bcr': missing(reason),
      } } })
      const section = exhibit('ps5_scenario_comparison', {
        stats: { rows: [{ id: 'ps1', title: 'Frequency evidence', bcr: null }] },
      })
      const view = render(<ScenarioComparison section={section} country={country} sources={[source]} />)
      const row = screen.getByRole('row', { name: /Frequency evidence/ })
      expect.soft(within(row).queryByText(reason)).toBeInTheDocument()
      expect(within(row).getAllByText('Unavailable').length).toBeGreaterThan(0)
      view.unmount()
    }
  })

  it('retains producer-specific model tiles', () => {
    render(<ScenarioModel section={exhibit('g5_scenario_model', {
      chart_fields: {
        '/tiles/0/label': value('Below-median weekday trips'), '/tiles/0/value': value(7), '/tiles/0/unit': value('people'),
        '/tiles/1/label': value('No evening after 19:00'), '/tiles/1/value': missing('Missing GTFS calendar.'),
      },
    })} />)
    expect(screen.getByRole('heading', { name: 'Below-median weekday trips' })).toBeInTheDocument()
    expect(screen.getByText('7 people')).toBeInTheDocument()
    expect(screen.getByText('Missing GTFS calendar.')).toBeInTheDocument()
  })

  it('labels a regional readiness score and national reference separately and keeps the HHI table', () => {
    const section = exhibit('bsa1_franchising_readiness', { fields: {
      '/unit': value('readiness score (0–100)'), '/region_name': value('Selected region'),
      '/value': range(20, 28), '/national_avg': value(34),
    } })
    const operators = exhibit('bsa2_operator_concentration', { fields: { '/hhi': value(44.5) } })
    render(<PolicyEvidence section={section} sections={[section, operators]} />)
    expect(screen.getByRole('heading', { name: 'Regional readiness score' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'National readiness score' })).toBeInTheDocument()
    expect(screen.getByText('20–28 / 100')).toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'Selected-scope operator concentration' })).toHaveTextContent('44.5 / 10,000')
  })

  it('retains detailed field reasons from an individual exhibit behind generic comparison nulls', () => {
    const source = exhibit('ps2_evening_extension', { fields: { '/scenario/population_affected': missing('No usable GTFS calendar.') } })
    const section = exhibit('ps5_scenario_comparison', { fields: {
      '/scenarios/0/id': value('ps2'),
      '/scenarios/0/population': missing('The selected pack does not supply a value for this field.'),
      '/scenarios/0/bcr': missing('Benefit inputs missing.'),
    } })
    render(<ScenarioComparison section={section} country="france" sources={[source]} />)
    const table = screen.getByRole('table', { name: 'Stored scenario comparison' })
    expect(table).toHaveTextContent('No usable GTFS calendar.')
    expect(table).toHaveTextContent('Benefit inputs missing.')
  })

  it('formats France readiness scores to two decimals and operator HHI to one decimal in summary and accessible tables', () => {
    const readiness = exhibit('bsa1_franchising_readiness', {
      stats: {
        unit: 'Readiness score (0–100)',
        region_name: 'Bretagne',
        value: 62.75308314,
        national_avg: 58.1249,
        chart_rows: [
          { label: 'Bretagne', value: 62.75308314 },
          { label: 'Corse', value: 44.129 },
        ],
      },
    })
    const operators = exhibit('bsa2_operator_concentration', {
      stats: {
        region_name: 'Bretagne',
        hhi: 1500.01234,
        top_operator: 'Transdev',
        top_operator_share: 54.32109,
      },
    })
    render(<PolicyEvidence section={readiness} sections={[readiness, operators]} />)
    expect(screen.getByText('58.12 / 100')).toBeInTheDocument()
    expect(screen.getByText('62.75 / 100')).toBeInTheDocument()
    expect(screen.getAllByText('1,500 / 10,000')).toHaveLength(2)
    expect(screen.getByText('54.3 %')).toBeInTheDocument()
    expect(screen.queryByText(/62\.75308314|58\.1249|1500\.01234|54\.32109/)).not.toBeInTheDocument()

    const readinessTable = screen.getByRole('table', { name: 'Model readiness by region' })
    expect(readinessTable).toHaveTextContent('62.75')
    expect(readinessTable).toHaveTextContent('44.13')
    expect(readinessTable).not.toHaveTextContent('62.75308314')

    const hhiTable = screen.getByRole('table', { name: 'Selected-scope operator concentration' })
    expect(hhiTable).toHaveTextContent('1,500 / 10,000')
    expect(hhiTable).not.toHaveTextContent('1500.01234')
  })

  it('formats France bsa3 top readiness score to two decimals', () => {
    const tiers = exhibit('bsa3_tier_distribution', {
      stats: {
        n_total: 10,
        n_tier1: 4,
        n_tier2: 4,
        n_tier3: 2,
        top_lad: 'IDFM',
        top_score: 81.23456789,
      },
    })
    render(<PolicyEvidence section={tiers} sections={[tiers]} />)
    expect(screen.getByText('81.23')).toBeInTheDocument()
    expect(screen.queryByText('81.23456789')).not.toBeInTheDocument()
  })
})
