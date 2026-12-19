import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { StudioPatch, StudioResult } from '@/lib/studio'
import StudioExport from '../StudioExport'

const request = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ fetchJson: request }))
afterEach(() => { request.mockReset(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

it('previews the scoped Reach rejection alongside a valid Studio result', async () => {
  const patch: StudioPatch = { country: 'ireland', region: 'dublin', urban_rural: 'urban', source: 'fixture', ops: [] }
  const result: StudioResult = {
    ok: true, mode: 'walk_to_stop', note: 'Stored stop-proximity result', patch,
    score_before: null, score_after: null, people_gained: 0, people_lost: 0, n_areas: 1,
    areas: [{ area: 'a', pop: 12, imd_decile: 1, covered_before: true, covered_after: true, delta_people: 0 }],
    deciles: [], reach_available: false, needs_r5py: false, narrative: '',
  }
  request.mockResolvedValue({
    snapshot_id: 'a'.repeat(64),
    filter: { country: 'ireland', region: 'dublin', urban_rural: 'urban', pack: '2026-08-01', mode: 'bus' },
    studio: { job_id: 'fixture', score_before: null, score_after: null, people_gained: 0, people_lost: 0 },
    reach: { status: 'mixed_snapshot', available: false, median: null, dest_type: 'jobs', cutoff: 45, note: 'Input snapshots differ.' },
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <StudioExport patch={patch} job={{ id: 'fixture', status: 'done', patch }} result={result} pack='2026-08-01' currentNetwork />
  </QueryClientProvider>)
  fireEvent.click(screen.getByRole('checkbox', { name: /Research pack CSV/ }))
  expect(await screen.findByText('Mixed snapshots')).toBeInTheDocument()
  expect(screen.getByText('Input snapshots differ.')).toBeInTheDocument()
  expect(request).toHaveBeenCalledWith('/export/pack.json', expect.objectContaining({
    country: 'ireland', region: 'dublin', urban_rural: 'urban', pack: '2026-08-01', studio_job: 'fixture',
  }))
  expect(screen.getByRole('button', { name: 'Printable HTML' })).toBeEnabled()
  expect(screen.getByRole('button', { name: 'PDF' })).toBeEnabled()
  expect(screen.getByRole('button', { name: 'Download selected files' })).toBeEnabled()
})

it('shows the Studio metrics from the pinned pack instead of the job state', async () => {
  const patch: StudioPatch = { country: 'ireland', region: 'dublin', urban_rural: 'urban', source: 'fixture', ops: [] }
  const result: StudioResult = {
    ok: true, mode: 'walk_to_stop', note: 'Job state note', patch,
    score_before: 17, score_after: 25, people_gained: 12, people_lost: 0, n_areas: 1,
    areas: [{ area: 'a', pop: 12, imd_decile: 1, covered_before: false, covered_after: true, delta_people: 12 }],
    deciles: [], reach_available: false, needs_r5py: false, narrative: '',
  }
  request.mockResolvedValue({
    snapshot_id: 'a'.repeat(64),
    filter: { country: 'ireland', region: 'dublin', urban_rural: 'urban', pack: 'current', mode: 'bus' },
    studio: { job_id: 'fixture', score_before: 61, score_after: 77, people_gained: 143, people_lost: 0, note: 'Pinned Studio note' },
    reach: { status: 'missing_data', available: false, median: null, dest_type: 'jobs', cutoff: 45, note: 'No routing' },
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <StudioExport patch={patch} job={{ id: 'fixture', status: 'done', patch }} result={result} pack='current' currentNetwork />
  </QueryClientProvider>)
  fireEvent.click(screen.getByRole('checkbox', { name: /Research pack CSV/ }))
  expect(await screen.findByText('Pinned Studio note')).toBeInTheDocument()
  expect(screen.getByText('143')).toBeInTheDocument()
  expect(screen.queryByText('Job state note')).not.toBeInTheDocument()
})

it('blocks the rejected Studio snapshot until the preview returns a new one', async () => {
  const patch: StudioPatch = { country: 'ireland', region: 'dublin', urban_rural: 'urban', source: 'fixture', ops: [] }
  const result: StudioResult = {
    ok: true, mode: 'walk_to_stop', note: '', patch,
    score_before: 17, score_after: 25, people_gained: 12, people_lost: 0, n_areas: 1,
    areas: [{ area: 'a', pop: 12, imd_decile: 1, covered_before: false, covered_after: true, delta_people: 12 }],
    deciles: [], reach_available: false, needs_r5py: false, narrative: '',
  }
  const source = {
    snapshot_id: 'a'.repeat(64),
    filter: { country: 'ireland', region: 'dublin', urban_rural: 'urban', pack: 'current', mode: 'bus' },
    studio: { job_id: 'fixture', score_before: 17, score_after: 25, people_gained: 12, people_lost: 0 },
    reach: { status: 'missing_data', available: false, median: null, dest_type: 'jobs', cutoff: 45, note: 'No routing' },
  }
  const updated = { ...source, snapshot_id: 'b'.repeat(64), studio: { ...source.studio, people_gained: 34 } }
  request.mockResolvedValueOnce(source).mockResolvedValueOnce(source).mockResolvedValueOnce(updated)
  const fetchExport = vi.fn().mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(new Response('Fresh Studio export'))
  vi.stubGlobal('fetch', fetchExport)
  const createObjectURL = vi.fn(() => 'blob:fresh-studio')
  vi.stubGlobal('URL', class extends URL { static createObjectURL = createObjectURL; static revokeObjectURL = vi.fn() })
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
  const client = new QueryClient()
  const mount = () => render(<QueryClientProvider client={client}>
    <StudioExport patch={patch} job={{ id: 'fixture', status: 'done', patch }} result={result} pack='current' currentNetwork />
  </QueryClientProvider>)
  const view = mount()
  fireEvent.click(screen.getByRole('checkbox', { name: /Research pack CSV/ }))
  await screen.findByText('12')
  const download = () => screen.getByRole('button', { name: 'Download selected files' })
  fireEvent.click(download())
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2))
  expect(screen.getByText(/Research values changed/)).toBeInTheDocument()
  expect(download()).toBeDisabled()
  expect(createObjectURL).not.toHaveBeenCalled()
  await screen.findByRole('button', { name: 'Retry research evidence' })
  view.unmount()
  mount()
  fireEvent.click(screen.getByRole('checkbox', { name: /Research pack CSV/ }))
  expect(download()).toBeDisabled()
  const retry = await screen.findByRole('button', { name: 'Retry research evidence' })
  fireEvent.click(retry)
  expect(await screen.findByText('34')).toBeInTheDocument()
  expect(fetchExport).toHaveBeenCalledTimes(1)
  fireEvent.click(download())
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1))
  expect(fetchExport.mock.calls.map(([url]) => {
    const params = new URL(url, 'http://localhost').searchParams
    return [params.get('studio_job'), params.get('snapshot_id')]
  })).toEqual([['fixture', source.snapshot_id], ['fixture', updated.snapshot_id]])
})
