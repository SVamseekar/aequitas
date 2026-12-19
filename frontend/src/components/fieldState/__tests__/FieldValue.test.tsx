import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { FieldValue } from '../FieldValue'
import { readField } from '../fieldState'

const fixtures = [
  { country: 'England', unit: 'trips/day', reason: 'No weekday timetable' },
  { country: 'Netherlands', unit: 'routes', reason: 'No matching buurt' },
  { country: 'Ireland', unit: 'people', reason: 'No matching Small Area' },
  { country: 'France', unit: 'EUR/year', reason: 'AOM operating costs unavailable' },
]

describe.each(fixtures)('$country field states', ({ unit, reason }) => {
  it('renders zero, ranges, null reasons, and observed partial values', () => {
    render(<>
      <FieldValue state={readField({ metric: 0 }, 'metric', { unit })} />
      <FieldValue state={readField({ metric: { low: 12, high: 24, unit } }, 'metric')} />
      <FieldValue state={readField({ metric: null, unavailable: { metric: reason }, reason: 'General scope' }, 'metric')} />
      <FieldValue state={readField({ metric: { kind: 'partial', value: 7, reason, unit } }, 'metric')} />
    </>)
    expect(screen.getByText(`0 ${unit}`)).toBeVisible()
    expect(screen.getByText(`12–24 ${unit}`)).toBeVisible()
    expect(screen.getByText('Unavailable')).toBeVisible()
    expect(screen.getByText('Partial')).toBeVisible()
    expect(screen.getByText(`7 ${unit}`)).toBeVisible()
    expect(screen.getAllByText(reason)).toHaveLength(2)
    expect(screen.queryByText('General scope')).toBeNull()
  })

  it('announces loading and request failures', () => {
    render(<><FieldValue status="loading" /><FieldValue status="error" reason={reason} /></>)
    expect(screen.getByRole('status')).toHaveTextContent('Loading')
    expect(screen.getByRole('alert')).toHaveTextContent(reason)
  })
})

it('retains the available endpoint without inventing the other one or a midpoint', () => {
  expect(readField({ metric: { low: 0, high: null, unavailable: { high: 'Upper estimate missing' } } }, 'metric'))
    .toEqual({ kind: 'partial', low: 0, reason: 'Upper estimate missing' })
  expect(readField({ metric: Infinity }, 'metric').kind).toBe('null')
})
