import type { ReactNode } from 'react'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { NullReason } from '@/components/fieldState/NullReason'
import { formatMaxDigits } from '@/lib/serviceData'
import {
  evidenceReason, fieldPointer, fieldRecord, fieldText,
} from '@/components/fieldState/fieldState'

import {
  evidenceField, evidenceText, humanFieldName, missingEvidence, nestedEvidence,
  type EvidenceFields, type EvidenceMetric,
} from './evidenceFields'

export function EvidenceValue({ field, unit, digits, maxDigits, grouping = true, divisor = 1, prefix = '' }: Omit<EvidenceMetric, 'label'>) {
  return <FieldValue state={{
    kind: field.state, unit,
    value: 'value' in field ? field.value ?? undefined : undefined,
    low: 'low' in field ? field.low ?? undefined : undefined,
    high: 'high' in field ? field.high ?? undefined : undefined,
    reason: 'reason' in field ? field.reason : undefined,
  }} format={value => {
    if (typeof value === 'boolean') return value ? 'Yes' : 'No'
    if (typeof value !== 'number') return value
    const scaled = value / divisor
    if (maxDigits !== undefined) {
      return prefix + formatMaxDigits(scaled, maxDigits, grouping)
    }
    const precision = digits === undefined ? { maximumSignificantDigits: 15 }
      : { minimumFractionDigits: digits, maximumFractionDigits: digits }
    return prefix + scaled.toLocaleString('en-GB', { ...precision, useGrouping: grouping })
  }} />
}

export function EvidenceDetails({ metrics }: { metrics: EvidenceMetric[] }) {
  if (!metrics.length) return null
  return <dl className="network-summary">{metrics.map(({ label, ...metric }) =>
    <div key={label}><dt>{label}</dt><dd><EvidenceValue {...metric} /></dd></div>,
  )}</dl>
}

function evidenceRows(fields: EvidenceFields | undefined, key: string, legacy: Record<string, unknown>) {
  const path = fieldPointer([key])
  const nested = nestedEvidence(fields, path)
  const stored = Array.isArray(legacy[key]) ? legacy[key].map(fieldRecord) : []
  const indices = new Set(Object.keys(nested).map(pointer => Number(pointer.split('/')[1])).filter(Number.isInteger))
  stored.forEach((_, index) => indices.add(index))
  return Array.from(indices).sort((a, b) => a - b).map(index => ({
    index,
    fields: nestedEvidence(nested, '/' + index),
    legacy: stored[index] ?? {},
  }))
}

export function EvidenceNotes({ fields, legacy = {} }: { fields?: EvidenceFields; legacy?: Record<string, unknown> }) {
  const notes = nestedEvidence(fields, '/qualifications')
  const values = Object.values(notes).map(evidenceText)
  if (!values.length && Array.isArray(legacy.qualifications)) values.push(...legacy.qualifications.map(fieldText))
  const reason = evidenceText(fields?.['/reason']) ?? evidenceReason(legacy)
  return <>{reason && <div><NullReason reason={reason} /></div>}{Array.from(new Set(values)).map(note => note && <p key={note}>{note}</p>)}</>
}

function sourceDetails(fields: EvidenceFields | undefined, legacy: Record<string, unknown> = {}, showValue: boolean) {
  const field = (key: string) => evidenceField(fields, key, legacy)
  const available = (key: string) => fields?.[fieldPointer([key])] !== undefined || key in legacy
  const title = evidenceText(field('source_title')) ?? evidenceText(field('title')) ?? evidenceText(field('citation'))
  const url = evidenceText(field('url')) ?? evidenceText(field('source_url'))
  const keys = [
    ['source_file', 'Source file'], ['file', 'Source file'], ['local_file', 'Local source file'],
    ['table_page', 'Page or table'], ['page', 'Page'], ['source_year', 'Source year'],
    ['source_date', 'Source date'], ['source_price_year', 'Source price year'], ['price_base', 'Published price base'],
    ['sha256', 'SHA-256'], ['status', 'Source status'], ['download_status', 'Download status'], ['notes', 'Source notes'],
  ] as const
  const metadata: EvidenceMetric[] = keys.filter(([key]) => available(key)).map(([key, label]) => ({
    label, field: field(key), grouping: key !== 'source_year' && key !== 'source_price_year' && key !== 'price_base',
  }))
  if (showValue) {
    const publishedUnit = evidenceText(field('unit'))
    if (available('value') && publishedUnit) metadata.push({ label: 'Published value', field: field('value'), unit: publishedUnit })
    for (const [pointer, value] of Object.entries(nestedEvidence(fields, '/value'))) {
      metadata.push({ label: humanFieldName(pointer.slice(1).replaceAll('/', ' / ')), field: value })
    }
  }
  return { title, url, metadata }
}

