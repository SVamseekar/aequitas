import { useEffect, useRef } from 'react'
import * as Plot from '@observablehq/plot'
import { useChartWidth } from '@/hooks/useChartWidth'
import { CATEGORICAL } from '@/lib/colours'

export interface ScenarioPlotRow {
  name: string
  population: number | null
  cost: number | null
  co2: number | null
  priceYear: number | null
}
type Metric = 'population' | 'cost' | 'co2'

function shortName(name: string) {
  if (name.startsWith('Frequency restoration')) return 'Frequency\nrestoration'
  if (name.startsWith('Last bus')) return 'Evening service'
  if (name.startsWith('DRT')) return 'Rural DRT'
  if (name.startsWith('Bus Services Act')) return 'Franchise'
  return name.length > 20 ? `${name.slice(0, 19)}…` : name
}

export function ScenarioPlot({ rows, metric, unit, showRowPriceYear = false }: {
  rows: ScenarioPlotRow[]; metric: Metric; unit: string; showRowPriceYear?: boolean
}) {
  const container = useRef<HTMLDivElement>(null)
  const target = useRef<HTMLDivElement>(null)
  const width = useChartWidth(container, 260)
  useEffect(() => {
    if (!target.current) return
    const data = rows.flatMap(row => row[metric] === null ? [] : [{
      ...row, value: row[metric], position: row[metric] / (metric === 'population' ? 1_000_000 : 1),
    }])
    const priceYears = new Map(data.map(row => [row.name, row.priceYear]))
    const tickFormat = (name: string) => {
      const year = priceYears.get(name)
      return showRowPriceYear && year != null ? `${shortName(name)}\n${year} prices` : shortName(name)
    }
    const chart = Plot.plot({
      width, height: 220, marginLeft: 86, marginRight: 42, marginTop: 12, marginBottom: 40,
      x: { zero: true, label: unit, ticks: 3 },
      y: { domain: rows.map(row => row.name), label: null, tickFormat, tickSize: 0 },
      color: { domain: rows.map(row => row.name), range: [...CATEGORICAL] },
      marks: [
        Plot.ruleX([0], { stroke: '#c5c0b8' }),
        Plot.barX(data, { x: 'position', y: 'name', fill: metric === 'co2' ? '#dd7138' : 'name',
          tip: true, title: row => {
            const value = row.value.toLocaleString('en-GB', { maximumFractionDigits: 1 })
            const year = showRowPriceYear && row.priceYear !== null ? ` (${row.priceYear} prices)` : ''
            return `${row.name}\n${value} ${metric === 'population' ? 'people' : unit}${year}`
          } }),
        Plot.text(data, { x: 'position', y: 'name', text: row => metric === 'population' ? `${row.position.toFixed(2)}m` : row.value.toLocaleString('en-GB', { maximumFractionDigits: 1 }), dx: 4, textAnchor: 'start', fontSize: 10 }),
      ],
    })
    target.current.replaceChildren(chart)
    return () => chart.remove()
  }, [rows, metric, unit, showRowPriceYear, width])
  return <div ref={container}><div ref={target} role='img' aria-label={`Scenario ${metric} comparison`} /></div>
}
