import {lazy,Suspense,useCallback,useState} from 'react'
import {Link,useSearchParams} from 'react-router'
import {Download,Printer} from 'lucide-react'
import {useFilters,usePackDates} from '@/api/hooks'
import {AREA_TYPES,COUNTRIES,regionsForCountry} from '@/lib/constants'
import {coveragePresentation} from '@/lib/coverage'
import {researchContext,researchScopeMatches,researchUnavailable,useResearchPack,type ResearchFormat} from '@/lib/researchExport'
import {ReachSummary} from '@/components/reach/ReachSummary'
import {populationWithAreaStopShare} from '@/components/reach/reachEvidence'
import {EvidenceTable,EvidenceValue} from '@/components/evidence/EvidenceBlocks'
import {missingEvidence} from '@/components/evidence/evidenceFields'

const ChoroplethMap=lazy(()=>import('@/components/charts/ChoroplethMap'))
const finite=(value:unknown):value is number=>typeof value==='number'&&Number.isFinite(value)

export function ResearchExport(){
 const {country,region,urbanRural,pack,mode}=useFilters(),packs=usePackDates()
 const [params]=useSearchParams(),[downloadError,setDownloadError]=useState<string|null>(null)
 const countryName=COUNTRIES.find(row=>row.code===country)?.name??country,regionName=regionsForCountry(country).find(row=>row.code===region)?.name??region,areaName=AREA_TYPES.find(row=>row.code===urbanRural)?.name??urbanRural
 const reason=researchUnavailable(country,pack,mode,packs.data)
 const checkNetwork=!['','current','latest'].includes(pack.toLowerCase())
 const context=researchContext({country,region,urban_rural:urbanRural,pack,mode})
 const query=useResearchPack(context,!reason)
 const mapScope=JSON.stringify([country,region,urbanRural,pack,mode,query.data?.snapshot_id])
 const [mapState,setMapState]=useState<{scope:string;status:'ready'|'unavailable'}|null>(null)
 const onMapStatus=useCallback((status:'ready'|'unavailable')=>setMapState({scope:mapScope,status}),[mapScope])
 const network=query.data?.vintages.network_date??(pack||'Current network — date unavailable')
 const back=new URLSearchParams(params);back.delete('view')
 const data=query.data,scopeMatches=researchScopeMatches(data,context),map=data?.coverage_map
 const component=(id:string)=>data?.score.components.find(row=>row.id===id)?.value
 const coverage=component('pop_within_400m'),quality=component('weekday_frequency'),served=component('evening_served')
 const meaning=coveragePresentation(country)
 const mapPending=Boolean(map?.data.length)&&mapState?.scope!==mapScope
 const downloadPack=async(format:ResearchFormat)=>{
  setDownloadError(null)
  try{
   await query.download(format,`aequitas_${country}_${region}_${urbanRural}_research.${format}`)
  }catch(error){setDownloadError(error instanceof Error?error.message:'Research pack could not be downloaded.')}
 }
 const downloadDisabled=!query.canDownload||query.downloading
 return <div className='research-export'>
  <div className='app-page-heading research-controls'><div><h1>Export research pack</h1><p>Create a printable briefing with key findings, evidence and source metadata.</p></div><Link className='app-panel-button' to={{search:`?${back}`}}>Return to overview</Link></div>
  {query.changeNotice&&<p className='research-controls' role='status'>{query.changeNotice}</p>}
  {checkNetwork&&packs.isPending?<p className='app-panel' role='status'>Checking selected network…</p>:checkNetwork&&packs.error?<section className='app-panel research-controls' role='alert'><h2>Could not load the network registry</h2><p>Your selection is retained.</p><button type='button' className='app-panel-button' onClick={()=>void packs.refetch()}>Retry network dates</button></section>:reason?<section className='app-panel research-controls'><h2>Research pack unavailable</h2><p>{reason}</p></section>:query.isPending||(query.snapshotRejected&&query.isFetching)?<p className='app-panel' role='status'>Loading actual research pack…</p>:query.error||query.snapshotRejected||!scopeMatches?<section className='app-panel research-controls' role='alert'><h2>Could not load research evidence</h2><p>Your country, region, area and network selection is retained. No other scope is substituted.</p><button type='button' className='app-panel-button' onClick={()=>void query.refetch()}>Retry research pack</button></section>:data&&<>
   <div className='research-export-toolbar research-controls'><p>{countryName} · {regionName} · {areaName} · {network}</p><details><summary className='app-btn-primary'><Download size={15} aria-hidden='true' />Export research pack</summary><div className='research-export-menu'><button type='button' disabled={downloadDisabled} onClick={()=>void downloadPack('csv')}>CSV (data tables)</button><button type='button' disabled={downloadDisabled} onClick={()=>void downloadPack('html')}>Printable HTML (tables)</button><button type='button' disabled={downloadDisabled} onClick={()=>void downloadPack('pdf')}>PDF (tables)</button><button type='button' disabled={mapPending} onClick={()=>window.print()}><Printer size={15} aria-hidden='true' />Print this preview</button>{mapPending&&<p role='status' className='p-3'>Preparing the coverage map…</p>}</div></details></div>
   {downloadError&&<p className='research-controls' role='alert'>{downloadError}</p>}
   <article className='research-document app-panel'>
    <header className='research-document-brand'><span className='app-wordmark'>Aequitas</span><p>Research pack<br />Not a statutory submission</p></header>
    <h2>Aequitas research briefing — {countryName}</h2><p className='research-scope'>Country: {countryName} · Region: {regionName} · Area: {areaName} · Network: {network}</p>
    <section><h3>Key findings</h3><dl className='research-findings'>
     {[
       {label:'In-country score',value:data.score.score,unit:'/ 100',reason:data.score.note},
       {label:meaning.shortLabel,value:finite(coverage)?coverage*100:null,unit:'%'},
       {label:'Mean service quality',value:finite(quality)?quality*100:null,unit:'/ 100'},
       {label:'Evening isolated',value:finite(served)?(1-served)*100:null,unit:'%'},
     ].map(({label,value,unit,reason})=><div key={label}><dt>{label}</dt><dd>
       <EvidenceValue field={finite(value)?{state:'value',value}:missingEvidence(reason??'No stored value for this score component.')} unit={unit} digits={1} />
     </dd></div>)}
    </dl></section>
    <div className='research-document-main'><section><h3>Transport coverage across {region==='all'?countryName:regionName}</h3><p>{meaning.definition}</p>
     {map?.empty||!map?.data.length?<p>{map?.empty_reason??'No mapped observations for this scope.'}</p>:<Suspense fallback={<p role='status'>Loading map renderer…</p>}><ChoroplethMap key={mapScope} className='research-map' onStatus={onMapStatus} chartData={{type:'choropleth',geography:map.geography,metric_label:map.metric_label,data:map.data,color_mode:'coverage'}} /></Suspense>}
     {!!map?.data.length&&<details><summary>Coverage map data</summary><EvidenceTable name='Coverage map data' columns={['Area',map.metric_label??meaning.shortLabel]}>
       {map.data.map(row=><tr key={row.area_code}><th scope='row'>{row.area_name}</th><td><EvidenceValue field={finite(row.value)?{state:'value',value:row.value}:missingEvidence()} /></td></tr>)}
     </EvidenceTable></details>}
     <div className='app-coverage-legend' aria-label='Coverage legend'><span>Lower coverage</span><i aria-hidden='true' /><span>Higher coverage</span><span className='text-muted-foreground'>Grey: unavailable</span></div>
    </section><aside><h3>About this pack</h3><p>Evidence describes this country and selected scope. Scores and deprivation ranks remain within {countryName}.</p><p>Stop proximity is separate from computed travel times.</p>{data.score.note&&<p>{data.score.note}</p>}</aside></div>
    <section className='research-appendix'><h3>Appendix: Source metadata and limitations</h3><div className='research-metadata'><dl>{Object.entries(data.vintages).map(([key,value])=><div key={key}><dt>{key.replaceAll('_',' ')}</dt><dd>{value}</dd></div>)}</dl><dl><div><dt>Network date</dt><dd>{network}</dd></div><div><dt>Scope</dt><dd>{countryName} · {regionName} · {areaName}</dd></div><div><dt>Scored areas</dt><dd><EvidenceValue field={finite(data.score.n_areas)?{state:'value',value:data.score.n_areas}:missingEvidence(data.score.note??'No scored-area count is stored for this scope.')} /></dd></div></dl></div>
     <h3>Reach bands</h3><p><EvidenceValue field={data.bands.empty?missingEvidence(data.bands.empty_reason??undefined):{state:'value',value:data.bands.n_areas}} />{!data.bands.empty&&' areas in the band classification'}</p>
     {!data.bands.empty&&<p>Population in areas with a stop <EvidenceValue field={populationWithAreaStopShare(data.bands)} unit='%' /></p>}
     <h3>Travel-time results scope</h3><ReachSummary data={data.reach} />
     <h3>Limitations</h3><ul>{data.caveats.map(note=><li key={note}>{note}</li>)}</ul>
    </section>
   </article><p className='research-controls research-export-note'>CSV, HTML and PDF contain the research tables and source metadata. Print this preview for its map and key findings; choose A4 in your browser. Downloads describe evidence and do not establish causes.</p>
  </>}
 </div>
}
