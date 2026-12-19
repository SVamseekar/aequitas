import { cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { MetricsTicker } from '../MetricsTicker'

const scope = vi.hoisted(() => ({ country: 'england', region: 'all', urbanRural: 'rural', pack: 'archive', mode: 'all' }))
vi.mock('@/api/hooks', () => ({
  useFilters: () => scope,
  useOps: () => ({ data: { empty: true, empty_reason: 'No collector observations in this fixture.' } }),
  usePackDates: () => ({ data: { [scope.country]: { dates: [{ pack_id: 'archive', as_of: '2026-01-01' }] } } }),
}))

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

it.each(['england', 'netherlands', 'ireland', 'france'])('uses the %s dated ticker scope and distinguishes zero from unavailable', async country => {
  scope.country = country
  const fetcher = vi.fn().mockResolvedValue({ ok: true, json: async () => [
    { key: 'network_date', label: 'Network', sub: 'network date', value: '2026-12-01' },
    { key: 'gini', label: 'Gini', sub: 'service inequality', value: '0.0000' },
    { key: 'palma', label: 'Palma ratio', sub: 'service ratio', value: null },
  ] })
  vi.stubGlobal('fetch', fetcher)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MetricsTicker /></QueryClientProvider>)
  await screen.findByText('0.0000')
  const ticker = screen.getByRole('region', { name: 'Scoped headline metrics' })
  expect(ticker).toHaveTextContent('2026-01-01')
  expect(ticker).not.toHaveTextContent('2026-12-01')
  expect(ticker).toHaveTextContent('0.0000')
  expect(ticker).toHaveTextContent('The selected scope does not supply this ticker value.')
  expect(fetcher.mock.calls[0][0]).toContain(`country=${country}&pack=archive`)
})
