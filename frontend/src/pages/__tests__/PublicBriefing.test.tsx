import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { COUNTRIES } from '@/lib/constants'
import CountryBriefingPage from '../briefing/CountryBriefingPage'
import TopicBriefingPage from '../briefing/TopicBriefingPage'

const request = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ fetchJson: request }))
vi.mock('@/components/shared/Seo', () => ({ Seo: () => null }))
vi.mock('@/components/charts/ChoroplethMap', () => ({ default: () => <div>Actual boundary map</div> }))
function renderCountry(code: (typeof COUNTRIES)[number]['code'] = 'england', search = '') {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[`/briefings/${code}${search}`]}><CountryBriefingPage code={code} /></MemoryRouter></QueryClientProvider>)
}
beforeEach(() => {
  request.mockReset()
  request.mockImplementation((path: string) => {
    if (path === '/score') return Promise.resolve({ score: 80, n_areas: 33755, components: [{ id: 'pop_within_400m', value: 0.79274 }] })
    if (path === '/packs') return Promise.resolve({ england: { dates: [{ current: true, as_of: '2026-08-01' }] } })
    return Promise.resolve({ empty: true, data: [], empty_reason: 'No map for this scope' })
  })
})
describe('Public country evidence', () => {
  describe.each(COUNTRIES)('$name coverage mode', ({ code, name }) => {
    it.each([
      { mode: 'bus', label: 'Bus', network: 'the bus network' },
      { mode: 'all', label: 'All public transport', network: 'all public transport modes' },
    ])('shows the $mode scope in the coverage label and copy', async ({ mode, label, network }) => {
      renderCountry(code, `?pack=archive&mode=${mode}`)
      const evidence = within(screen.getByRole('region', { name: `${name} country evidence` }))
      await evidence.findByText('79.3 %')
      expect.soft(evidence.queryByText(`${name} · all · all · archive · ${label}`)).toBeVisible()
      expect(evidence.getByText(`Coverage uses ${network}.`, { exact: false })).toBeVisible()
      for (const path of ['/score', '/map']) {
        expect(request).toHaveBeenCalledWith(path, expect.objectContaining({ country: code, mode }))
      }
    })
  })

  it('shows actual country coverage and its network date', async () => {
    renderCountry()
    await screen.findByText('79.3 %')
    expect(screen.getByRole('heading', { name: 'LSOAs with non-zero access score' })).toBeInTheDocument()
    expect(screen.getByText(/2026-08-01/, { selector: '.public-evidence-scope' })).toBeTruthy()
    expect(request.mock.calls.filter(call => call[0] === '/score' || call[0] === '/map').every(call => call[1].country === 'england')).toBe(true)
  })
  it('shows unavailable coverage without borrowing catalogue figures', async () => {
    request.mockImplementation((path: string) => Promise.resolve(path === '/score' ? { score: null, components: [] } : { empty: true, data: [] }))
    renderCountry()
    await screen.findByText('Coverage unavailable for the selected scope.')
    expect(screen.queryByText('79.3 %')).toBeNull()
  })
  it('switches topic evidence within one country and retains absent statistics', async () => {
    request.mockImplementation((path: string, params: Record<string, string>) => Promise.resolve(path === '/sections' ? { sections: [{ section_id: 'f1_gini', stats: { gini: params.country === 'ireland' ? 0.2345 : 0.1234, palma: null }, chart_data: {}, narrative: 'Country-specific observations.' }] } : {}))
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><TopicBriefingPage slug='equity' /></MemoryRouter></QueryClientProvider>)
    await screen.findByText('0.1234')
    fireEvent.click(screen.getByRole('link', { name: 'Ireland' }))
    await screen.findByText('0.2345')
    expect(screen.queryByText('0.1234')).toBeNull()
    expect(screen.getByRole('link', { name: 'Open selected evidence' }).getAttribute('href')).toContain('/app/ireland/equity')
  })
})

const scopes = [
  ['england', 'E12000005'], ['netherlands', 'utrecht'], ['ireland', 'cork'], ['france', 'occitanie'],
] as const