export function EvidenceSource({ fields, legacy, label = 'Source', fallbackUrl, showValue = false }: {
  fields?: EvidenceFields; legacy?: Record<string, unknown>; label?: string; fallbackUrl?: string; showValue?: boolean
}) {
  const { title, url, metadata } = sourceDetails(fields, legacy, showValue)
  const link = url ?? fallbackUrl
  if (!title && !link && !metadata.length) return null
  return <div className="min-w-0 break-words">
    {link && /^https?:\/\//i.test(link) ? <a className="app-text-link" href={link}>{title ?? label}</a>
      : <span>{title ?? label}</span>}
    <EvidenceDetails metrics={metadata} />
  </div>
}

export function EvidenceSources({ fields, legacy = {}, arrays = [], records = [] }: {
  fields?: EvidenceFields; legacy?: Record<string, unknown>; arrays?: string[]; records?: string[]
}) {
  const sources = [
    ...records.map(key => ({ key, fields: nestedEvidence(fields, fieldPointer([key])), legacy: fieldRecord(legacy[key]) })),
    ...arrays.flatMap(key => evidenceRows(fields, key, legacy).map(row => ({ ...row, key: key + '/' + row.index }))),
  ].filter(item => Object.keys(item.fields).length || Object.keys(item.legacy).length)
  if (!sources.length) return null
  return <div><h3>Study and model sources</h3><ul>{sources.map(source => <li key={source.key}
    className="mb-3"><EvidenceSource fields={source.fields} legacy={source.legacy} label={humanFieldName(source.key.split('/')[0])} showValue /></li>)}</ul></div>
}

export function UnstoredEvidenceSources({ fields, legacy = {} }: { fields?: EvidenceFields; legacy?: Record<string, unknown> }) {
  const rows = evidenceRows(fields, 'unstored_sources', legacy)
  if (!rows.length) return null
  return <div><h3>Cited sources without a stored receipt</h3><ul>{rows.map(row => {
    const parameter = evidenceText(evidenceField(row.fields, 'parameter', row.legacy))
    return <li key={row.index}>
      {parameter && <strong>{humanFieldName(parameter)}</strong>}
      <EvidenceSource fields={row.fields} legacy={row.legacy} label="Published reference" />
    </li>
  })}</ul></div>
}

export function EvidenceTable({ name, columns, children }: {
  name: string; columns: readonly string[]; children: ReactNode
}) {
  return <div className="access-table-scroll focus-visible:outline-2 focus-visible:outline-ring my-3"
    tabIndex={0} role="region" aria-label={name + ' table'}>
    <table aria-label={name}>
      <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
      <tbody>{children}</tbody>
    </table>
  </div>
}

export function AomProvenance({ fields, legacy = {} }: { fields?: EvidenceFields; legacy?: Record<string, unknown> }) {
  const rows = evidenceRows(fields, 'aom_outturn', legacy)
  if (!rows.length) return null
  return <div><h3>AOM outturn provenance</h3>
    <EvidenceTable name="AOM outturn provenance" columns={['AOM ID', 'Year', 'Scope', 'Source', 'Includes deadhead', 'Calibration outcome']}>
      {rows.map(row => {
        const field = (key: string) => evidenceField(row.fields, key, row.legacy)
        const reason = evidenceText(field('calibration_reason'))
        const outcome = row.fields['/calibration_outcome'] ?? (reason
          ? { state: 'value', value: reason } as const
          : row.fields['/calibration_reason'] || 'calibration_reason' in row.legacy
            ? { state: 'value', value: 'No calibration issue recorded' } as const : missingEvidence())
        return <tr key={row.index}>
          <th scope="row"><EvidenceValue field={field('aom_id')} /></th>
          <td><EvidenceValue field={field('year')} grouping={false} /></td>
          <td><EvidenceValue field={field('scope')} /></td>
          <td><EvidenceSource fields={row.fields} legacy={row.legacy} label="Outturn source" /></td>
          <td><EvidenceValue field={field('includes_deadhead')} /></td>
          <td><EvidenceValue field={outcome} />
            {evidenceText(field('method')) && <div><EvidenceValue field={field('method')} /></div>}
          </td>
        </tr>
      })}
    </EvidenceTable>
  </div>
}
