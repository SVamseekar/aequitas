import { useQuery } from '@tanstack/react-query'
import { fetchJson } from '@/api/client'
import type { ReachResult, ScoreResponse, SectionsResponse } from '@/api/types'
import { reachRequestFailure } from '@/components/reach/reachEvidence'
import type { CompareSide } from '@/lib/compareData'

export function useCompareSide(region: string, urbanRural: string, country: string, pack: string, mode: string, enabled: boolean) {
  return useQuery({
    queryKey: ['compare-side', country, region, urbanRural, pack, mode],
    queryFn: async (): Promise<CompareSide> => {
      const context = { region, urban_rural: urbanRural, country, ...(pack ? { pack } : {}), ...(country === 'netherlands' ? { mode } : {}) }
      const [access, service, score, reach, equity] = await Promise.all([
        fetchJson<SectionsResponse>('/sections', { ...context, dimension: 'accessibility' }),
        fetchJson<SectionsResponse>('/sections', { ...context, dimension: 'service_quality' }),
        fetchJson<ScoreResponse>('/score', context),
        fetchJson<ReachResult>('/reach', { ...context, dest_type: 'jobs', cutoff: '45' })
          .then(data => ({ data }))
          .catch((error: unknown) => ({ failure: reachRequestFailure(error instanceof Error ? error : new Error()) })),
        fetchJson<SectionsResponse>('/sections', { ...context, dimension: 'equity' }),
      ])
      return { access, service, score, reach, equity }
    },
    staleTime: 60_000,
    retry: 1,
    enabled,
  })
}
