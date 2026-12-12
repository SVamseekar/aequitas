import { NullReason } from './NullReason'
import { fieldNumber,type FieldScalar, type FieldState } from './fieldState'

type Props =
  | { state: FieldState; status?: never; format?: (value: FieldScalar) => string }
  | { status: 'loading'; reason?: string; state?: never }
  | { status: 'error'; reason?: string; state?: never }

function formatDefault(value: FieldScalar): string {
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  return fieldNumber(value) ? value.toLocaleString('en-GB', { maximumSignificantDigits: 15 }) : String(value)
}

export function FieldValue(props: Props) {
  if (props.status === 'loading') return <span role="status">{props.reason ?? 'Loading evidence…'}</span>
  if (props.status === 'error') return <span role="alert">{props.reason ?? 'Could not load evidence.'}</span>

  const { state } = props
  const format = props.format ?? formatDefault
  const { low, high, unit } = state
  const withUnit = (value: string) => unit ? `${value} ${unit}` : value
  const range = low !== undefined && high !== undefined
  const value = range ? withUnit(`${format(low)}–${format(high)}`)
    : state.value !== undefined ? withUnit(format(state.value))
    : low !== undefined ? `Lower bound ${withUnit(format(low))}`
    : high !== undefined ? `Upper bound ${withUnit(format(high))}`
    : undefined
  const label = state.kind === 'null' ? 'Unavailable' : state.kind === 'partial' ? 'Partial' : undefined

  const reason = state.reason ?? (state.kind === 'null' ? 'The selected pack does not supply this field.' : 'Only part of this field is available.')
  return <span data-field-state={state.kind}>
    {value && state.kind !== 'null' && <span>{value}</span>}
    {value && label && state.kind !== 'null' && ' · '}
    {label && <span>{label}</span>}
    {label && <> · <span className="font-normal"><NullReason reason={reason} /></span></>}
  </span>
}
