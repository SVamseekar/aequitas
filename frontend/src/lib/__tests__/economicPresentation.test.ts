import { describe, expect, it } from 'vitest'
import type { SectionItem } from '@/api/types'
import { bcrEvidence, economyMetrics } from '../economicPresentation'

const section = (id: string, stats: Record<string, unknown>): SectionItem => ({
  section_id: id, dimension: 'economic', stats, chart_data: {}, narrative: '', suppressed: false,
})

describe('Economic display units', () => {
  it('retains source pounds and scales annual benefits only at display time', () => {
    const metrics = economyMetrics(section('j1_economic_value', { annual_benefit: 1387205664.4825418, n_trips: 589409897.59, vot: 8.49 }))
    expect(metrics).toMatchObject([
      { field: { state: 'value', value: 1387205664.4825418 }, prefix: '£', divisor: 1e6, digits: 1 },
      { field: { state: 'value', value: 589409897.59 }, divisor: 1e6, digits: 1 },
      { field: { state: 'value', value: 8.49 }, prefix: '£', divisor: 1, digits: 2 },
    ])
    expect(economyMetrics(section('j4_investment_priority', { national_avg: 34165.4568 }))[0]).toMatchObject({
      label: 'Average investment gap', field: { state: 'value', value: 34165.4568 }, unit: 'per year', prefix: '£', digits: 2,
    })
  })

  it('retains carbon value in thousands, BCR precision and missing-versus-zero', () => {
    const carbon = economyMetrics(section('j3_carbon', { co2_value_k: 1838.6165, co2_saving_tonnes: 0, carbon_price: null }))
    expect(carbon).toMatchObject([
      { field: { state: 'value', value: 0 }, unit: 'tCO₂e/year', digits: 1 },
      { field: { state: 'null', value: null } },
      { field: { state: 'value', value: 1838.6165 }, prefix: '£', unit: 'thousand / year', divisor: 1 },
    ])
    for (const bcr of [0, 1.15]) expect(economyMetrics(section('j2_bcr', { bcr }))[0]).toMatchObject({
      digits: 2, field: { state: 'value', value: bcr },
    })
    expect(bcrEvidence(section('j2_bcr', { bcr: null })).central.state).toBe('null')
  })

  it.each([{ bcr: 0 }, { time_benefit: 100 }, { pv_benefits: 100 }])(
    'keeps the appraisal period for a finite result (%j)', result => {
      const metrics = economyMetrics(section('j2_bcr', { ...result, appraisal_years: 15 }))
      expect(metrics.find(row => row.label === 'Appraisal period')?.field).toEqual({ state: 'value', value: 15 })
    },
  )
})

it('keeps a typed national sensitivity interval separate from its missing central value', () => {
  const evidence = { ...section('j2_bcr', { bcr: 99 }), fields: {
    '/bcr': { state: 'null', value: null, reason: 'No central ratio' },
    '/bcr_range': { state: 'range', low: 0, high: 1.8 },
  } } satisfies SectionItem
  expect(bcrEvidence(evidence)).toEqual({
    central: { state: 'null', value: null, reason: 'No central ratio' },
    range: { state: 'range', low: 0, high: 1.8 },
  })
})

it('uses the stored reviewed case endpoints when the exhibit has no combined interval', () => {
  const evidence = { ...section('j2_bcr', {}), appraisal: { kind: 'reviewed', fields: {
    '/sensitivity/low/bcr': { state: 'value', value: 1.6 },
    '/sensitivity/high/bcr': { state: 'value', value: 0.85 },
  } } } satisfies SectionItem
  expect(bcrEvidence(evidence).range).toEqual({ state: 'range', low: 0.85, high: 1.6 })
})

it('keeps the coverage reason when a stored sensitivity case is partial', () => {
  const evidence = { ...section('j2_bcr', {}), appraisal: { kind: 'reviewed', fields: {
    '/sensitivity/low/bcr': { state: 'partial', value: 0.8, low: null, high: null, reason: 'Only priced routes are covered.' },
    '/sensitivity/high/bcr': { state: 'value', value: 1.6 },
  } } } satisfies SectionItem
  expect(bcrEvidence(evidence).range).toEqual({
    state: 'partial', low: 0.8, high: 1.6, value: null, reason: 'Only priced routes are covered.',
  })
})
