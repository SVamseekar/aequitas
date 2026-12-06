import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { useState } from 'react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ProvenancePanel } from '../ProvenancePanel'
const request = vi.hoisted(() => vi.fn().mockResolvedValue({ metric_id: 'gini_national', value: 0.2, formula: 'Country fixture formula', inputs: { weighting: 'Country population' }, source_files: ['Ireland source'] }))
vi.mock('@/api/client', () => ({ fetchJson: request }))
describe('Provenance scope', () => {
  it('focuses an accessible drawer, closes with Escape and returns focus to the trigger', async () => {
    function Harness() {
      const [open, setOpen] = useState(false)
      return <><button onClick={() => setOpen(true)}>Open evidence</button>{open && <ProvenancePanel metricId='gini_national' onClose={() => setOpen(false)} />}</>
    }
    render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/app/ireland/equity']}><Routes><Route path='/app/:country/equity' element={<Harness />} /></Routes></MemoryRouter></QueryClientProvider>)
    const opener = screen.getByRole('button', { name: 'Open evidence' })
    opener.focus(); fireEvent.click(opener)
    expect(await screen.findByRole('dialog', { name: 'Data provenance' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Close provenance panel' })).toHaveFocus()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(opener).toHaveFocus()
  })
  it('requests country and pack provenance and identifies its national scope', async () => {
    render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/app/ireland/equity?pack=2026-08-13&region=cork']}><Routes><Route path='/app/:country/equity' element={<ProvenancePanel metricId='gini_national' onClose={() => {}} />} /></Routes></MemoryRouter></QueryClientProvider>)
    await screen.findByText('Ireland source')
    expect(screen.getByText('0.2000')).toBeInTheDocument()
    expect(screen.getByText('Country population')).toBeInTheDocument()
    expect(request.mock.calls.at(-1)![1]).toEqual({ country: 'ireland', pack: '2026-08-13' })
    expect(screen.getByText(/Regional exhibits may use a different denominator/i)).toBeTruthy()
  })
})

it('shows unavailable-only inputs with their stored reasons, including nested inputs', async () => {
  request.mockResolvedValueOnce({ metric_id: 'gini_national', value: null, source_files: [], inputs: {
    unavailable: { weighting: 'No census weights were supplied.' },
    observations: { count: 0, unavailable: { denominator: 'No matched population denominator.' } },
  } })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={['/app/france/equity']}>
    <Routes><Route path="/app/:country/equity" element={<ProvenancePanel metricId="gini_national" onClose={() => {}} />} /></Routes>
  </MemoryRouter></QueryClientProvider>)
  const dialog = screen.getByRole('dialog', { name: 'Data provenance' })
  await within(dialog).findByText('Input values')
  const weighting = within(dialog).getByText('weighting')
  expect(within(weighting.parentElement!).getByRole('definition')).toHaveTextContent('No census weights were supplied.')
  const denominator = within(dialog).getByText('denominator')
  expect(within(denominator.parentElement!).getByRole('definition')).toHaveTextContent('No matched population denominator.')
})

it.each(['england', 'netherlands', 'ireland', 'france'])('keeps a missing %s provenance input and the pack verification distinct', async country => {
  request.mockResolvedValueOnce({ metric_id: 'gini_national', value: null, inputs: { observed: 0, suppressed: null }, source_files: [] })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={[`/app/${country}/equity?pack=archive&region=all&urban_rural=rural&mode=all`]}><Routes><Route path='/app/:country/equity' element={<ProvenancePanel metricId='gini_national' onClose={() => {}} />} /></Routes></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('Verification pending')).toBeInTheDocument()
  expect(await screen.findByText('The provenance record does not supply this metric value.')).toBeInTheDocument()
  expect(screen.getByText('The provenance record does not supply this input.')).toBeInTheDocument()
  expect(screen.getByText('0')).toBeInTheDocument()
})
