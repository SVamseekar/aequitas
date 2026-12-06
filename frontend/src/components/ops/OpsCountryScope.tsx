import type { OpsResponse } from '@/api/types'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, missingEvidence } from '@/components/evidence/evidenceFields'
import { CountryOutline } from '@/components/shared/CountryOutline'
import { COUNTRIES } from '@/lib/constants'
export function OpsCountryScope({ country, data }: { country: string; data?: OpsResponse }) {
  const name = COUNTRIES.find(item => item.code === country)?.name ?? country
  const provider = country === 'ireland' ? 'Ireland NTA / TFI' : country === 'netherlands' ? 'Netherlands OVapi' : country === 'france' ? 'France NAP' : 'England BODS'
  const scope = country === 'ireland' ? 'Dublin Bus, Bus Éireann and Go-Ahead Ireland only. This operator feed scope does not establish national coverage.' : country === 'netherlands' ? 'Mixed-mode real-time feeds; the static briefing remains bus by default. A feed rollup does not establish whole-country coverage.' : country === 'france' ? 'Sampled NAP resources in metropolitan France. National AOM and mode coverage are not inferred.' : 'National collector scope: England. Static region and area filters do not subset the collector snapshot.'
  const field = (key: keyof OpsResponse) => data && !data.empty ? evidenceField(undefined, String(key), data)
    : missingEvidence(data?.empty_reason ?? 'No collector observations are stored.')
  return <>{(!data || data.empty)&&<div className='ops-stat-grid ops-country-stat-grid'>{['Snapshot updates','Delay field present','Late %','Skipped','Cancelled','Coverage'].map(label=><section className='app-panel' key={label}><h2>{label}</h2><strong><EvidenceValue field={missingEvidence(data?.empty_reason ?? 'No collector observations are stored.')} /></strong></section>)}</div>}<div className='ops-country-layout'><section className='app-panel'><h2>Network and feed scope — {name}</h2><p>{scope}</p><div className='ops-country-boundary'><CountryOutline country={country} name={name} /></div><p>Boundary indicates geography only; it does not show sampled or observed coverage.</p></section>
    <aside className='app-panel'><h2>Feed status</h2><p className='ops-availability'>{data && !data.empty ? 'Stored observations available' : 'No stored observations'}</p><dl className='ops-source-facts'><div><dt>Feed provider</dt><dd>{provider}</dd></div><div><dt>Collector vintage</dt><dd><EvidenceValue field={evidenceField(undefined, 'vintage', data, 'The collector date is unavailable.')} /></dd></div><div><dt>Scope</dt><dd>{scope}</dd></div><div><dt>Delay field</dt><dd><EvidenceValue field={field('n_with_delay')} unit='updates' /></dd></div><div><dt>Delay rule</dt><dd>Late means delay greater than <EvidenceValue field={evidenceField(undefined, 'late_threshold_seconds', data, 'The collector threshold is unavailable.')} unit='seconds' />. The late share uses observations with a recorded delay field only.</dd></div></dl>
    {data && ('n_gtfs_rt_listed' in data || 'n_sampled' in data || 'skipped_n' in data) && <p data-testid='ops-france-sample'>
      <EvidenceValue field={evidenceField(undefined, 'n_gtfs_rt_listed', data)} /> listed · <EvidenceValue field={evidenceField(undefined, 'n_sampled', data)} /> sampled · <EvidenceValue field={evidenceField(undefined, 'skipped_n', data)} /> skipped.
    </p>}</aside></div></>
}
