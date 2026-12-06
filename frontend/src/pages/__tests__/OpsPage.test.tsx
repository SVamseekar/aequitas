import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import OpsPage from '../OpsPage'
const request = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ fetchJson: request }))
function renderAt(url: string) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[url]}><Routes><Route path='/app/:country/ops' element={<OpsPage />} /></Routes></MemoryRouter></QueryClientProvider>)
}
const fixture = { country: 'england', empty: false, n_updates: 100, n_with_delay: 0, n_skipped: 2, n_cancelled: 1, n_static_routes: 20, n_routes_with_update: 5, coverage_pct: 25, pct_late: null, late_threshold_seconds: 300, vintage: '2026-09-24T20:15:53Z', window_note: 'Collected snapshot only.', coverage_sentence: '5 of 20 static routes.', by_region: [{ code: 'E12000005', name: 'West Midlands', n_updates: 75, n_with_delay: 0, pct_late: null }], by_imd_decile: [], feeds: [{ provider: 'BODS', status: 'stored' }] }

function getMetricValue(label: string) {
  const heading = screen.getByRole('heading', { name: label, level: 2 })
  const headings = screen.getAllByRole('heading', { level: 2 })
  const nextHeading = headings[headings.indexOf(heading) + 1]
  const follows = (first: HTMLElement, second: HTMLElement) =>
    Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING)
  // The metric cards have headings and emphasized values in reading order.
  const values = screen.getAllByRole('strong').filter(value =>
    follows(heading, value) && (!nextHeading || follows(value, nextHeading)),
  )
  expect(values, label).toHaveLength(1)
  return values[0]
}

beforeEach(() => { request.mockReset(); request.mockResolvedValue(fixture) })
describe('Operations evidence views', () => {
  it('shows real regional counts in a table without inventing per-region route coverage', async () => {
    renderAt('/app/england/ops?view=regional')
    const table = await screen.findByRole('table', { name: 'Regional update summary' })
    expect(within(table).getByText('75')).toBeTruthy()
    expect(within(table).getAllByText('Unavailable').length).toBeGreaterThan(0)
    expect(screen.getByTestId('ops-late-rule').textContent).toMatch(/n_with_delay = 0/)
  })
  it('keeps a missing deprivation join empty and never draws zero-height bars', async () => {
    renderAt('/app/england/ops?view=deprivation')
    await screen.findByText(/No IMD-decile join in this snapshot/)
    expect(screen.queryByRole('img', { name: /Updates by deprivation/ })).toBeNull()
    expect(screen.getByText(/National collector scope/)).toBeTruthy()
  })
  it('exposes actual feed metadata in the Sources view', async () => {
    renderAt('/app/england/ops?view=sources')
    await screen.findByText('BODS')
    expect(screen.getByText('stored')).toBeTruthy()
  })
  it('keeps missing collector measures unavailable and exposes diagnostics on request',async()=>{
    request.mockResolvedValue({...fixture,country:'ireland',empty:true,empty_reason:'No stored delay observations',n_updates:0})
    renderAt('/app/ireland/ops')
    await screen.findByText('No stored observations')
    for (const label of ['Snapshot updates', 'Delay field present', 'Late %', 'Skipped', 'Cancelled', 'Coverage']) {
      expect(getMetricValue(label)).toHaveTextContent('Unavailable · No stored delay observations')
    }
    const details = screen.getByRole('group')
    const diagnostic = within(details).getByText('No stored delay observations')
    expect(diagnostic).not.toBeVisible()
    fireEvent.click(within(details).getByText('Collector availability details'))
    expect(diagnostic).toBeVisible()
  })
})

it('shows supplied route, skipped and cancelled counts regardless of collector country', async () => {
  for (const country of ['france', 'england', 'ireland', 'netherlands']) {
    request.mockResolvedValue({ ...fixture, country, n_routes_with_update: 19, n_static_routes: 123, n_skipped: 0, n_cancelled: 6 })
    const page = renderAt(`/app/${country}/ops?view=regional`)
    await screen.findByRole('table', { name: 'Regional update summary' })
    for (const [label, count] of [
      ['Routes with updates', '19'], ['Static routes', '123'], ['Skipped', '0'], ['Cancelled', '6'],
    ]) {
      expect.soft(getMetricValue(label).textContent, `${country}: ${label}`).toBe(count)
    }
    page.unmount()
  }
})

it.each(['england', 'netherlands', 'ireland', 'france'])('shows the %s collector count, missing late share and pending pack independently', async country => {
  request.mockResolvedValue({ ...fixture, country, by_region: [{ ...fixture.by_region[0], n_updates: 0 }] })
  renderAt(`/app/${country}/ops?view=regional&pack=archive&urban_rural=rural&mode=all`)
  const table = await screen.findByRole('table', { name: 'Regional update summary' })
  expect(within(table).getAllByText('0')).toHaveLength(2)
  expect(within(table).getByText('No updates carried a delay field.')).toBeInTheDocument()
  expect(screen.getByText('Verification pending')).toBeInTheDocument()
  expect(request).toHaveBeenCalledWith('/ops', { country, pack: 'archive' })
  const next = new URL(screen.getByRole('link', { name: 'Sources' }).getAttribute('href')!, 'https://example.test')
  expect(next.searchParams.get('pack')).toBe('archive')
  expect(next.searchParams.get('urban_rural')).toBe('rural')
  expect(next.searchParams.get('mode')).toBe('all')
})
