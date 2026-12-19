import { expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router'
import { PublicCountryEvidence } from '@/components/briefing/PublicCountryEvidence'
import { HomePage } from '../HomePage'

vi.mock('@/components/charts/ChoroplethMap', () => ({
  default: () => <div role="img" aria-label="Interactive coverage map" />,
}))
vi.mock('@/api/client', () => ({
  fetchJson: async (path: string, params?: Record<string, string>) => {
    const all = params?.mode === 'all'
    switch (path) {
      case '/overview': return { score: 12, dimensions: [] }
      case '/score': return params?.region === 'scope-only' ? new Promise(() => {}) :
        { score: all ? 56 : 12, components: [{ id: 'pop_within_400m', value: all ? 0.67 : 0.23 }] }
      case '/map': return {
        metric_label: 'Coverage (%)', data: [{ area_code: 'occitanie', area_name: 'Occitanie', value: all ? 78 : 34 }],
      }
      case '/sections': return { sections: params?.dimension === 'equity'
        ? [{ section_id: 'f1_gini', stats: { gini: all ? 0.4321 : 0.1234 }, chart_data: {} }] : [] }
      default: return {}
    }
  },
}))

function AccessDestination() {
  const location = useLocation()
  return <main aria-label="Regional Access">{location.pathname}{location.search}</main>
}

function renderAt(path: string) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/app/:country" element={<HomePage />} />
        <Route path="/app/:country/access" element={<AccessDestination />} />
        <Route path="/briefings/france" element={<PublicCountryEvidence code="france" name="France" />} />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>)
}

function openMapTable() {
  // jsdom does not dispatch the native details toggle after keyboard activation.
  fireEvent.click(screen.getByText('View data table'))
}

it.each([
  { mode: 'bus', label: 'Bus', coverage: '23.0 %', score: '12.0', gini: '0.1234', mapValue: '34' },
  { mode: 'all', label: 'All public transport', coverage: '67.0 %', score: '56.0', gini: '0.4321', mapValue: '78' },
])('keeps score, coverage, map and Gini in $mode mode across countries and on public briefings', async ({ mode, label, coverage, score, gini, mapValue }) => {
  for (const country of ['france', 'england', 'ireland', 'netherlands']) {
    const page = renderAt(`/app/${country}?mode=${mode}`)
    await screen.findByRole('img', { name: 'Interactive coverage map' })
    await screen.findByText(gini)
    openMapTable()
    const table = await screen.findByRole('table', { name: /Transport coverage across/ })
    expect.soft(within(table).queryByRole('cell', { name: mapValue })).toBeInTheDocument()
    expect.soft(screen.queryByText(score)).toBeInTheDocument()
    expect.soft(screen.queryByText(coverage)).toBeInTheDocument()
    expect.soft(screen.queryByText(`${label} coverage`, { exact: false })).toBeVisible()
    page.unmount()
  }
  renderAt(`/briefings/france?mode=${mode}`)
  await screen.findByRole('img', { name: 'Interactive coverage map' })
  openMapTable()
  const table = await screen.findByRole('table')
  expect.soft(within(table).queryByRole('cell', { name: mapValue })).toBeInTheDocument()
  expect.soft(screen.queryByText(coverage)).toBeInTheDocument()
  expect(screen.getByText(`France · all · all · Current registered network · ${label}`)).toBeVisible()
})

it('does not show a bus score while the all-mode score is loading', async () => {
  renderAt('/app/france?region=scope-only&mode=all')
  await screen.findByText('0.4321')
  expect(screen.queryByText('12.0')).not.toBeInTheDocument()
})

it('offers a focusable Regional Access link in the loaded map table with the same scope', async () => {
  renderAt('/app/france?urban_rural=rural&as_of=archive&mode=all&view=map')
  await screen.findByRole('img', { name: 'Interactive coverage map' })
  openMapTable()
  const table = await screen.findByRole('table', { name: 'Transport coverage across France' })
  const link = within(table).getByRole('link', { name: 'Occitanie' })
  link.focus()
  expect(link).toHaveFocus()
  fireEvent.click(link)
  const destination = screen.getByRole('main', { name: 'Regional Access' })
  const url = new URL(destination.textContent!, 'https://example.test')
  expect(url.pathname).toBe('/app/france/access')
  expect(Object.fromEntries(url.searchParams)).toEqual({ region: 'occitanie', urban_rural: 'rural', pack: 'archive', mode: 'all' })
})
