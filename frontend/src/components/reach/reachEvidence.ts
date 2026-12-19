import { queryOptions } from '@tanstack/react-query'
import { fetchJson } from '@/api/client'
import type { FieldState, ReachBandsResponse, ReachResponse, ReachStatus } from '@/api/types'
import { missingEvidence } from '@/components/evidence/evidenceFields'
import type { CountryCode } from '@/lib/constants'

export const reachGeography = {
  england: { areaNoun: 'LSOAs', indexLabel: 'IMD' },
  ireland: { areaNoun: 'Small Areas', indexLabel: 'HP' },
  netherlands: { areaNoun: 'buurten', indexLabel: 'SES-WOA' },
  france: { areaNoun: 'IRIS', indexLabel: 'F-EDI' },
} satisfies Record<CountryCode, { areaNoun: string; indexLabel: string }>

export const reachStatusLabel: Record<ReachStatus, string> = {
  available: 'Available',
  partial: 'Partial',
  mixed_snapshot: 'Mixed snapshots',
  invalid_snapshot: 'Invalid snapshot',
  missing_data: 'Missing data',
  empty_scope: 'Empty scope',
  mode_unavailable: 'Mode unavailable',
  classification_unavailable: 'Classification unavailable',
}

export function reachQuery(country: string, region: string, urbanRural: string, pack: string,
  mode: string, destType: string, cutoff: number) {
  return queryOptions({
    queryKey: ['reach', country, region, urbanRural, destType, cutoff, pack, mode],
    queryFn: () => fetchJson<ReachResponse>('/reach', {
      country, region, urban_rural: urbanRural, dest_type: destType, cutoff: String(cutoff),
      ...(pack ? { pack } : {}), ...(mode === 'all' ? { mode } : {}),
    }),
    staleTime: Infinity,
    retry: false,
  })
}

export function snapshotRejected(status?: ReachStatus) {
  return status === 'mixed_snapshot' || status === 'invalid_snapshot'
}

export function populationWithAreaStopShare(bands: ReachBandsResponse): FieldState {
  const share = bands.population_with_area_stop_share
  return share == null ? missingEvidence(bands.population_with_area_stop_reason ?? bands.empty_reason ?? undefined)
    : { state: 'value', value: share * 100 }
}

export function reachStatus(data?: ReachResponse): ReachStatus {
  return data?.status ?? (data?.available ? 'available' : 'missing_data')
}

export function reachField(data: ReachResponse | undefined, key: 'median' | 'n_areas'): FieldState {
  const value = data?.[key]
  if (!data || (key === 'median' && !data.available) || snapshotRejected(data.status)
    || typeof value !== 'number' || !Number.isFinite(value)) {
    return missingEvidence(key === 'n_areas' ? 'No covered-origin count is available for this selection.'
      : data?.note ?? 'No stored travel-time counts match this selection.')
  }
  if (key === 'median' && data.status === 'partial') {
    return {
      state: 'partial', value, low: null, high: null,
      reason: data.note ?? 'Only some matching origins have travel-time counts.',
    }
  }
  return { state: 'value', value }
}

export function reachRequestFailure(error: Error) {
  const historical = 'status' in error && error.status === 400 && /historical|current network only/i.test(error.message)
  return {
    status: historical ? 'historical_scope' : 'request_error',
    label: historical ? 'Historical network' : 'Request failed',
    reason: historical ? 'Historical travel-time counts are unavailable.' : 'Travel-time counts could not be loaded for this request.',
  } as const
}
