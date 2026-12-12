import { useEffect, useRef } from 'react'
import * as Plot from '@/components/charts/plot'
import type { FieldState } from '@/api/types'
import { useChartWidth } from '@/hooks/useChartWidth'
import { fieldNumber } from '@/components/fieldState/fieldState'
import { formatMaxDigits } from '@/lib/serviceData'
import { hasScenarioMark } from './scenarioEvidenceFields'

export interface ScenarioPlotRow {
  id: string
  name: string
  field: FieldState
  vintage?: string
}

export function ScenarioPlot({ rows, name, unit, domain, maxDigits }: {
  rows: ScenarioPlotRow[]; name: string; unit: string; domain?: [number, number]; maxDigits?: number
}) {
  const container = useRef<HTMLDivElement>(null)
  const target = useRef<HTMLDivElement>(null)
  const width = useChartWidth(container, 260)
  useEffect(() => {
    const data = rows.flatMap(row => {
      const { field } = row
      if (!hasScenarioMark(field)) return []
      const low = 'low' in field && fieldNumber(field.low) ? field.low : undefined
      const high = 'high' in field && fieldNumber(field.high) ? field.high : undefined
      const value = 'value' in field && fieldNumber(field.value) ? field.value : undefined
      return [{ ...row, low, high, value, partial: field.state === 'partial' }]
    })
    const intervals = data.filter(row => row.low !== undefined && row.high !== undefined)
    const points = data.flatMap(row => {
      if (row.low !== undefined || row.high !== undefined) {
        return [row.low, row.high].flatMap(value => value === undefined ? [] : [{ ...row, position: value }])
      }
      return row.value === undefined ? [] : [{ ...row, position: row.value }]
    })
    const scalars = data.filter(row => row.value !== undefined && row.low === undefined && row.high === undefined && !row.partial)
    const endpoints = points.filter(row => row.low !== undefined || row.high !== undefined || row.position === 0 || row.partial)
    const labels = new Map(rows.map(row => [row.id, row]))
    const formatValue = (value: number) => maxDigits === undefined
      ? value.toLocaleString('en-GB')
      : formatMaxDigits(value, maxDigits)
    const tooltip = (row: { name: string; vintage?: string }, value: number | undefined) => [
      row.name, value === undefined ? undefined : `${formatValue(value)} ${unit}`, row.vintage,
    ].filter(Boolean).join('\n')
    const chart = Plot.plot({
      width, height: Math.max(135, rows.length * 44 + 48),
      marginLeft: Math.min(156, width * .47), marginRight: 15, marginTop: 10, marginBottom: 40,
      x: { zero: true, label: unit, ticks: 3, domain },
      y: { domain: rows.map(row => row.id), label: null, tickSize: 0, tickFormat: id => {
        const row = labels.get(id)
        if (!row) return id
        const name = row.name.length > 19 ? row.name.slice(0, 18) + '…' : row.name
        return row.vintage ? `${name}\n${row.vintage}` : name
      } },
      marks: [
        Plot.ruleX([0], { stroke: '#9b948b' }),
        Plot.barX(scalars, { x: 'value', y: 'id', fill: '#a84c29', insetTop: 9, insetBottom: 9,
          title: row => tooltip(row, row.value) }),
        Plot.ruleY(intervals, { x1: 'low', x2: 'high', y: 'id', stroke: '#a84c29', strokeWidth: 3 }),
        Plot.dot(endpoints.filter(row => !row.partial), { x: 'position', y: 'id', r: 4, fill: '#a84c29',
          title: row => tooltip(row, row.position) }),
        Plot.dot(endpoints.filter(row => row.partial), { x: 'position', y: 'id', r: 4, stroke: '#a84c29', fill: 'white',
          title: row => tooltip(row, row.position) }),
      ],
    })
    target.current?.replaceChildren(chart)
    return () => chart.remove()
  }, [rows, unit, width, domain, maxDigits])

  return <div ref={container}><div ref={target} role="img" aria-label={name} /></div>
}
