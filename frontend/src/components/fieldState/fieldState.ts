export type FieldScalar = number | string | boolean

export interface FieldState {
  kind: 'value' | 'range' | 'null' | 'partial'
  value?: FieldScalar
  low?: number
  high?: number
  reason?: string
  unit?: string
}

export const fieldRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}

export const fieldText = (value: unknown) =>
  typeof value === 'string' && value.trim() ? value : undefined

export const fieldNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value)

function scalar(value: unknown): FieldScalar | undefined {
  if (fieldNumber(value) || typeof value === 'boolean') return value
  return fieldText(value)
}

export function isFieldEnvelope(value: unknown): boolean {
  const field = fieldRecord(value)
  return ['value', 'range', 'null', 'partial'].some(kind => (field.kind ?? field.state) === kind)
    || 'low' in field || 'high' in field
    || ('value' in field && ('unit' in field || 'reason' in field || 'unavailable' in field || 'partial' in field))
}

export function reasonFor(record: Record<string, unknown>, key: string) {
  return fieldText(fieldRecord(record.unavailable)[key])
}

export function evidenceReason(record: Record<string, unknown>) {
  return fieldText(record.reason) ?? fieldText(record.omit_reason) ?? fieldText(record.empty_reason)
}

/** Adapt a supplied field. Broader scope reasons apply only when observations are missing. */
export function readField(
  record: Record<string, unknown>,
  key: string,
  options: {
    unit?: string
    reason?: string
    fallbackReason?: string
    bounds?: { low: string; high: string }
  } = {},
): FieldState {
  const raw = record[key]
  const envelope = fieldRecord(raw)
  const kind = envelope.kind ?? envelope.state
  const bounded = options.bounds ?? (key === 'value' && !isFieldEnvelope(raw) && ('low' in record || 'high' in record) ? { low: 'low', high: 'high' } : undefined)
  const lowKey = bounded?.low ?? 'low'
  const highKey = bounded?.high ?? 'high'
  const fields = bounded ? record : envelope
  const low = fields[lowKey]
  const high = fields[highKey]
  const value = kind === 'null' ? undefined : scalar(isFieldEnvelope(raw) ? envelope.value : raw)
  const reason = fieldText(envelope.reason) ?? reasonFor(envelope, 'value') ?? reasonFor(record, key) ?? fieldText(record[`${key}_reason`]) ?? options.reason
  const endpointReasons = [...new Set([reasonFor(fields, lowKey), reasonFor(fields, highKey)].filter(Boolean))].join(' ')
  const fallback = evidenceReason(record) ?? options.fallbackReason
  const unit = fieldText(envelope.unit) ?? options.unit
  const context = unit ? { unit } : {}
  const partial = kind === 'partial' || envelope.partial === true
  if (kind !== 'null' && fieldNumber(low) && fieldNumber(high) && low <= high) {
    return partial ? { kind: 'partial', low, high, reason, ...context } : { kind: 'range', low, high, ...context }
  }
  if (kind !== 'null' && fieldNumber(low) !== fieldNumber(high)) {
    return {
      kind: 'partial',
      ...(fieldNumber(low) ? { low } : {}),
      ...(fieldNumber(high) ? { high } : {}),
      ...(value === undefined ? {} : { value }),
      reason: reason ?? (endpointReasons || fallback || 'One endpoint is unavailable.'),
      ...context,
    }
  }
  if (value !== undefined) {
    return partial ? { kind: 'partial', value, reason, ...context } : { kind: 'value', value, ...context }
  }
  if (partial) return { kind: 'partial', reason: reason ?? fallback, ...context }
  return { kind: 'null', reason: reason ?? (endpointReasons || fallback), ...context }
}

export const fieldPointer = (path: string[]) => '/' + path.map(key => key.replaceAll('~', '~0').replaceAll('/', '~1')).join('/')

export function indexFieldPaths(fields: Record<string, unknown>) {
  const keysByParent = new Map<string, string[]>()
  for (const pointer of Object.keys(fields)) {
    const separator = pointer.lastIndexOf('/')
    const parent = pointer.slice(0, separator)
    const key = pointer.slice(separator + 1).replaceAll('~1', '/').replaceAll('~0', '~')
    const keys = keysByParent.get(parent) ?? []
    keys.push(key)
    keysByParent.set(parent, keys)
  }
  return keysByParent
}
