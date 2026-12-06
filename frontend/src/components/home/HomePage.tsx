import { lazy, Suspense, useState, type ReactNode } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { ChevronRight } from 'lucide-react'
import { useFilters, useMapLayer, useOverview, useScore, useSections } from '@/api/hooks'
import { AREA_TYPES, COUNTRIES, regionsForCountry } from '@/lib/constants'
import { appPath, withSearch } from '@/lib/appRoutes'
import { filterSentence } from '@/lib/scoreFormat'
import { OverviewScore } from './OverviewScore'
import { BriefingActions } from '@/components/shared/BriefingActions'
import { coveragePresentation } from '@/lib/coverage'
import {ResearchExport} from './ResearchExport'
import {ProvenancePanel} from '@/components/dimension/ProvenancePanel'
import { EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, missingEvidence, sectionMetric } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { MetricsTicker } from '@/components/layout/MetricsTicker'
import { PackVerification } from '@/components/briefing/PackVerification'
import {EvidenceState} from '@/components/shared/EvidenceState'


const ChoroplethMap = lazy(() => import('@/components/charts/ChoroplethMap'))

export function HomePage() {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const countryName = COUNTRIES.find(c => c.code === country)?.name ?? country
  const regionName = regionsForCountry(country).find(r => r.code === region)?.name ?? region
  const areaName = AREA_TYPES.find(a => a.code === urbanRural)?.name ?? urbanRural
  const overview = useOverview(region, urbanRural, country, pack, mode)
  const score = useScore(region, urbanRural, country, pack, mode)
  const equity = useSections('equity', region, urbanRural, country, pack, mode)
  const service = useSections('service_quality', region, urbanRural, country, pack, mode)
  const map = useMapLayer(region, urbanRural, country, pack, mode, 'coverage')
  const [params] = useSearchParams()
  const [provenance,setProvenance]=useState(false)
  const navigate = useNavigate()
  const place = filterSentence(regionName, areaName)
  const coverageMeaning = coveragePresentation(country)
  const expanded = params.get('view') === 'score'
  const coverageMode = mode === 'all' ? 'All public transport' : 'Bus'
  const link = (slug: string, areaCode?: string) => {
    const next = new URLSearchParams(params)
    if (areaCode) next.set('region', areaCode)
    const destination = withSearch(appPath(country, slug), next.toString())
    const search = new URLSearchParams(destination.search)
    if (next.has('mode')) search.set('mode', mode)
    return { ...destination, search: `?${search}` }
  }
  const londonRural = region === 'E12000007' && urbanRural === 'rural'
  const packMiss = (overview.error as { status?: number } | null)?.status === 404 || (map.error as { status?: number } | null)?.status === 404

  if(params.get('view')==='export')return <ResearchExport key={`${country}:${region}:${urbanRural}:${pack}:${mode}`} />
  if (packMiss) return <EvidenceState kind='unavailable' title='Not available in this pack' description={`Unknown pack ${pack || 'date'} for ${countryName}. This checkout does not silently show the current briefing.`} />
  if (overview.error) return <EvidenceState kind='error' title='Could not load evidence' description='Your country and selected filters are retained.' retry={()=>{void overview.refetch();void map.refetch()}} />
  if (overview.isLoading || map.isLoading) return <div data-testid='home-loading'><h1 className='mb-4'>Loading {countryName} briefing…</h1><div className='h-[520px] app-glass animate-pulse' /></div>

  const components = score.data?.components ?? []
  const component = (id: string) => components.find(entry => entry.id === id)
  const coverage = evidenceField(undefined, 'value', component('pop_within_400m'), 'The selected scope does not supply stop coverage.')
  const quality = evidenceField(undefined, 'value', component('weekday_frequency'), 'The selected scope does not supply weekday service quality.')
  const evening = component('evening_served')
  const eveningPct = evidenceField(undefined, 'value', { ...evening, value: evening?.value == null ? null : (1 - evening.value) * 100 },
    'The selected scope does not supply the evening service share.')
  const giniSection = equity.data?.sections.find(section => section.section_id === 'f1_gini')
  const sundaySection = service.data?.sections.find(section => section.section_id === 'b3_weekend_penalty')
  const gini = giniSection ? sectionMetric(giniSection, 'gini') : missingEvidence('The selected scope does not supply a Gini observation.')
  const sunday = sundaySection ? sectionMetric(sundaySection, 'pct_sunday_desert') : missingEvidence('The selected scope does not supply a Sunday service observation.')
  const readout = (query: { isLoading: boolean; error: Error | null }, value: ReactNode) =>
    query.isLoading ? <FieldValue status="loading" /> : query.error ? <FieldValue status="error" reason="This measure could not be loaded." /> : value
  const eveningDisplay = () => readout(score, <EvidenceValue field={eveningPct} digits={1} unit="%" />)
  const mapTitle = `Transport coverage across ${region === 'all' ? countryName : regionName}`
  // The overview endpoint's summary score can still be bus-only.
  const fallbackScore = mode === 'bus' ? overview.data?.score ?? null : null
  const exportParams=new URLSearchParams(params);exportParams.set('view','export')
  if(londonRural)return <EvidenceState kind='empty' title='No areas match this filter' description='London has no rural LSOAs under the official urban/rural classification.' action={<Link className='app-panel-button' to={{search:`?${new URLSearchParams({...Object.fromEntries(params),urban_rural:'all'})}`}}>Reset area filter</Link>} />

  return (
    <div className='app-overview-page'>
      <div className='app-page-heading'>
        <div><h1>{mode === 'all' ? 'Where public transport fails people' : 'Where the bus fails people'}</h1><p>{place} · {coverageMode} coverage · official timetables × official need</p></div>
        <div className='flex gap-3 flex-wrap'><BriefingActions /><Link className='app-panel-button' to={{search:`?${exportParams}`}}>Export research pack</Link></div>
      </div>
      <nav className='evidence-tabs overview-explore-tabs' aria-label='Explore briefing'>
        {[['Overview',''],['Equity','equity'],['Access','access'],['Service','service'],['Network','network'],['Correlations','correlations']].map(([label,slug])=><Link key={label} to={link(slug)} aria-current={slug===''?'page':undefined}>{label}</Link>)}
      </nav>
      <MetricsTicker />
      <div className='app-overview-grid'>
        <div className='app-overview-main'>
          <dl className='app-metric-strip'>
            {[
              [coverageMeaning.shortLabel, readout(score, <EvidenceValue field={coverage} divisor={0.01} digits={1} unit="%" />)],
              ['Mean service quality', readout(score, <EvidenceValue field={quality} divisor={0.01} digits={1} unit="/ 100" />)],
              ['Service inequality Gini', readout(equity, <><EvidenceValue field={gini} digits={4} />
                <button type="button" className="app-text-link block text-xs" onClick={() => setProvenance(true)}>Show Gini evidence and calculation</button></>)],
              ['Evening isolated', eveningDisplay()],
            ].map(([label, value]) => <div className="app-panel" key={String(label)}><dt>{label}</dt><dd className="!whitespace-normal break-words [&_[data-field-state=null]]:text-sm [&_[data-field-state=partial]]:text-sm [&_[role=alert]]:text-sm [&_[role=status]]:text-sm">{value}</dd></div>)}
          </dl>
          {expanded ? <OverviewScore expanded fallbackScore={fallbackScore} /> : (
            <section className='app-panel app-map-panel'>
              <div className='overview-map-heading'><div><h2>{mapTitle}</h2><p className='overview-map-description' title={coverageMeaning.definition}>{country==='england'?'Area share with a non-zero access score':'Population within 400 m of a stop'}, by {country === 'ireland' ? 'county' : country === 'netherlands' ? 'province' : 'region'}.</p></div>
                <div className='overview-map-key' aria-label='Coverage legend'><strong>{coverageMeaning.shortLabel}</strong><i aria-hidden='true' /><div><span>Lower coverage</span><span>Higher coverage</span></div><small>Grey: unavailable</small></div>
              </div>
              {map.error ? <p className="py-8"><FieldValue status="error" reason="Map layer could not be loaded for this filter." /></p>
                : map.data?.empty || !map.data?.data?.length ? <p className="py-8"><EvidenceValue field={missingEvidence(map.data?.empty_reason ?? 'No map layer for this filter.')} /></p>
                : <>
                  <Suspense fallback={<p><FieldValue status="loading" reason="Loading coverage map…" /></p>}><ChoroplethMap
                    chartData={{ ...map.data, type: 'choropleth', title: mapTitle, color_mode: 'coverage' }}
                    onAreaClick={code => navigate(link('access', code))}
                  /></Suspense>
                  <details className="mt-2 text-sm text-foreground">
                    <summary className="cursor-pointer rounded px-1 py-2 font-medium focus-visible:outline-2 focus-visible:outline-ring">View data table</summary>
                    <EvidenceTable name={mapTitle} columns={['Area code', 'Area name', map.data.metric_label]}>
                      {map.data.data.map(area => <tr key={area.area_code}>
                        <td>{area.area_code}</td>
                        <th scope="row"><Link className="app-text-link" to={link('access', area.area_code)}>{area.area_name}</Link></th>
                        <td><EvidenceValue field={evidenceField(undefined, 'value', area)} /></td>
                      </tr>)}
                    </EvidenceTable>
                  </details>
                </>}
            </section>
          )}
        </div>
        <aside className='app-overview-aside' aria-label='Briefing summary'>
          <OverviewScore fallbackScore={fallbackScore} />
          {expanded?<OverviewScore details fallbackScore={fallbackScore} />:<>
          <section className='app-panel'>
            <h2>What needs attention</h2>
            <div className='app-attention-item'><p>Areas lacking evening service <strong>{eveningDisplay()}</strong></p><p>Service after 19:00 on a typical weekday.</p><Link to={link('service')} className='app-text-link'>View Service</Link></div>
            <div className='app-attention-item'><p>Areas that are Sunday deserts <strong>{readout(service, <EvidenceValue field={sunday} unit="%" digits={1} />)}</strong></p><p>Areas with no service on a typical Sunday.</p><Link to={link('access')} className='app-text-link'>View Access</Link></div>
          </section>
          <section className='app-panel'>
            <h2>Explore the evidence</h2>
            {[['Equity & deprivation', 'equity'], ['Access & coverage', 'access'], ['Service quality', 'service'], ['Network structure', 'network']].map(([label, slug]) => <Link className='app-evidence-link' key={slug} to={link(slug)}>{label}<ChevronRight size={16} /></Link>)}
          </section>
          <Link className='app-panel-button overview-open-access' to={link('access')}>Open Access <ChevronRight size={15} aria-hidden='true' /></Link>
          </>}
        </aside>
      </div>
      <PackVerification scope={`${countryName} · ${score.data?.pack_id ?? (pack || 'Current registered network')} · ${place} · ${coverageMode}`} />
      {provenance&&<ProvenancePanel metricId='gini_national' onClose={()=>setProvenance(false)} />}
      <details className='mt-5'><summary className='text-sm text-muted-foreground cursor-pointer'>Planning and observation tools</summary><div className='flex flex-wrap gap-5 mt-3 text-sm'>
        {[['Scenarios', 'scenarios'], ['Studio', 'studio'], ['Compare', 'compare'], ['Reach', 'reach'], ['Time', 'time'], ['Ops', 'ops']].map(([label, slug]) => <Link className='app-text-link' key={slug} to={link(slug)}>{label}</Link>)}
      </div></details>
      <p className='mt-5 text-xs text-muted-foreground'>Ranks stay inside {countryName}. {country === 'ireland' ? 'TFI GTFS · CSO Small Areas 2022 · Pobal HP 2022. Republic only.' : country === 'netherlands' ? 'OVapi GTFS · CBS buurten 2024 · SES-WOA 2023. Missing SES ranks are omitted.' : country === 'france' ? 'NAP GTFS · IGN IRIS · F-EDI 2021. Metropolitan France only.' : 'BODS GTFS · Census 2021 LSOAs · IMD 2025.'} Network date selected above; geography and deprivation dates stay separate.</p>
    </div>
  )
}
