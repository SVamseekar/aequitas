import { useState, type MouseEvent } from 'react'
import { useSearchParams } from 'react-router'
import { useFilters, usePackDates } from '@/api/hooks'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { missingEvidence } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { researchContext, researchDownloadParams, researchScopeMatches, researchUnavailable, useResearchPack } from '@/lib/researchExport'
import { reachSelection } from '@/lib/reach'
import { COUNTRIES, regionsForCountry, AREA_TYPES } from '@/lib/constants'
import { ReachControls } from './ReachControls'
import { ReachSummary } from './ReachSummary'
import { populationWithAreaStopShare } from './reachEvidence'

export function ReachExport() {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const packs = usePackDates()
  const [downloadError, setDownloadError] = useState<string | null>(null)
  const [params] = useSearchParams()
  const { dest, cutoff } = reachSelection(params)
  const countryName = COUNTRIES.find(item => item.code === country)?.name ?? country
  const regionName = regionsForCountry(country).find(item => item.code === region)?.name ?? region
  const areaName = AREA_TYPES.find(item => item.code === urbanRural)?.name ?? urbanRural
  const context = researchContext({ country, region, urban_rural: urbanRural, pack, mode }, dest.id, cutoff)
  const reason = researchUnavailable(country, pack, mode, packs.data)
  const checkRegistry = !['', 'current', 'latest'].includes(pack.toLowerCase())
  const checking = checkRegistry && packs.isPending
  const query = useResearchPack(context, !reason)
  const data = !query.isError && !checking && !(checkRegistry && packs.error)
    && researchScopeMatches(query.data, context) ? query.data : undefined
  const search = researchDownloadParams(context, data)
  const downloadCsv = async (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    const href = event.currentTarget.href
    event.preventDefault()
    setDownloadError(null)
    try {
      const response = await fetch(href, { credentials: 'include' })
      if (response.status === 409) {
        setDownloadError('Research evidence changed. Refresh the preview before downloading.')
        return
      }
      if (!response.ok) throw new Error(`CSV download failed (${response.status}).`)
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url
      link.download = 'aequitas-research-pack.csv'
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (error) {
      setDownloadError(error instanceof Error ? error.message : 'CSV download failed.')
    }
  }
  return <>
    <ReachControls />
    <div className='reach-export-layout'>
      <section className='app-panel'><h2>Configure research export</h2><p>Review the selected geography, source vintages and calculated evidence before downloading.</p>
        <dl className='reach-export-scope'><div><dt>Country</dt><dd>{countryName}</dd></div><div><dt>Region</dt><dd>{regionName}</dd></div><div><dt>Area</dt><dd>{areaName}</dd></div><div><dt>Network</dt><dd>{pack || 'Current registered network'}</dd></div><div><dt>Destination</dt><dd>{dest.unit}</dd></div><div><dt>Cutoff</dt><dd>{cutoff} minutes</dd></div></dl>
        <p>Use the context controls above to change geography and network. Current-only caches cannot be exported under a historical date.</p>
        {checking ? <FieldValue status='loading' reason='Checking selected network…' />
          : checkRegistry && packs.error ? <div><p><FieldValue status='error' reason='The network registry could not be loaded.' /></p>
            <button type='button' className='app-panel-button' onClick={() => void packs.refetch()}>Retry network dates</button></div>
          : reason ? <p className='reach-notice'>{reason}</p>
          : query.isPending ? <FieldValue status='loading' reason='Loading research evidence…' />
          : query.error || !data ? <div><p><FieldValue status='error' reason='Research evidence could not be loaded for this scope.' /></p>
            <button type='button' className='app-panel-button' onClick={() => void query.refetch()}>Retry research pack</button></div>
          : <details className='reach-method'><summary>Source vintages</summary><dl className='reach-vintages'>
            {Object.entries(data.vintages).map(([key, value]) => <div key={key}><dt>{key.replaceAll('_', ' ')}</dt><dd>{value}</dd></div>)}
          </dl></details>}
      </section>
      <aside className='app-panel'><h2>Export options</h2><p>Download the evidence tables for this selection.</p>
        {data && !reason && <div className='reach-export-buttons'><a className='app-panel-button reach-primary' href={`/api/export/pack.csv?${search}`} data-testid='pack-csv' onClick={event => void downloadCsv(event)}>Download CSV</a><a className='app-panel-button' href={`/api/export/pack.html?${search}`} data-testid='pack-html'>Download printable HTML</a><a className='app-panel-button' href={`/api/export/pack.pdf?${search}`}>Download PDF</a></div>}
        {downloadError && <div role='alert'><p>{downloadError}</p>
          <button type='button' className='app-panel-button' onClick={() => { setDownloadError(null); void query.refetch() }}>Refresh research pack</button>
        </div>}
        <div className='reach-method'><h3>Export includes</h3><ul><li>Selected geography and destination configuration</li><li>In-country score components</li><li>Band totals and deprivation cells</li><li>Computed travel-time distribution where available</li><li>Source vintages and method caveats</li></ul></div><p>Research pack, not a statutory submission. Missing calculations stay unavailable.</p>
      </aside>
    </div>
    {data && !reason && <section className='app-panel mt-3'>
      <h2>Research pack preview</h2><p>{data.place}</p>
      <div className='reach-preview-cards'>
        <article><h3>In-country score</h3><strong><EvidenceValue field={data.score.score == null
          ? missingEvidence(data.score.note ?? undefined) : { state: 'value', value: data.score.score }} /></strong></article>
        <article><h3>Reach bands</h3><EvidenceValue field={data.bands.empty
          ? missingEvidence(data.bands.empty_reason ?? undefined) : { state: 'value', value: data.bands.n_areas }} />
          <p>Areas in the band classification.</p>
          {!data.bands.empty && <p>Population in areas with a stop <EvidenceValue field={populationWithAreaStopShare(data.bands)} unit='%' /></p>}</article>
        <article><h3>Travel-time destinations</h3><ReachSummary data={data.reach} /></article>
        <article><h3>Methodology and sources</h3><p>{data.caveats.join(' ')}</p></article>
      </div>
    </section>}
  </>
}