describe.each(scopes)('Scoped public exhibits in %s', (country, region) => {
  const search = `country=${country}&region=${region}&urban_rural=rural&pack=archive&mode=all&exhibit=j2_bcr`
  const renderTopic = () => render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[`/briefings/economy?${search}`]}><TopicBriefingPage slug='economy' /></MemoryRouter>
  </QueryClientProvider>)

  it('keeps zero, sensitivity bounds, an incomplete field and its unavailable sibling in scope', async () => {
    request.mockImplementation((path: string) => path === '/sections' ? Promise.resolve({
      scope: { country, region, urban_rural: 'rural', pack: 'archive', mode: 'all' },
      sections: [{ section_id: 'j2_bcr', stats: { bcr: null }, chart_data: {}, narrative: '', fields: {
        '/bcr': { state: 'null', value: null, reason: 'Central appraisal was not supplied.' },
        '/bcr_range': { state: 'range', low: 0.8, high: 1.2 },
        '/pv_benefits': { state: 'partial', value: null, low: 0, high: null, reason: 'Upper benefit bound was not supplied.' },
        '/investment_m': { state: 'value', value: 0 },
      } }],
    }) : Promise.resolve({}))
    renderTopic()
    expect(await screen.findByText('Central appraisal was not supplied.')).toBeInTheDocument()
    expect(screen.getByText('0.80–1.20')).toBeInTheDocument()
    expect(screen.getByText('Upper benefit bound was not supplied.')).toBeInTheDocument()
    expect(document.querySelector('[data-field-state="value"]')).toHaveTextContent(/0/)
    expect(screen.getByText('Verification pending')).toBeInTheDocument()
    expect(request).toHaveBeenCalledWith('/sections', expect.objectContaining({ country, region, urban_rural: 'rural', pack: 'archive', mode: 'all' }))
    const link = screen.getByRole('link', { name: 'Open selected evidence' })
    expect(link).toHaveAttribute('href', expect.stringContaining(`/app/${country}/economy?`))
    const linked = new URL(link.getAttribute('href')!, 'https://example.test').searchParams
    for (const key of ['region', 'urban_rural', 'pack', 'exhibit']) {
      expect(linked.get(key)).toBe(new URLSearchParams(search).get(key))
    }
    if (country === 'netherlands' || country === 'france') expect(linked.get('mode')).toBe('all')
  })

  it('announces loading and errors with a retry control', async () => {
    let reject: (error: Error) => void = () => {}
    request.mockImplementation((path: string) => path === '/sections' ? new Promise((_, fail) => { reject = fail }) : Promise.resolve({}))
    renderTopic()
    expect(screen.getByRole('status')).toHaveTextContent('Loading selected country evidence')
    reject(new Error('fixture error'))
    expect(await screen.findByRole('alert')).toHaveTextContent('Evidence could not be loaded')
    expect(screen.getByRole('button', { name: 'Retry evidence' })).toBeEnabled()
  })
})

it('uses the same scoped Time metric in the public preview and workspace', async () => {
  request.mockResolvedValue({ points: [{ as_of: '2026-01-01', value: 0 }] })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/briefings/time?country=france&region=occitanie&urban_rural=rural&pack=archive&mode=all&metric=pct_400m']}>
    <TopicBriefingPage slug='time' />
  </MemoryRouter></QueryClientProvider>)
  await screen.findByText('0.0 %')
  expect(screen.getByText('2026-01-01 · Population within 400 m')).toBeInTheDocument()
  expect(request).toHaveBeenCalledWith('/time', { country: 'france', region: 'occitanie', urban_rural: 'rural', pack: 'archive', metric: 'pct_400m' })
  expect(screen.getByRole('link', { name: 'Open selected evidence' })).toHaveAttribute('href', expect.stringContaining('metric=pct_400m'))
})

it('shows rejected travel-time evidence without a placeholder value or redirect to the bands view', async () => {
  request.mockResolvedValue({ available: false, status: 'mixed_snapshot', median: null, note: 'Regional routing fingerprints differ.' })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/briefings/reach?country=france&region=occitanie&urban_rural=rural&pack=archive&mode=all&dest=school&cutoff=30']}>
    <TopicBriefingPage slug='reach' />
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('Mixed snapshots')).toBeInTheDocument()
  expect(screen.getByText('Regional routing fingerprints differ.')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'Open selected evidence' })).toHaveAttribute('href', expect.stringContaining('view=travel-time&dest=school&cutoff=30'))
})

it('shows the current all-mode Reach rejection without a bus median', async () => {
  request.mockImplementation((path: string, params: Record<string, string>) => Promise.resolve(path !== '/reach' ? {} :
    params.mode === 'all'
      ? { available: false, status: 'mode_unavailable', median: null, note: 'No all-mode routing snapshot is stored.' }
      : { available: true, status: 'available', median: 987, unit: 'schools' }))
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/briefings/reach?country=france&mode=all&dest=school']}>
    <TopicBriefingPage slug='reach' />
  </MemoryRouter></QueryClientProvider>)
  await screen.findByText('Median reach')
  expect(screen.getByText('Mode unavailable')).toBeInTheDocument()
  expect(screen.getByText('No all-mode routing snapshot is stored.')).toBeInTheDocument()
  expect(screen.queryByText(/987/)).not.toBeInTheDocument()
})

