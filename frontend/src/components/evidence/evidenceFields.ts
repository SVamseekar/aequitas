import type { FieldState, SchemeScreen, SectionItem } from '@/api/types'
import { evidenceReason, fieldPointer, fieldText, readField } from '@/components/fieldState/fieldState'

export type EvidenceFields = SchemeScreen['fields']

export interface EvidenceMetric {
  label: string
  field: FieldState
  unit?: string
  digits?: number
  maxDigits?: number
  grouping?: boolean
  divisor?: number
  prefix?: string
}

export function missingEvidence(reason = 'The selected pack does not supply this field.'): FieldState {
  return { state: 'null', value: null, reason }
}

/** Compatibility for older section payloads. Typed pointers always take precedence. */
export function evidenceField(
  fields: EvidenceFields | undefined,
  key: string,
  legacy: Record<string, unknown> = {},
  fallbackReason?: string,
): FieldState {
  const typed = fields?.[fieldPointer([key])]
  if (typed) return typed
  const field = readField(legacy, key, { fallbackReason })
  switch (field.kind) {
    case 'range':
      if (field.low !== undefined && field.high !== undefined) {
        return { state: 'range', low: field.low, high: field.high }
      }
      return missingEvidence(field.reason)
    case 'value':
      return field.value === undefined ? missingEvidence(field.reason) : { state: 'value', value: field.value }
    case 'partial':
      return {
        state: 'partial', value: field.value ?? null, low: field.low ?? null, high: field.high ?? null,
        reason: field.reason ?? 'Only part of this field is available.',
      }
    case 'null':
      return missingEvidence(field.reason)
  }
}

export function evidenceNumber(field?: FieldState) {
  if (field?.state !== 'value' && field?.state !== 'partial') return undefined
  return typeof field.value === 'number' && Number.isFinite(field.value) ? field.value : undefined
}

export function sectionMetric(section: SectionItem, key: string): FieldState {
  return evidenceField(section.fields, key, section.stats, evidenceReason(section.chart_data))
}

export function evidenceText(field?: FieldState) {
  return field?.state === 'value' || field?.state === 'partial' ? fieldText(field.value) : undefined
}

export function evidenceHasValue(field?: FieldState): boolean {
  if (!field || field.state === 'null') return false
  return field.state === 'value' || field.state === 'range' ||
    field.value != null || field.low != null || field.high != null
}

/** Rebase JSON Pointers to a nested study, parameter, or scenario row. */
export function nestedEvidence(fields: EvidenceFields | undefined, pointer: string): EvidenceFields {
  return Object.fromEntries(Object.entries(fields ?? {}).flatMap(([key, field]) =>
    key.startsWith(pointer + '/') ? [[key.slice(pointer.length), field]] : [],
  ))
}

export function humanFieldName(key: string) {
  return key.replaceAll('_', ' ').replace(/^./, first => first.toUpperCase())
}

