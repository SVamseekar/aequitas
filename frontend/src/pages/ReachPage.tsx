import { Link, useSearchParams } from 'react-router'
import { useFilters } from '@/api/hooks'
import { useReachBands } from '@/hooks/useReachBands'
import { AREA_TYPES, COUNTRIES, regionsForCountry } from '@/lib/constants'
import { filterSentence } from '@/lib/scoreFormat'
import { isLondonRural } from '@/lib/uniqueExhibits'
import { BriefingActions } from '@/components/shared/BriefingActions'
import { ReachBands } from '@/components/reach/ReachBands'
import { ReachTravel } from '@/components/reach/ReachTravel'
import { reachGeography } from '@/components/reach/reachEvidence'
import { ReachExport } from '@/components/reach/ReachExport'

const views = [{ id: 'bands', label: 'Bands' }, { id: 'deprivation', label: 'Deprivation' }, { id: 'travel-time', label: 'Travel time' }, { id: 'export', label: 'Export' }]
export default function ReachPage() {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const [params] = useSearchParams()
  const view = views.find(item => item.id === params.get('view')) ?? views[0]
  const countryName = COUNTRIES.find(item => item.code === country)?.name ?? country
  const regionName = regionsForCountry(country).find(item => item.code === region)?.name ?? region
  const areaName = AREA_TYPES.find(item => item.code === urbanRural)?.name ?? urbanRural
  const place = filterSentence(regionName, areaName)
  const { areaNoun, indexLabel } = reachGeography[country]
  const exportParams = new URLSearchParams(params); exportParams.set('view', 'export')
  return <div className={`reach-page reach-view-${view.id}`} data-testid='reach-page'>
    <div className='reach-heading'><div><h1>Reach: {view.label === 'Travel time' ? 'travel time to key destinations' : view.label === 'Export' ? 'research export' : view.label}</h1><p>{countryName} · {place} · access / service classification</p></div><div className='flex gap-2'><BriefingActions /><Link className='app-panel-button reach-primary' to={{ search: `?${exportParams}` }}>Export briefing</Link></div></div>
    <nav className='evidence-tabs' aria-label='Reach views'>{views.map(item => { const next = new URLSearchParams(params); next.set('view', item.id); return <Link key={item.id} to={{ search: `?${next}` }} aria-current={view.id === item.id ? 'page' : undefined}>{item.label}</Link> })}</nav>
    <p className='reach-disclaimer'>Not official PTAL. Stop proximity, service bands and travel-time destination counts measure different things.</p>
    {view.id === 'travel-time' ? <ReachTravel areaNoun={areaNoun} /> : view.id === 'export' ? <ReachExport />
      : isLondonRural(region, urbanRural) ? <p className='reach-notice'>London has no rural LSOAs under the official urban/rural classification.</p>
      : <BandView key={`${country}-${region}-${urbanRural}-${pack}-${mode}`} view={view.id} areaNoun={areaNoun} indexLabel={indexLabel} />}
  </div>
}


function BandView({ view, areaNoun, indexLabel }: { view: string; areaNoun: string; indexLabel: string }) {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const bands = useReachBands(region, urbanRural, country, pack, mode)
  if (bands.isLoading) return <p className='app-panel' role='status'>Loading reach classifications…</p>
  if (bands.error) return <div className='app-panel' role='alert'>
    <p>Bands could not be loaded for this request. Band classifications use the current network.</p>
    <button type='button' className='app-panel-button' onClick={() => void bands.refetch()}>Retry reach bands</button>
  </div>
  if (!bands.data || bands.data.empty) return <p className='reach-notice'>{bands.data?.empty_reason ?? 'No band classifications are stored for this selection.'}</p>
  return <ReachBands data={bands.data} view={view} areaNoun={areaNoun} indexLabel={indexLabel} />
}
