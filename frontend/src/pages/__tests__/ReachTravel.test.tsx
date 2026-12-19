import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ReachPage from '../ReachPage'
import type { ReachResult, ReachStatus } from '@/api/types'

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

const request = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ fetchJson: request }))
function renderAt(url: string) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[url]}><Routes><Route path='/app/:country/reach' element={<ReachPage />} /></Routes></MemoryRouter></QueryClientProvider>)
}
beforeEach(() => {
  request.mockReset()
  request.mockImplementation((path: string, params: Record<string, string>) => {
    if (path === '/reach') return Promise.resolve({ available: params.dest_type !== 'school', median: params.dest_type === 'school' ? null : Number(params.cutoff), n_areas: params.dest_type === 'school' ? null : 3, dest_type: params.dest_type, cutoff: Number(params.cutoff), histogram: [{ bin: '0–10', n: 3 }], ranked: [], geographies: ['E12000005'], note: 'Not computed' })
    if (path === '/export/pack.json') return Promise.resolve({ snapshot_id: 'a'.repeat(64), country: 'england', place: 'West Midlands', filter: { country: 'england', region: 'E12000005', urban_rural: 'all', pack: 'current', mode: 'bus' }, vintages: { network: 'Actual network vintage', census: 'Actual census vintage' }, caveats: ['Research pack, not a statutory submission.'], score: { score: 80, components: [] }, bands: { empty: true }, reach: { available: false, status: 'missing_data', dest_type: 'jobs', cutoff: 45, n_areas: null, note: 'No travel counts stored' }, studio: null })
    if (path === '/score') return Promise.resolve({ score: 80 })
    return Promise.resolve({ empty: true, empty_reason: 'No bands fixture' })
  })
})
describe('Reach selected evidence', () => {
  it('shows all nine actual configurations and keeps selected context', async () => {
    renderAt('/app/england/reach?view=travel-time&region=E12000005&pack=current&urban_rural=urban&dest=jobs&cutoff=45')
    const table = await screen.findByRole('table', { name: 'Destination availability' })
    await waitFor(() => expect(within(table).getAllByRole('button')).toHaveLength(9))
    await waitFor(() => expect(within(table).getAllByText('Unavailable')).toHaveLength(3))
    fireEvent.click(within(table).getByRole('button', { name: /GP.*30 minutes/ }))
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Travel time cutoff' })).toHaveValue('30'))
    expect(screen.getByRole('button', { name: 'GP' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('link', { name: 'Export' }).getAttribute('href')).toContain('dest=gp')
    expect(request.mock.calls.filter(call => call[0] === '/reach').every(call => call[1].pack === 'current' && call[1].urban_rural === 'urban')).toBe(true)
  })
  it('reviews actual export sources and shares exact scope with downloads', async () => {
    renderAt('/app/england/reach?view=export&region=E12000005&pack=current&dest=jobs&cutoff=45')
    await screen.findByText('Actual network vintage')
    const csv = screen.getByRole('link', { name: /Download CSV/ })
    expect(csv.getAttribute('href')).toContain('pack=current')
    expect(csv.getAttribute('href')).toContain('dest_type=jobs')
    expect(screen.getByText('Actual census vintage')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Download PDF' })).toHaveAttribute('href', expect.stringContaining('cutoff=45'))
  })
  it('renders a null covered-origin count as unavailable in the Reach summary', async () => {
    renderAt('/app/england/reach?view=export&region=E12000005&pack=current&dest=jobs&cutoff=45')
    const label = await screen.findByText('Covered origins', { selector: 'dt' })
    const field = label.nextElementSibling
    expect(field?.querySelector('[data-field-state="null"]')).toHaveTextContent(
      'Unavailable · No covered-origin count is available for this selection.',
    )
  })
  it('exposes a recoverable API error without displaying absent values as zero', async () => {
    request.mockRejectedValue(new Error('Current network only'))
    renderAt('/app/england/reach?view=travel-time')
    await screen.findByRole('alert')
    expect(screen.getByRole('button', { name: /Retry travel times/ })).toBeTruthy()
    expect(screen.queryByText(/Covered origins: 0/)).toBeNull()
  })

  it('identifies historical requests and keeps the dated selection in the URL', async () => {
    request.mockRejectedValue(Object.assign(new Error('Historical Reach caches are unavailable.'), { status: 400 }))
    renderAt('/app/ireland/reach?view=travel-time&as_of=2020-01-01&region=dublin&dest=gp&cutoff=30')
    expect(await screen.findByText('Historical travel-time counts are unavailable.', { selector: 'p' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Retry travel times' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Bands' })).toHaveAttribute('href', expect.stringContaining('as_of=2020-01-01'))
  })

  it.each([
    ['england', 'available', 0, null, '0'],
    ['ireland', 'partial', 12.5, 'Missing one origin.', 'Partial'],
    ['netherlands', 'missing_data', null, 'Counts were not stored.', 'Missing data'],
    ['france', 'mixed_snapshot', null, 'Regional input fingerprints differ.', 'Mixed snapshots'],
  ] satisfies [string, ReachStatus, number | null, string | null, string][])(
    'renders %s travel evidence with an accessible data alternative',
    async (country, status, median, note, label) => {
      const fixture: ReachResult = {
        status, median, note, available: median !== null, geographies: [],
        dest_type: 'jobs', cutoff: 45, n_areas: median === null ? null : 2,
        histogram: median === null ? [] : [{ bin: '0–20', n: 2 }],
        ranked: median === null ? [] : [{ lsoa: 'origin-01', value: median }],
      }
      request.mockImplementation((path: string) => Promise.resolve(path === '/reach'
        ? fixture : { empty: true, empty_reason: 'Independent bands fixture' }))
      renderAt(`/app/${country}/reach?view=travel-time&pack=current`)
      const matrix = screen.getByRole('table', { name: 'Destination availability' })
      const selected = within(matrix).getByRole('button', { name: /Jobs.*45 minutes/ })
      await waitFor(() => expect(selected).toHaveTextContent(label))
      if (note) expect(screen.getAllByText(note).length).toBeGreaterThan(0)
      if (median !== null) {
        fireEvent.click(screen.getByText('Travel-time distribution table'))
        expect(screen.getByRole('table', { name: /Travel-time distribution/ })).toHaveTextContent('0–20')
        expect(screen.getByRole('table', { name: /Highest reachable/ })).toHaveTextContent('origin-01')
      } else {
        expect(screen.queryByRole('img', { name: /Distribution/ })).not.toBeInTheDocument()
        expect(screen.queryByRole('table', { name: /Highest reachable/ })).not.toBeInTheDocument()
      }
      fireEvent.click(screen.getByRole('link', { name: 'Bands' }))
      expect(await screen.findByText('Independent bands fixture')).toBeInTheDocument()
    },
  )
})

it('requests Dutch all-mode bands and opens the corresponding pinned CSV', async () => {
  const snapshot = 'a'.repeat(64)
  request.mockImplementation((path: string, params: Record<string, string>) => {
    if (path === '/reach/bands') return Promise.resolve({
      empty: true, empty_reason: params.mode === 'all' ? 'All-mode bands returned' : 'Bus bands returned',
    })
    if (path === '/export/pack.json') return Promise.resolve({
      snapshot_id: snapshot, place: 'Netherlands', filter: {
        country: 'netherlands', region: 'all', urban_rural: 'all', pack: 'current', mode: params.mode,
      },
      score: { score: 80, components: [] }, bands: { empty: false, n_areas: 717 },
      reach: { available: false, status: 'mode_unavailable', dest_type: 'jobs', cutoff: 45, note: 'No all-mode routing' },
      caveats: [], vintages: {}, studio: null,
    })
    return Promise.resolve({})
  })
  const csv = 'Section,Item,Value\nBands,buurten,717\n'
  const openDownload = vi.fn(async (href: string) => {
    const params = new URL(href, 'http://localhost').searchParams
    if (params.get('mode') !== 'all' || params.get('snapshot_id') !== snapshot) {
      return new Response(null, { status: 409 })
    }
    return new Response(csv, { headers: { 'Content-Type': 'text/csv' } })
  })
  const downloadBlob = vi.fn<(blob: Blob | MediaSource) => string>(() => 'blob:reach-csv')
  const BrowserUrl = URL
  vi.stubGlobal('URL', class extends BrowserUrl {
    static createObjectURL = downloadBlob
    static revokeObjectURL = vi.fn()
  })
  vi.stubGlobal('fetch', openDownload)
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  renderAt('/app/netherlands/reach?pack=current&mode=all')
  expect(await screen.findByText('All-mode bands returned')).toBeVisible()
  fireEvent.click(screen.getByRole('link', { name: 'Export' }))
  const link = await screen.findByRole('link', { name: 'Download CSV' })
  expect(screen.getByText('717')).toBeVisible()
  fireEvent.click(link)
  await waitFor(() => expect(click).toHaveBeenCalledOnce())
  expect(downloadBlob).toHaveBeenCalledOnce()
  expect(await (downloadBlob.mock.calls[0][0] as Blob).text()).toBe(csv)
})
