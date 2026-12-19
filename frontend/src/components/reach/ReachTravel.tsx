import { useQueries } from '@tanstack/react-query'
import { useId } from 'react'
import { useSearchParams } from 'react-router'
import { useFilters } from '@/api/hooks'
import { EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { regionsForCountry } from '@/lib/constants'
import { REACH_CUTOFFS, REACH_DESTINATIONS, reachSelection } from '@/lib/reach'
import { ReachControls } from './ReachControls'
import { ReachHistogram } from './ReachPlot'
import { reachField, reachQuery, reachRequestFailure, reachStatus, reachStatusLabel, snapshotRejected } from './reachEvidence'

const combinations = REACH_DESTINATIONS.flatMap(destination =>
  REACH_CUTOFFS.map(minutes => ({ destination, minutes })),
)

export function ReachTravel({ areaNoun }: { areaNoun: string }) {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const [params, setParams] = useSearchParams()
  const rejectionId = useId()
  const { dest, cutoff } = reachSelection(params)
  const queries = useQueries({ queries: combinations.map(({ destination, minutes }) =>
    reachQuery(country, region, urbanRural, pack, mode, destination.id, minutes)) })
  const selected = queries[combinations.findIndex(item => item.destination.id === dest.id && item.minutes === cutoff)]
  const data = selected.data
  const status = reachStatus(data)
  const sharedRejection = snapshotRejected(data?.status) && queries.every(
    query => query.data?.status === data?.status && query.data?.note === data?.note,
  )
  const median = reachField(data, 'median')
  const coveredOrigins = reachField(data, 'n_areas')
  const select = (destination: string, minutes: number) => {
    const next = new URLSearchParams(params)
    next.set('dest', destination)
    next.set('cutoff', String(minutes))
    setParams(next)
  }
  const geographies = data?.geographies.map(code => regionsForCountry(country).find(item => item.code === code)?.name ?? code)
  const failure = selected.error && reachRequestFailure(selected.error)

  return <>
    <ReachControls />
    <div className='reach-travel-layout'>
      <section className='app-panel'>
        <h2>Availability by destination and travel time</h2>
        <p>Median reachable destination count per origin, including zero-count origins.</p>
        {sharedRejection && <p id={rejectionId} className='reach-notice'><strong>{reachStatusLabel[status]}</strong>{data?.note && <> · <span>{data.note}</span></>}</p>}
        <div className='reach-table-scroll'>
          <table aria-label='Destination availability' className='reach-matrix'>
            <thead><tr><th scope='col'>Destination</th>{REACH_CUTOFFS.map(minutes => <th scope='col' key={minutes}>{minutes} minutes</th>)}</tr></thead>
            <tbody>{REACH_DESTINATIONS.map((destination, i) => <tr key={destination.id}>
              <th scope='row'>{destination.label}</th>
              {REACH_CUTOFFS.map((minutes, j) => {
                const query = queries[i * REACH_CUTOFFS.length + j]
                const field = reachField(query.data, 'median')
                const cellStatus = reachStatus(query.data)
                const label = query.isPending ? 'Loading…' : query.error ? reachRequestFailure(query.error).label
                  : field.state === 'null' ? query.data?.status ? reachStatusLabel[cellStatus] : 'Unavailable' : null
                const buttonLabel = `${destination.label} · ${minutes} minutes · ${label ?? ('value' in field ? String(field.value) : '')}${field.state === 'partial' ? ' · Partial' : ''}`
                const reason = !sharedRejection && (query.error ? reachRequestFailure(query.error).reason
                  : 'reason' in field && !query.isPending ? field.reason : undefined)
                const reasonId = `${rejectionId}-${i}-${j}`
                return <td key={minutes}>
                  <button type='button' aria-label={buttonLabel} aria-describedby={sharedRejection ? rejectionId : reason ? reasonId : undefined}
                    aria-pressed={dest.id === destination.id && cutoff === minutes} onClick={() => select(destination.id, minutes)}>
                    <strong>{label ?? <EvidenceValue field={field.state === 'partial' && field.value !== null
                      ? { state: 'value', value: field.value } : field} />}</strong>
                    {cellStatus === 'partial' && <small>Partial</small>}
                    {query.data?.n_areas != null && field.state !== 'null' && <small>n = {query.data.n_areas.toLocaleString('en-GB')}</small>}
                  </button>
                  {reason && <span id={reasonId} className='sr-only'>{reason}</span>}
                </td>
              })}
            </tr>)}</tbody>
          </table>
        </div>
        <p>Employment points are a proxy, not total accessible jobs. GP and school counts use their own destination inventories.</p>
        <div className='reach-method'><h3>Geographic coverage</h3><p>{geographies?.length ? `Computed geographies: ${geographies.join(', ')}.` : 'No computed geographies are available for this configuration.'} A national selection describes computed origins only.</p><p>Stop proximity at 400 m is separate from walk + public transport travel times. No isochrone is inferred from these counts.</p></div>
      </section>
      <section className='app-panel'>
        <h2>Selected configuration</h2><p>{dest.unit} within {cutoff} minutes</p>
        {selected.isPending ? <FieldValue status='loading' reason='Loading selected travel times…' />
          : failure?.status === 'historical_scope' ? <p className='reach-notice'>{failure.reason}</p>
          : failure ? <div><p><FieldValue status='error' reason={failure.reason} /></p>
            <button type='button' className='app-panel-button' onClick={() => {
              queries.forEach(query => { if (query.error) void query.refetch() })
            }}>Retry travel times</button></div>
          : median.state === 'null' ? sharedRejection
            ? <p className='reach-notice'>Unavailable · {reachStatusLabel[status]}</p>
            : <p className='reach-notice'><strong>{reachStatusLabel[status]}</strong> · <EvidenceValue field={median} /></p>
          : data && <>
            <p className='reach-big-number'><EvidenceValue field={median} /><small>Median destination count</small></p>
            {median.state === 'value' && data.note && <p>{data.note}</p>}
            <h3>Covered origins: <EvidenceValue field={coveredOrigins} unit={areaNoun} /></h3>
            <p>Computed origins in the selected scope, including those with zero reachable destinations.</p>
            <div className='reach-method'><h3>Distribution across {areaNoun}</h3>
              <ReachHistogram rows={data.histogram} unit={dest.unit} areaNoun={areaNoun} />
            </div>
            {data.ranked.length > 0 && <EvidenceTable name='Highest reachable destination counts' columns={[areaNoun, 'Destinations']}>
              {data.ranked.map(row => <tr key={row.lsoa}><th scope='row'>{row.lsoa}</th>
                <td><EvidenceValue field={{ state: 'value', value: row.value }} /></td></tr>)}
            </EvidenceTable>}
          </>}
      </section>
    </div>
  </>
}
