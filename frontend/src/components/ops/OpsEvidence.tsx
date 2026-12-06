import type { OpsResponse } from '@/api/types'
import type { ReactNode } from 'react'
import { EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField } from '@/components/evidence/evidenceFields'
import { OpsPlot } from './OpsPlot'
import { OpsCountryScope } from './OpsCountryScope'
import { OpsSources } from './OpsSources'

const indexLabels: Record<string, string> = { england: 'IMD', ireland: 'HP', netherlands: 'SES-WOA', france: 'F-EDI' }
const lateReason = (n: number) => n === 0 ? 'No updates carried a delay field.' : 'The collector did not store a late share.'

export function OpsEvidence({ data, country, view }: { data: OpsResponse; country: string; view: string }) {
  const rows = data.by_region ?? []
  const deciles = data.by_imd_decile ?? []
  const indexLabel = indexLabels[country] ?? 'in-country index'
  const field = (key: keyof OpsResponse, reason?: string) => evidenceField(undefined, String(key), data, reason)
  const late = <EvidenceValue field={field('pct_late', lateReason(data.n_with_delay))} unit="%" digits={1} />
  const coverage = <EvidenceValue field={field('coverage_pct', 'A static route coverage denominator is unavailable.')} unit="%" digits={1} />
  const vintage = <EvidenceValue field={field('vintage', 'Collector vintage is unavailable.')} />
  const delayCount = <EvidenceValue field={field('n_with_delay')} />
  const delayThreshold = <EvidenceValue field={field('late_threshold_seconds', 'The collector did not store a late threshold.')} unit="seconds" />
  return <>
    <div className="ops-stat-grid ops-country-stat-grid">
      <Stat label="Snapshot vintage" value={vintage} />
      <Stat label="Snapshot updates" value={<EvidenceValue field={field('n_updates')} />} />
      <Stat label="Delay field present" value={delayCount} />
      <Stat label="Late %" value={late} />
      <Stat label="Skipped" value={<EvidenceValue field={field('n_skipped')} />} />
      <Stat label="Cancelled" value={<EvidenceValue field={field('n_cancelled')} />} />
      <Stat label="Routes with updates" value={<EvidenceValue field={field('n_routes_with_update')} />} />
      <Stat label="Static routes" value={<EvidenceValue field={field('n_static_routes')} />} />
      <Stat label="Coverage" value={coverage} />
      {'n_gtfs_rt_listed' in data && <Stat label="Listed feeds" value={<EvidenceValue field={field('n_gtfs_rt_listed')} />} />}
      {'n_sampled' in data && <Stat label="Sampled feeds" value={<EvidenceValue field={field('n_sampled')} />} />}
    </div>
    {view === 'sources' ? <OpsSources data={data} /> : view === 'snapshot' && country !== 'england' ? <OpsCountryScope data={data} country={country} /> : view === 'deprivation' ? <div className="ops-join-layout">
      <section className="app-panel"><h2>Snapshot updates by deprivation decile ({indexLabel})</h2><p>Number of joined updates in this snapshot.</p>
        {deciles.length ? <>
          <OpsPlot rows={deciles.map(row => ({ name: String(row.imd_decile), n_updates: row.n_updates }))} label="Updates by deprivation decile" />
          <EvidenceTable name="Deprivation join summary" columns={['Decile', 'Updates', 'Updates with delay', 'Late %']}>
            {deciles.map(row => <tr key={row.imd_decile}><th scope="row">{row.imd_decile}</th><UpdateCells row={row} /></tr>)}
          </EvidenceTable>
        </> : <div className="ops-empty-join"><h3>No {country === 'england' ? 'IMD' : 'deprivation'}-decile join in this snapshot</h3>
          <p><EvidenceValue field={evidenceField(undefined, 'deciles', {}, 'This snapshot has no stored joined observations.')} /></p></div>}
      </section>
      <aside className="app-panel"><h2>About the deprivation join</h2><p>Collector updates join through stop or small-area location to the country's deprivation index. Decile 1 is most deprived within that country.</p><h3 className="mt-4">Join scope</h3><p>National collector scope retained independently of static region and area filters.</p><p>Outside-country and unmatched observations are excluded from the joined distribution.</p><p>Deprivation scale · {indexLabel}.</p></aside>
    </div> : <section className="app-panel" data-testid="ops-strip"><h2>Snapshot updates by region</h2><p>Number of stored updates.</p>{rows.length ? <>
      <OpsPlot rows={rows} label="Stored updates by region" />
      <EvidenceTable name="Regional update summary" columns={['Region', 'Updates', 'Updates with delay', 'Late %']}>
        {rows.map(row => <tr key={row.code}><th scope="row">{row.name}</th><UpdateCells row={row} /></tr>)}
      </EvidenceTable>
    </> : <p><EvidenceValue field={evidenceField(undefined, 'regions', {}, 'No region join is stored for this snapshot.')} /></p>}</section>}
    <div className="ops-evidence-footer">
      <p data-testid="ops-late-rule">{data.pct_late == null && data.n_with_delay === 0 ? 'No updates carried a delay field (n_with_delay = 0).' : <>{delayCount} updates carried a delay field.</>} Late means delay greater than {delayThreshold}. The late share uses the updates carrying a delay field.</p>
      <p data-testid="ops-coverage">{data.coverage_sentence}</p>
      <p data-testid="ops-vintage">Rollup vintage {vintage}. {data.window_note} {data.late_threshold_note}</p>
    </div>
  </>
}

function UpdateCells({ row }: { row: OpsResponse['by_region'][number] | OpsResponse['by_imd_decile'][number] }) {
  return <>
    <td><EvidenceValue field={evidenceField(undefined, 'n_updates', row)} /></td>
    <td><EvidenceValue field={evidenceField(undefined, 'n_with_delay', row)} /></td>
    <td><EvidenceValue field={evidenceField(undefined, 'pct_late', row, lateReason(row.n_with_delay))} digits={1} unit="%" /></td>
  </>
}

function Stat({ label, value }: { label: string; value: ReactNode }) {
  return <section className="app-panel"><h2>{label}</h2><strong>{value}</strong></section>
}