it('shares the scenario comparison with distinct annual and one-off evidence', async () => {
  const scope = { country: 'france', region: 'occitanie', urban_rural: 'rural', pack: 'archive', mode: 'bus' }
  request.mockResolvedValue({ scope, sections: [{
    section_id: 'ps5_scenario_comparison', stats: {}, chart_data: {}, narrative: '', scheme_screen: {
      scope, row_exhibits: { ps1: 'ps1_freq_restoration', ps4: 'ps4_franchise' }, fields: {
        '/rows/0/section_id': { state: 'value', value: 'ps1' },
        '/rows/0/unit': { state: 'value', value: 'EUR/year' },
        '/rows/0/range': { state: 'range', low: 0, high: 100 },
        '/rows/0/comparable': { state: 'value', value: true },
        '/rows/1/section_id': { state: 'value', value: 'ps4' },
        '/rows/1/unit': { state: 'value', value: 'EUR one-off' },
        '/rows/1/procurement_eur': { state: 'range', low: 200, high: 500 },
        '/rows/1/operating_cost_change_eur': { state: 'null', value: null, reason: 'No recurring cost receipt.' },
      },
    },
  }] })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/briefings/scenarios?country=france&region=occitanie&urban_rural=rural&pack=archive&exhibit=ps5']}>
    <TopicBriefingPage slug='scenarios' />
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByRole('table', { name: 'Stored scenario comparison' })).toHaveTextContent('0–100 EUR/year')
  expect(screen.getByText('200–500 EUR one-off')).toBeInTheDocument()
  expect(screen.getAllByText('No recurring cost receipt.').length).toBeGreaterThan(0)
})

it('formats unrounded A4 Gini, HHI and France readiness scores in public exhibit details', async () => {
  request.mockResolvedValue({
    scope: { country: 'ireland', region: 'all', urban_rural: 'all', pack: 'archive', mode: 'bus' },
    sections: [{
      section_id: 'a4_coverage_equity',
      stats: { gini: 0.23456789, palma: 1.23456, concentration_index: -0.123456 },
      chart_data: {},
      narrative: '',
    }],
  })
  const ieView = render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/briefings/access?country=ireland&exhibit=a4_coverage_equity']}>
    <TopicBriefingPage slug='access' />
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('0.2346')).toBeInTheDocument()
  expect(screen.getByText('1.235')).toBeInTheDocument()
  expect(screen.getByText('-0.1235')).toBeInTheDocument()
  expect(screen.queryByText('0.23456789')).not.toBeInTheDocument()
  ieView.unmount()

  request.mockResolvedValue({
    scope: { country: 'france', region: 'bretagne', urban_rural: 'all', pack: 'archive', mode: 'bus' },
    sections: [{
      section_id: 'bsa1_franchising_readiness',
      stats: { value: 62.75308314, national_avg: 58.1249 },
      chart_data: {},
      narrative: '',
    }],
  })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/briefings/policy?country=france&region=bretagne&exhibit=bsa1_franchising_readiness']}>
    <TopicBriefingPage slug='policy' />
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('62.75')).toBeInTheDocument()
  expect(screen.getByText('58.12')).toBeInTheDocument()
  expect(screen.queryByText('62.75308314')).not.toBeInTheDocument()
})

it('uses the Irish coefficient precision in legacy public briefing prose', async () => {
  request.mockImplementation((path: string) => Promise.resolve(path === '/sections' ? { sections: [{
    section_id: 'd1_coverage_deprivation', dimension: 'correlations', stats: { r: 0.2996 },
    chart_data: {}, narrative: '**Key finding.** HP relative and stop density have Pearson r = 0.300.',
  }] } : {}))
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/briefings/correlations?country=ireland']}>
      <TopicBriefingPage slug="correlations" />
    </MemoryRouter>
  </QueryClientProvider>)
  const evidence = await screen.findByRole('region', { name: 'Selected exhibit evidence' })
  await within(evidence).findByText('Key finding.')
  expect(evidence).toHaveTextContent('HP relative and stop density have Pearson r = 0.2996.')
})
