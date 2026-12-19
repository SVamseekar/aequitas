import { lazy, Suspense } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useMapLayer, usePackDates, useScore } from '@/api/hooks'
import { ChartDataDisclosure } from '@/components/charts/DataTable'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, missingEvidence } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import type { CountryCode } from '@/lib/briefingCatalog'
import { coveragePresentation } from '@/lib/coverage'
import { briefingScope, currentNetworkSearch } from './briefingScope'
import { PackVerification } from './PackVerification'

const ChoroplethMap = lazy(() => import('@/components/charts/ChoroplethMap'))

export function PublicCountryEvidence({ code, name }: { code: CountryCode; name: string }) {
  const [params] = useSearchParams()
  const { region, urbanRural, pack, mode } = briefingScope(params)
  const score = useScore(region, urbanRural, code, pack, mode)
  const map = useMapLayer(region, urbanRural, code, pack, mode, 'coverage')
  const packs = usePackDates()
  const dates = packs.data?.[code]?.dates
  const dated = pack && !['current', 'latest'].includes(pack.toLowerCase())
  const selected = dated
    ? dates?.find(row => row.pack_id === pack || row.as_of === pack)
    : dates?.find(row => row.current)
  const date = selected?.as_of ?? (dated ? pack : score.data?.pack_id)
  const component = score.data?.components.find(item => item.id === 'pop_within_400m')
  const coverage = evidenceField(undefined, 'value', component, 'Coverage unavailable for the selected scope.')
  const meaning = coveragePresentation(code)
  const chart = map.data && { ...map.data, type: 'choropleth', color_mode: 'coverage', title: `${meaning.shortLabel} in ${name}` }
  const modeLabel = mode === 'all' ? 'All public transport' : 'Bus'
  const network = mode === 'all' ? 'all public transport modes' : 'the bus network'
  const scope = [name, region, urbanRural, date ?? 'Current registered network', modeLabel].join(' · ')
  return <section aria-label={`${name} country evidence`} className="public-country-evidence">
    <div className="public-coverage-card"><h2>{score.data?.coverage_label ?? meaning.title}</h2>
      {score.isPending ? <p><FieldValue status="loading" reason="Loading coverage…" /></p>
        : score.error ? <div><p><FieldValue status="error" reason="Coverage could not be loaded." /></p>
          <button type="button" className="app-panel-button" onClick={() => void score.refetch()}>Retry coverage</button>
          {dated && 'status' in score.error && score.error.status === 404 && <Link className="app-text-link" to={{ search: currentNetworkSearch(params) }}>View current network</Link>}
        </div>
          : coverage.state === 'value'
            ? <><strong><EvidenceValue field={coverage} divisor={0.01} digits={1} unit="%" /></strong><p>{meaning.unit} in {name}</p></>
            : <p><EvidenceValue field={coverage} divisor={0.01} digits={1} unit="%" /></p>}
      <p className="public-evidence-scope">{scope}</p>
      <PackVerification />
      <p>Coverage uses {network}. {score.data?.coverage_note ?? meaning.definition} Travel-time reach uses a separate routing snapshot.</p>
    </div>
    <div className="public-country-map">
      {map.isPending ? <p><FieldValue status="loading" reason="Loading coverage map…" /></p>
        : map.error ? <div><p><FieldValue status="error" reason="Coverage map could not be loaded." /></p>
          <button type="button" className="app-panel-button" onClick={() => void map.refetch()}>Retry coverage map</button></div>
          : !chart || chart.empty || !chart.data.length ? <p><EvidenceValue field={missingEvidence(map.data?.empty_reason ?? 'The pack does not supply a coverage map for this scope.')} /></p>
            : <><Suspense fallback={<p><FieldValue status="loading" reason="Loading map boundaries…" /></p>}>
                <ChoroplethMap chartData={chart} />
              </Suspense>
              <ChartDataDisclosure chartData={chart} />
              <div className="app-coverage-legend"><span>Lower coverage</span><i aria-hidden="true" /><span>Higher coverage</span></div></>}
    </div>
  </section>
}
