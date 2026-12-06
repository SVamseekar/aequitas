import { lazy, Suspense } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useFilters } from '@/api/hooks'
import type { FieldState, ReachBandsResponse } from '@/api/types'
import { EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { missingEvidence } from '@/components/evidence/evidenceFields'
import { downloadReachCsv } from '@/lib/reach'
import { ReachHeatmap } from './ReachPlot'
import { populationWithAreaStopShare } from './reachEvidence'

const ChoroplethMap = lazy(() => import('@/components/charts/ChoroplethMap'))
const format = (value: number) => value.toLocaleString('en-GB')
const decile = (rank: number | null): rank is number => rank != null && rank >= 1 && rank <= 10
const observed = (value: number | null, reason?: string | null): FieldState =>
  value == null ? missingEvidence(reason ?? undefined) : { state: 'value', value }

export function ReachBands({ data, view, areaNoun, indexLabel }: { data: ReachBandsResponse; view: string; areaNoun: string; indexLabel: string }) {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const [params, setParams] = useSearchParams()
  const allCells = params.get('cells') === 'all'
  const toggleCells = () => { const next = new URLSearchParams(params); if (allCells) next.delete('cells'); else next.set('cells', 'all'); setParams(next) }
  const tableParams = new URLSearchParams(params); tableParams.set('view', 'deprivation'); tableParams.set('cells', 'all')
  const travelParams = new URLSearchParams(params); travelParams.set('view', 'travel-time')
  const context = [country, region, urbanRural, pack || 'current', mode]
  const linked = data.people_by_band_decile.flatMap(row =>
    row.band > 0 && decile(row.imd_decile) && row.people != null
      ? [{ ...row, imd_decile: row.imd_decile, people: row.people }] : [],
  )
  const unlinked = data.people_by_band_decile.filter(row => !decile(row.imd_decile))
  const classified = data.band_totals.filter(row => row.band > 0)
  const lowestBands = classified.filter(row => row.band <= 2)
  const missingPeople = lowestBands.find(row => row.people == null)
  const lowest = missingPeople ? missingEvidence(missingPeople.people_reason ?? undefined)
    : classified.length ? observed(lowestBands.reduce((total, row) => total + (row.people ?? 0), 0))
    : missingEvidence('No classified band totals are stored.')
  const share = observed(data.pct_worst_two, data.pct_worst_two_reason ?? 'No classified population is stored for this share.')
  const bandName = (band: number) => band === 0 ? 'Unavailable' : `Band ${band}`
  const exportCells = () => downloadReachCsv('aequitas-reach-band-deciles.csv', [
    'country', 'region', 'area', 'network', 'mode', 'band', 'deprivation_decile', 'people', 'areas',
    'deprivation_decile_reason', 'people_reason',
  ], data.people_by_band_decile.map(row => [...context, row.band, row.imd_decile, row.people, row.n_areas,
    decile(row.imd_decile) ? null : 'No linked deprivation decile.', row.people_reason]))
  const exportRegions = () => downloadReachCsv('aequitas-reach-regional-data.csv', [
    'country', 'region', 'area', 'network', 'mode', 'area_code', 'area_name', 'metric', 'value', 'reason',
  ], data.map.data.map(row => [...context, row.area_code, row.area_name, data.map.metric_label, row.value, row.value_reason]))
  if (view === 'deprivation') return <>
    <section className='app-panel'><h2>Population by reach band and {indexLabel} decile</h2><p>People in each reach band and deprivation decile. Decile 1 = most deprived within this country.</p>
      {linked.length ? <ReachHeatmap rows={linked} indexLabel={indexLabel} /> : <p className='reach-notice'>No linked population values are available to plot for this scope.</p>}
      {unlinked.length > 0 && <p>{format(unlinked.reduce((sum, row) => sum + row.n_areas, 0))} areas have no linked deprivation decile. Their counts remain in the table and download.</p>}
    </section>
    <section className='app-panel mt-3'><div className='reach-section-heading'><div><h2>All cells: people and {areaNoun}</h2><p>Population and area counts for every stored band × decile observation.</p></div><button type='button' className='app-panel-button' data-testid='band-decile-toggle' aria-expanded={allCells} onClick={toggleCells}>{allCells ? 'Hide all cells' : 'All cells'}</button></div>
      {allCells && <EvidenceTable name='All reach band and deprivation cells' columns={['Band', `${indexLabel} decile`, 'People', areaNoun]}>
        {data.people_by_band_decile.map(row => <tr key={`${row.band}-${row.imd_decile}`}>
          <th scope='row'>{bandName(row.band)}</th>
          <td><EvidenceValue field={decile(row.imd_decile) ? observed(row.imd_decile) : missingEvidence('No linked deprivation decile.')} /></td>
          <td><EvidenceValue field={observed(row.people, row.people_reason)} /></td>
          <td>{format(row.n_areas)}</td>
        </tr>)}
      </EvidenceTable>}
      <p>Absent cells are unavailable; observed zero counts remain zero. Band 1 is lowest, band 6 highest.</p>
    </section>
    <div className='reach-source-footer'><p>Deprivation: {indexLabel} · in-country ranks only.<br />Classification: {data.mode === 'mixed' ? 'mixed travel-time and service bands' : data.mode.replace('_', ' ')}</p><button type='button' className='app-panel-button' onClick={exportCells} disabled={!data.people_by_band_decile.length}>Download detailed table</button></div>
  </>
  return <>
    <div className='reach-mobile-bands'>
      <nav className='reach-mobile-view-tabs' aria-label='Mobile band views'><span aria-current='page'>Summary</span><Link to={{ search: `?${tableParams}` }}>Table</Link></nav>
      <section className='app-panel'><h2>People in lowest two reach bands</h2><p>{data.mode === 'mixed' ? 'Mixed service / travel-time methods in this pack' : 'Stored reach classification for this pack'}</p><strong className='reach-mobile-percentage'><EvidenceValue field={share} unit='%' digits={1} /></strong><p className='reach-mobile-people'><EvidenceValue field={lowest} unit='people' /></p></section>
      <section className='app-panel'><h2>{data.mode === 'travel_time' ? 'Travel-time band meaning' : 'Service-band meaning'}</h2>{data.band_totals.map(row => <div className='reach-mobile-band-row' key={row.band}><strong>{bandName(row.band)}</strong><span>{row.label.replace(/^\d\s*[—–-]\s*/, '')}</span></div>)}<details><summary>Classification methods</summary><p>{data.formula}</p></details></section>
      <section className='app-panel'><h2>Travel times to key destinations</h2><p>Computed destination counts only, with geographic coverage shown separately.</p><Link className='app-panel-button mt-3' to={{ search: `?${travelParams}` }}>Travel time analysis</Link></section>
    </div>
    <div className='reach-desktop-bands'>
    <div className='reach-stat-cards'>
      <section className='app-panel'><h2>People in lowest two bands</h2><strong><EvidenceValue field={lowest} /></strong><p><EvidenceValue field={share} unit='% of the classified population' digits={1} /></p></section>
      <section className='app-panel'><h2>Total {areaNoun}</h2><strong>{format(data.n_areas)}</strong><p>Areas in this filter</p></section>
      <section className='app-panel'><h2>Reach classification</h2><strong className='reach-classification'>{data.mode === 'mixed' ? 'Mixed classification' : data.mode === 'travel_time' ? 'Travel-time bands' : 'Service bands'}</strong><p>{data.mode === 'mixed' ? data.n_travel_time == null ? 'Travel-time and service classifications coexist.' : `${data.n_travel_time.toLocaleString('en-GB')} travel-time areas; other areas use service bands.` : 'Uses the stored classification for this scope.'}</p></section>
      <section className='app-panel'><h2>Band meaning</h2><p>1 = lowest reach<br />6 = highest reach</p><p>Not official PTAL.</p></section>
    </div>
    <div className='reach-bands-layout'>
      <section className='app-panel'><h2>{data.map.metric_label ?? 'Reach bands by area'}</h2><p>{data.map.metric_label?.includes('%') ? 'Percent of people in access / service classification bands 1–2' : 'Stored reach classification for the selected geography'}</p>
        {data.map.data.length ? <Suspense fallback={<p role='status'>Loading band map…</p>}><ChoroplethMap className='reach-map' chartData={{ ...data.map, ...(data.map.metric_label?.includes('%') ? { color_mode: 'reach_rate' } : {}), type: 'choropleth', title: 'Reach classification by area' }} /></Suspense> : <p className='reach-notice' data-testid='map-unavailable'>No map areas match this filter — the band totals still apply.</p>}
        {data.map.data.length > 0 && <details><summary>Band map data</summary>
          <EvidenceTable name='Band map data' columns={['Area', data.map.metric_label ?? 'Classification']}>
            {data.map.data.map(row => <tr key={row.area_code}><th scope='row'>{row.area_name}</th>
              <td><EvidenceValue field={observed(row.value, row.value_reason)} /></td></tr>)}
          </EvidenceTable>
        </details>}
        {data.map.metric_label?.includes('%') && <div className='reach-map-legend' aria-label='Percent of people in bands 1–2'><span>0%</span><i /><span>50%+</span><small>People in bands 1–2 · lower is better</small></div>}
      </section>
      <aside className='app-panel'><h2>About this map</h2><p data-testid='reach-narrative'>{data.narrative}</p><p>{data.unmatched_note}</p>
        <div className='reach-method'><h3>Classification and sources</h3><p>{data.map_aggregation}</p><details><summary>How bands are assigned</summary><p>{data.formula}</p>{data.mode === 'mixed' && <p>Travel-time bands use actual 15/30/45-minute destination counts. These are not all service classifications.</p>}<p>{data.hansen_note}</p><p>Population in areas with a stop <EvidenceValue field={populationWithAreaStopShare(data)} unit='%' /></p></details></div>
        <button type='button' className='app-panel-button mt-3' disabled={!data.map.data.length} onClick={exportRegions}>Download regional data</button>
      </aside>
    </div>
    <section className='app-panel mt-3'><h2>People by reach band</h2><div className='reach-band-totals'>{data.band_totals.map(row => <div key={row.band}><span>{bandName(row.band)}</span><strong><EvidenceValue field={observed(row.people, row.people_reason)} /></strong><small>{format(row.n_areas)} {areaNoun}</small></div>)}</div></section>
    </div>
  </>
}
