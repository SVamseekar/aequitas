import { skipToken, useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { fetchJson } from '@/api/client'
import type { DashboardResponses, PacksResponse, ResearchScope } from '@/api/types'
import { useAuth } from '@/contexts/AuthContext'
import type { CountryCode } from './constants'

type ResearchPack = DashboardResponses['/export/pack.json']
type ResearchSelection = Omit<ResearchScope, 'pack' | 'mode'> & Partial<Pick<ResearchScope, 'pack'>> & { mode?: string }
export type ResearchFormat = 'csv' | 'html' | 'pdf'

export function researchContext(scope: ResearchSelection, destination = 'jobs', cutoff = 45, studioJob?: string) {
  const { country, region, urban_rural, pack } = scope
  const mode: ResearchScope['mode'] = scope.mode === 'all' ? 'all' : 'bus'
  return { country, region, urban_rural, mode, dest_type: destination, cutoff: String(cutoff),
    ...(pack ? { pack } : {}), ...(studioJob ? { studio_job: studioJob } : {}) }
}

export function researchDownloadParams(context: ReturnType<typeof researchContext>, data: ResearchPack | undefined) {
  const params = new URLSearchParams(context)
  if (data) params.set('snapshot_id', data.snapshot_id)
  return params
}

export function useResearchPack(context: ReturnType<typeof researchContext>, enabled: boolean) {
  const { user, activeTenant } = useAuth()
  const owner = context.studio_job ? [user?.id, activeTenant?.id] : null
  const queryKey = ['research-pack', context, owner]
  const rejectedKey = ['rejected-research-snapshots', context, owner]
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey,
    queryFn: () => fetchJson<ResearchPack>('/export/pack.json', context),
    enabled, retry: false, staleTime: Infinity,
  })
  const { data: rejected } = useQuery<readonly string[]>({ queryKey: rejectedKey, queryFn: skipToken })
  const [downloading, setDownloading] = useState(false)
  const downloadInProgress = useRef(false)
  const snapshot = query.data?.snapshot_id
  const snapshotRejected = snapshot !== undefined && (rejected?.includes(snapshot) ?? false)
  const canDownload = enabled && !query.isError && !query.isFetching && !snapshotRejected
    && researchScopeMatches(query.data, context)

  async function download(format: ResearchFormat, filename: string) {
    if (!canDownload || !snapshot || downloadInProgress.current
      || queryClient.getQueryData<readonly string[]>(rejectedKey)?.includes(snapshot)) return
    downloadInProgress.current = true
    setDownloading(true)
    try {
      const search = researchDownloadParams(context, query.data)
      const response = await fetch(`/api/export/pack.${format}?${search}`, { credentials: 'include' })
      if (response.status === 409) {
        queryClient.setQueryData<readonly string[]>(rejectedKey, previous => [...(previous ?? []), snapshot])
        await queryClient.invalidateQueries({ queryKey, exact: true })
        return
      }
      if (!response.ok) throw new Error(`Research ${format.toUpperCase()} could not be downloaded (${response.status}).`)
      const href = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = href
      link.download = filename
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(href), 1000)
    } finally {
      downloadInProgress.current = false
      setDownloading(false)
    }
  }

  const changeNotice = rejected?.length
    ? 'Research values changed. Review the refreshed preview before downloading again.' : null
  return { ...query, canDownload, changeNotice, download, downloading, snapshotRejected }
}

export function researchScopeMatches(data: ResearchPack | undefined, context: ReturnType<typeof researchContext>) {
  if (!data || !/^[0-9a-f]{64}$/.test(data.snapshot_id)) return false
  const { filter, reach } = data
  return filter.country === context.country && filter.region === context.region && filter.urban_rural === context.urban_rural
    && filter.mode === context.mode && filter.pack === (context.pack ?? null)
    && reach.dest_type === context.dest_type && String(reach.cutoff) === context.cutoff
    && (data.studio?.job_id ?? undefined) === context.studio_job
}

export function researchUnavailable(country: CountryCode, pack: string, mode: string, packs: PacksResponse | undefined): string | null {
  if (mode === 'all' && country !== 'netherlands' && country !== 'france') return 'An all-mode research pack is unavailable for this selection.'
  if (!['', 'current', 'latest'].includes(pack.toLowerCase())
    && !packs?.[country]?.dates.some(row => row.current && (row.pack_id === pack || row.as_of === pack))) {
    return 'The selected network is not registered as current. Historical research packs are unavailable.'
  }
  return null
}
