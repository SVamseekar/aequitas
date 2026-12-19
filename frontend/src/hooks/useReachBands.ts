import { useQuery } from '@tanstack/react-query'
import { fetchJson } from '@/api/client'
import type { DashboardResponses } from '@/api/types'

export function useReachBands(region: string, urbanRural: string, country: string, pack: string, mode: string) {
  return useQuery({
    queryKey: ['reach-bands', country, region, urbanRural, pack, mode],
    queryFn: () => fetchJson<DashboardResponses['/reach/bands']>('/reach/bands', {
      country, region, urban_rural: urbanRural, mode, ...(pack ? { pack } : {}),
    }),
    staleTime: Infinity,
  })
}
