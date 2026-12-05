import type { FieldState, SectionAppraisal } from '@/api/types'
import {
  AomProvenance, EvidenceDetails, EvidenceNotes, EvidenceSource, EvidenceTable, EvidenceValue,
  UnstoredEvidenceSources,
} from '@/components/evidence/EvidenceBlocks'
import { evidenceField, evidenceText, humanFieldName, nestedEvidence } from '@/components/evidence/evidenceFields'
import { fieldPointer, fieldRecord } from '@/components/fieldState/fieldState'

const flows = [
  ['additional_trips', 'Additional passenger journeys', 'journeys/year'],
  ['time_benefit', 'Passenger time benefit', 'money'],
  ['operating_cost', 'Operating cost', 'money'],
  ['fare_revenue', 'Fare revenue', 'money'],
  ['net_tonnes_saved', 'Net emissions saved', 'tCO₂e/year'],
  ['carbon_benefit', 'Carbon benefit', 'money'],
  ['external_benefit', 'Other external benefits', 'money'],
] as const

const caseFields = [
  ['pv_benefits', 'PV benefits'], ['pv_costs', 'PV costs'], ['npv', 'NPV'],
  ['pv_net_public_expenditure', 'PV net public expenditure'], ['bcr', 'BCR'], ['vfm_band', 'VfM category'],
  ['wider_impact_pv', 'Wider impacts (separate PV)'],
] as const

export function BusAppraisal({ stats = {}, appraisal }: { stats?: Record<string, unknown>; appraisal?: SectionAppraisal | null }) {
  const fields = appraisal?.fields
  const field = (key: string) => evidenceField(fields, key, stats)
  const supplied = (key: string) => fields?.[fieldPointer([key])] !== undefined || key in stats
  const currency = evidenceText(field('currency'))
  const study = nestedEvidence(fields, '/scheme_evidence')
  const sensitivity = nestedEvidence(fields, '/sensitivity')
  const legacySensitivity = fieldRecord(stats.sensitivity)
  const parameters = nestedEvidence(fields, '/parameter_sources')
  const legacyParameters = fieldRecord(stats.parameter_sources)
  const parameterNames = new Set([
    ...Object.keys(legacyParameters),
    ...Object.keys(parameters).map(path => path.split('/')[1].replaceAll('~1', '/').replaceAll('~0', '~')),
  ])
  const cases = ['low', 'central', 'high'].flatMap(name => {
    const typed = nestedEvidence(sensitivity, '/' + name)
    const legacy = fieldRecord(legacySensitivity[name])
    return Object.keys(typed).length || Object.keys(legacy).length ? [{ name, typed, legacy }] : []
  })
  const publicExpenditure = cases.some(row =>
    row.typed['/pv_net_public_expenditure']?.state !== undefined && row.typed['/pv_net_public_expenditure'].state !== 'null' ||
    row.legacy.pv_net_public_expenditure != null,
  )
  const columns = caseFields.filter(([key]) => key !== 'pv_net_public_expenditure' || publicExpenditure)
  const indicative = field('indicative')
  const vintage = [
    ['opening_year', 'Opening year'], ['price_year', 'Price year'], ['appraisal_years', 'Appraisal period'],
  ].flatMap(([key, label]) => supplied(key) ? [{ label, field: field(key), digits: 0, grouping: key === 'appraisal_years', unit: key === 'appraisal_years' ? 'years' : undefined }] : [])
  return <section className="app-panel">
    <h2>Bus scheme appraisal</h2>
    {appraisal?.kind === 'reviewed' && <strong>Reviewed</strong>}
    {(appraisal?.kind === 'indicative' || (indicative.state === 'value' && indicative.value === true)) && <strong>Indicative</strong>}
    {appraisal?.kind === 'unavailable' && <strong>Unavailable</strong>}
    <EvidenceNotes fields={fields} legacy={stats} />
    <EvidenceSource fields={study} legacy={fieldRecord(stats.scheme_evidence)} label="Appraisal study"
      fallbackUrl={evidenceText(field('appraisal_source'))} />
    <EvidenceDetails metrics={vintage} />
    {flows.some(([key]) => supplied(key)) && <EvidenceTable name="Opening-year appraisal" columns={['Component', 'Central estimate']}>
      {flows.map(([key, label, unit]) => <tr key={key}>
        <th scope="row">{label}</th>
        <td><EvidenceValue field={field(key)} digits={2} unit={unit === 'money' ? currency && `${currency}/year` : unit} /></td>
      </tr>)}
    </EvidenceTable>}
    {cases.length > 0 && <EvidenceTable name="Appraisal sensitivity" columns={['Case', ...columns.map(([, label]) => label)]}>
      {cases.map(({ name, typed, legacy }) => {
        const read = (key: string) => evidenceField(typed, key, legacy, evidenceText(field('reason')))
        const indicative = read('indicative')
        return <tr key={name}>
          <th scope="row">{humanFieldName(name)}{indicative.state === 'value' && indicative.value === true && ' · Indicative'}</th>
          {columns.map(([key]) => <td key={key}>
            <EvidenceValue field={read(key)} digits={2} unit={key === 'bcr' || key === 'vfm_band' ? undefined : currency} />
          </td>)}
        </tr>
      })}
    </EvidenceTable>}
    {publicExpenditure && <p>The ratio equals 1 plus net present value divided by positive discounted net public expenditure.</p>}
    {parameterNames.size > 0 && <details><summary>National appraisal parameters and sources</summary>
      <EvidenceTable name="National appraisal parameters" columns={['Parameter', 'Value', 'Unit', 'Source']}>
        {Array.from(parameterNames).map(name => {
          const pointer = fieldPointer([name])
          const typed = nestedEvidence(parameters, pointer)
          const legacy = fieldRecord(legacyParameters[name])
          const value = evidenceField(typed, 'value', legacy)
          const entries = nestedEvidence(typed, '/value')
          const storedValue = legacy.value
          const storedEntries = Object.entries(fieldRecord(storedValue)).map(([key, entry]) => ({
            label: humanFieldName(key), field: evidenceField(undefined, key, { [key]: entry }),
          }))
          const display: FieldState = Array.isArray(storedValue) && value.state === 'null'
            ? { state: 'value', value: storedValue.join(', ') } : value
          return <tr key={name}><th scope="row">{humanFieldName(name)}</th>
            <td>{Object.keys(entries).length ? <EvidenceDetails metrics={Object.entries(entries).map(([key, field]) => ({
              label: humanFieldName(key.slice(1).replaceAll('/', ' / ')), field,
            }))} /> : storedEntries.length ? <EvidenceDetails metrics={storedEntries} /> : <EvidenceValue field={display} />}</td>
            <td><EvidenceValue field={evidenceField(typed, 'unit', legacy)} /></td>
            <td><EvidenceSource fields={typed} legacy={legacy} label="Parameter source" /></td>
          </tr>
        })}
      </EvidenceTable>
    </details>}
    <AomProvenance fields={fields} legacy={stats} />
    <UnstoredEvidenceSources fields={fields} legacy={stats} />
  </section>
}
