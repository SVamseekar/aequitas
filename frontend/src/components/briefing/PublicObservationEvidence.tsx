import { useSearchParams } from 'react-router'
import { useOps, useReach, useTimeSeries } from '@/api/hooks'
import { EvidenceDetails, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, missingEvidence } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import type { CountryCode } from '@/lib/constants'
import { reachField, reachRequestFailure, reachStatus, reachStatusLabel } from '@/components/reach/reachEvidence'
import { reachSelection } from '@/lib/reach'
import { timeMetric } from './timeMetrics'
import { briefingScope } from './briefingScope'
import { PackVerification } from './PackVerification'

type Props = { country: CountryCode; params: URLSearchParams }

function PublicTravelEvidence({ country, params }: Props) {
  const { region, urbanRural, pack, mode } = briefingScope(params)
  const { dest, cutoff } = reachSelection(params)
  const result = useReach(region, urbanRural, dest.id, cutoff, country, pack, mode)
  const status = reachStatus(result.data)
  const failure = result.error ? reachRequestFailure(result.error) : undefined
  return <section className="public-topic-evidence"><h2>Travel-time reach to {dest.label} · {cutoff} minutes</h2>
    {result.isPending ? <p><FieldValue status="loading" reason="Loading travel-time reach…" /></p>
      : failure?.status === 'historical_scope' ? <p><EvidenceValue field={missingEvidence(failure.reason)} /></p>
        : failure ? <p><FieldValue status="error" reason={failure.reason} /></p>
          : <><p>{reachStatusLabel[status]}</p><EvidenceDetails metrics={[{
            label: 'Median reach', unit: result.data?.unit ?? dest.unit, field: reachField(result.data, 'median'),
          }]} /></>}
    {status === 'available' && result.data?.note && <p>{result.data.note}</p>}
    <p>The travel-time endpoint reports the routing snapshot for this geography and date.</p>
  </section>
}

function PublicTimeEvidence({ country, params }: Props) {
  const { region, urbanRural, pack } = briefingScope(params)
  const metric = timeMetric(params, country)
  const query = useTimeSeries(country, region, urbanRural, metric.id, pack)
  return <section className="public-topic-evidence"><h2>Registered network observations</h2>
    {query.isPending ? <p><FieldValue status="loading" reason="Loading network dates…" /></p>
      : query.isError ? <p><FieldValue status="error" reason="Network observations could not be loaded for this scope." /></p>
        : query.data?.points.length ? <EvidenceDetails metrics={query.data.points.map(point => ({
          label: `${point.as_of} · ${metric.label}`, field: evidenceField(undefined, 'value', point, 'This network date does not supply this metric.'), unit: metric.unit, digits: metric.digits,
        }))} /> : <p><EvidenceValue field={missingEvidence(query.data?.empty_reason ?? 'No network observations are stored for this scope.')} /></p>}
  </section>
}

function PublicOpsEvidence({ country, params }: Props) {
  const { pack } = briefingScope(params)
  const query = useOps(country, pack)
  return <section className="public-topic-evidence"><h2>Stored collector snapshot</h2>
    {query.isPending ? <p><FieldValue status="loading" reason="Loading collector snapshot…" /></p>
      : query.isError ? <p><FieldValue status="error" reason="Collector observations could not be loaded." /></p>
        : query.data && !query.data.empty ? <EvidenceDetails metrics={[
          { label: 'Collector vintage', field: evidenceField(undefined, 'vintage', query.data), grouping: false },
          { label: 'Updates carrying a delay field', field: evidenceField(undefined, 'n_with_delay', query.data) },
          { label: 'Late share of updates carrying delay', field: evidenceField(undefined, 'pct_late', query.data, 'No late share is stored for this snapshot.'), unit: '%', digits: 1 },
        ]} /> : <p><EvidenceValue field={missingEvidence(query.data?.empty_reason ?? 'No collector snapshot is stored.')} /></p>}
    <p>Operations shows the latest stored collector snapshot, independently of the static region, area, date and network mode filters.</p>
  </section>
}

export function PublicObservationEvidence({ country, slug }: { country: CountryCode; slug: string }) {
  const [params] = useSearchParams()
  const { region, urbanRural, pack, mode } = briefingScope(params)
  if (!['reach', 'time', 'ops', 'realtime'].includes(slug)) return null
  return <>
    {slug === 'reach' ? <PublicTravelEvidence country={country} params={params} />
      : slug === 'time' ? <PublicTimeEvidence country={country} params={params} />
        : <PublicOpsEvidence country={country} params={params} />}
    <PackVerification scope={`${country} · ${pack || 'Current registered network'} · ${region} · ${urbanRural} · ${mode}`} />
  </>
}
