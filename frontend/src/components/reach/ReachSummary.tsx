import type { ReachResponse } from '@/api/types'
import { EvidenceDetails } from '@/components/evidence/EvidenceBlocks'
import { REACH_DESTINATIONS } from '@/lib/reach'
import { reachField, reachStatus, reachStatusLabel } from './reachEvidence'

export function ReachSummary({ data }: { data: ReachResponse }) {
  const destination = REACH_DESTINATIONS.find(item => item.id === data.dest_type)
  const median = reachField(data, 'median')
  const count = reachField(data, 'n_areas')
  return <>
    <p>{destination?.unit ?? data.dest_type}{data.cutoff ? ` · ${data.cutoff} minutes` : ''}</p>
    <p>{reachStatusLabel[reachStatus(data)]}</p>
    <EvidenceDetails metrics={[
      { label: 'Median destinations', field: median },
      { label: 'Covered origins', field: count },
    ]} />
    {median.state === 'value' && data.note && <p>{data.note}</p>}
  </>
}
