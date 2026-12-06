import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router'
import { ChartInsights } from '@/components/dimension/ChartInsights'
import { useFilters } from '@/api/hooks'
import { AREA_TYPES, regionsForCountry } from '@/lib/constants'
import { appPath } from '@/lib/appRoutes'
import { filterSentence } from '@/lib/scoreFormat'
import { reachSelection } from '@/lib/reach'
import { ReachControls } from '@/components/reach/ReachControls'
import { ReachHistogram } from '@/components/reach/ReachPlot'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { reachField, reachGeography, reachQuery, reachRequestFailure, reachStatus, reachStatusLabel } from '@/components/reach/reachEvidence'
import { EvidenceState } from '@/components/shared/EvidenceState'

export function AccessReachPanel() {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const [params] = useSearchParams()
  const { dest, cutoff } = reachSelection(params)
  const query = useQuery(reachQuery(country, region, urbanRural, pack, mode, dest.id, cutoff))
  const data = query.data
  const regionName = regionsForCountry(country).find(item => item.code === region)?.name ?? region
  const areaName = AREA_TYPES.find(item => item.code === urbanRural)?.name ?? urbanRural
  const place = filterSentence(regionName, areaName)
  const { areaNoun } = reachGeography[country]
  const median = reachField(data, 'median')
  const coveredOrigins = reachField(data, 'n_areas')
  const failure = query.error && reachRequestFailure(query.error)
  const bands = new URLSearchParams(params); bands.set('view', 'bands')
  const reach = new URLSearchParams(params); reach.set('view', 'travel-time')
  const heading = dest.id === 'jobs' ? 'Employment destination points' : `${dest.label} destination points`
  if (!query.isPending && !query.error && median.state === 'null') return <div className='access-travel'>
    <EvidenceState kind='unavailable' title={`Unavailable · ${reachStatusLabel[reachStatus(data)]}`} description={median.reason} action={<Link className='app-panel-button' to={{ pathname: appPath(country, 'reach'), search: `?${bands}` }}>View service bands</Link>} />
    <details className='app-panel mt-4'><summary>Change destination or travel-time cutoff</summary><ReachControls segmentedCutoff /></details>
  </div>
  return <div className='access-travel'>
    <section className='app-panel'><h2>Travel time to key destinations</h2><p>R5 counts destination points within walk and public transport travel times from each origin area. Stop proximity at 400 m is a separate measure.</p><ReachControls segmentedCutoff /></section>
    {query.isPending ? <p className='app-panel mt-4'><FieldValue status='loading' reason='Loading selected travel times…' /></p>
      : failure?.status === 'historical_scope' ? <div className='app-panel mt-4'><h2>Historical network</h2><p>{failure.reason}</p></div>
      : failure ? <div className='app-panel mt-4'><h2>Travel times unavailable for this request</h2><p><FieldValue status='error' reason={failure.reason} /></p><button type='button' className='app-panel-button' onClick={() => void query.refetch()}>Retry travel times</button></div>
      : <div className='access-travel-layout'>
      <section className='app-panel'><h2>{heading}</h2><p>Reachable destination points for {place}, within {cutoff} minutes.</p>{data && data.histogram.length > 0 ? <ReachHistogram rows={data.histogram} unit={`${dest.unit} within ${cutoff} minutes`} areaNoun={areaNoun} /> : <p>No histogram observations are stored for this configuration.</p>}</section>
      <aside><section className='app-panel'><h2>Destination points (median origin)</h2><strong><EvidenceValue field={median} /></strong>{median.state === 'value' && data?.note && <p>{data.note}</p>}<p>{dest.unit}. These are destination counts, rather than total accessible jobs or Hansen scores.</p></section>
        <section className='app-panel'><h2>Areas covered by travel-time calculation</h2><strong><EvidenceValue field={coveredOrigins} /></strong><p>{areaNoun} in the computed scope, including origins with zero reachable destinations.</p></section>
        <section className='app-panel'><ChartInsights items={[
          ...(median.state === 'value' && typeof median.value === 'number' ? [`The median computed origin reaches **${median.value.toLocaleString('en-GB')} ${dest.unit}** within **${cutoff} minutes**.`] : []),
          ...(coveredOrigins.state === 'value' && typeof coveredOrigins.value === 'number' ? [`The calculation covers **${coveredOrigins.value.toLocaleString('en-GB')} ${areaNoun}**, including origins with zero reachable destinations.`] : []),
        ]} /><h2>Method and scope</h2><p>Origin-centroid travel times use the stored R5 walk + public transport computation. A national filter describes computed origins only, and does not imply nationwide calculation.</p><p>Employment points may be an area-centroid proxy. No isochrone or uncomputed journey time is inferred.</p><Link className='app-text-link' to={{ pathname: appPath(country, 'reach'), search: `?${reach}` }}>Open all nine configurations in Reach</Link></section>
      </aside>
    </div>}
  </div>
}
