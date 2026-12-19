import { useId } from 'react'
import {
  AomProvenance, EvidenceDetails, EvidenceNotes, EvidenceSource, EvidenceSources, EvidenceValue, UnstoredEvidenceSources,
} from '@/components/evidence/EvidenceBlocks'
import { evidenceText, nestedEvidence } from '@/components/evidence/evidenceFields'
import { evidenceGroup, evidenceList, groupMetrics, type EvidenceGroup } from './scenarioEvidenceFields'

export function ScenarioSources({ group }: { group: EvidenceGroup }) {
  const sources = evidenceList(nestedEvidence(group.fields, '/provenance'), group.record.provenance)
  return <>
    {sources.length > 0 && <div><h3>Sources</h3><ul>{sources.map(source => {
      const label = evidenceText(source.read('name', 'title', 'source_title')) ?? 'Source'
      return <li key={source.index}>
        <EvidenceSource fields={source.fields} legacy={source.record} label={label}
          fallbackUrl={evidenceText(source.read('url', 'source_url'))} />
        <EvidenceDetails metrics={groupMetrics(source, [
          ['year', 'Source year'], ['price_year', 'Source price year'], ['unit', 'Published unit'],
        ]).map(metric => ({ ...metric, grouping: false }))} />
      </li>
    })}</ul></div>}
    <EvidenceSources fields={group.fields} legacy={group.record} arrays={['parameter_evidence']}
      records={['operating_cost_source', 'time_method', 'avoided_car_evidence']} />
    <AomProvenance fields={group.fields} legacy={group.record} />
    <UnstoredEvidenceSources fields={group.fields} legacy={group.record} />
  </>
}

export function ProcurementEvidence({ group, fallback }: {
  group: EvidenceGroup; fallback?: EvidenceGroup
}) {
  const heading = useId()
  const source = evidenceGroup(nestedEvidence(group.fields, '/procurement_source'), group.record.procurement_source)
  const cost = group.has('procurement_eur', 'procurement_low_eur', 'procurement_high_eur')
    ? group.range('procurement_eur', 'procurement_low_eur', 'procurement_high_eur') : group.read('value')
  const operating = group.has('operating_cost_change_eur') ? group.read('operating_cost_change_eur')
    : fallback?.read('operating_cost_change_eur') ?? group.read('operating_cost_change_eur')
  const published = group.range('published_procurement_eur', 'published_procurement_low_eur', 'published_procurement_high_eur')
  const aoms = nestedEvidence(group.fields, '/aom_ids')
  const ids = Object.keys(aoms).length ? Object.values(aoms)
    : (Array.isArray(group.record.aom_ids) ? group.record.aom_ids.map(value => evidenceGroup(undefined, { value }).read('value')) : [])
  return <section className="app-panel my-3" aria-labelledby={heading}>
    <h2 id={heading}>One-off procurement</h2>
    <EvidenceDetails metrics={[
      { label: 'One-off procurement cost', field: cost, unit: 'EUR one-off' },
      ...groupMetrics(group, [['lots', 'Procurement lots'], ['basis', 'Lot basis'], ['published_price_base', 'Published price base'],
        ['price_year', 'Price year'], ['evidence_label', 'Published quote'], ['evidence_caveat', 'Transfer caveat']]),
      ...(group.has('published_procurement_eur', 'published_procurement_low_eur', 'published_procurement_high_eur')
        ? [{ label: 'Published one-off amounts', field: published, unit: 'EUR one-off' }] : []),
    ]} />
    {ids.length > 0 && <div><h3>Affected authorities</h3><ul>{ids.map((field, index) =>
      <li key={index}><EvidenceValue field={field} /></li>,
    )}</ul></div>}
    <EvidenceSource fields={source.fields} legacy={source.record} label="Procurement source" showValue />
    <EvidenceNotes fields={group.fields} legacy={group.record} />
    <ScenarioSources group={group} />
    <EvidenceDetails metrics={[
      { label: 'Annual operating cost change', field: operating, unit: 'EUR/year' },
      ...groupMetrics(group, [['operating_cost_opening_year', 'Operating cost opening year']]),
    ]} />
  </section>
}

export function DrtBenchmark({ group }: { group: EvidenceGroup }) {
  const benchmark = evidenceGroup(nestedEvidence(group.fields, '/benchmark'), group.record.benchmark)
  if (!Object.keys(benchmark.fields ?? {}).length && !Object.keys(benchmark.record).length &&
    !group.has('benchmark_range', 'benchmark_low', 'benchmark_high')) return null
  const unit = evidenceText(benchmark.read('unit'))
  return <section className="app-panel my-3">
    <h2>Published per-trip benchmark</h2>
    <EvidenceDetails metrics={[
      { label: 'Published range', field: benchmark.range('published', 'published_low', 'published_high'), unit },
      ...groupMetrics(benchmark, [['published_price_base', 'Published price base'], ['basis', 'Benchmark basis']]),
      { label: 'Rebased range', field: group.range('benchmark_range', 'benchmark_low', 'benchmark_high'), unit },
    ]} />
    <EvidenceSource fields={benchmark.fields} legacy={benchmark.record} label="Published benchmark source"
      fallbackUrl={evidenceText(benchmark.read('source'))} />
  </section>
}
