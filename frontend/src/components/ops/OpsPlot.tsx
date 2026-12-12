import { useEffect, useRef } from 'react'
import * as Plot from '@/components/charts/plot'
import { fieldNumber } from '@/components/fieldState/fieldState'
import { useChartWidth } from '@/hooks/useChartWidth'

export function OpsPlot({ rows, label }: { rows: { name: string; n_updates: number }[]; label: string }) {
  const container = useRef<HTMLDivElement>(null), target = useRef<HTMLDivElement>(null)
  const width = useChartWidth(container, 650)
  useEffect(() => {
    if (!target.current) return
    const observed = rows.filter(row => fieldNumber(row.n_updates))
    if (!observed.length) {
      target.current.replaceChildren()
      return
    }
    const chart = Plot.plot({ width, height: 300, marginLeft: 56, marginBottom: 75, marginTop: 30,
      x: { label: null, tickRotate: -20 }, y: { label: 'Number of updates', grid: true },
      marks: [Plot.barY(observed, { x: 'name', y: 'n_updates', fill: '#76a4bb', tip: true, title: row => `${row.name}: ${row.n_updates.toLocaleString('en-GB')} updates` }), Plot.text(observed, { x: 'name', y: 'n_updates', text: row => row.n_updates.toLocaleString('en-GB'), dy: -8, fontSize: 10 }), Plot.ruleY([0])] })
    target.current.replaceChildren(chart)
    return () => chart.remove()
  }, [rows, width])
  if (!rows.some(row => fieldNumber(row.n_updates))) return null
  return <div ref={container}><div role='img' aria-label={label} ref={target} /></div>
}
