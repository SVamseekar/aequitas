import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import BoxViolinChart from '../BoxViolinChart'
import { DataTable } from '../DataTable'

describe('Stored route distributions',()=>{
  it('preserves zero minima and plots only supplied finite outliers without inventing a density',()=>{
    render(<BoxViolinChart chartData={{unit:'km',groups:[{label:'Actual region',min:0,q1:5,median:10,q3:15,max:40,outliers:[40,null]}]}} />)
    const plot=screen.getByRole('img')
    expect(plot).toHaveTextContent('km')
    expect(plot.querySelectorAll('[aria-label="dot"] circle')).toHaveLength(1)
    expect(screen.getByText(/No density curve is inferred/)).toBeInTheDocument()
  })
  it('keeps missing and invalid quartiles unavailable',()=>{
    render(<BoxViolinChart chartData={{groups:[{label:'Missing',min:0,q1:null,median:10,q3:15,max:40},{label:'Invalid',min:0,q1:20,median:10,q3:15,max:40}]}} />)
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.getByText('No complete distribution observations are available.')).toBeInTheDocument()
  })
  it('renders the stored regional quartiles when route-length bins are also supplied', () => {
    render(<BoxViolinChart chartData={{
      title: 'Route length distribution',
      unit: 'km',
      groups: [{ label: 'Bretagne', min: 2, q1: 4, median: 6, q3: 8, max: 10 }],
      bins: [{ label: '0–5 km', value: 2 }, { label: '5–10 km', value: 3 }],
    }} />)
    const plot = screen.getByRole('img', { name: 'Route length distribution' })
    expect(plot).toHaveTextContent('Bretagne')
    expect(plot).toHaveTextContent('km')
  })
})

it('rounds full-precision boxplot values in the accessible table', () => {
  render(<DataTable chartData={{
    type: 'box_violin',
    unit: 'km',
    groups: [{
      label: 'Bretagne', min: 2.012345, q1: 4.125, median: 6.234567,
      q3: 8.345678, max: 10.789012, outliers: [10.789012],
    }],
  }} />)
  expect(screen.getByText('4.12 km')).toBeInTheDocument()
  expect(screen.getAllByText('10.79 km')).toHaveLength(2)
})

it('formats unrounded HHI and France readiness scores in the accessible DataTable', () => {
  const hhi = render(<DataTable chartData={{
    type: 'gauge',
    unit: 'HHI',
    markers: [{ label: 'Grand Est', value: 1500.01234 }],
  }} />)
  expect(screen.getByText('1,500 HHI')).toBeInTheDocument()
  hhi.unmount()

  render(<DataTable chartData={{
    type: 'horizontal_bar',
    title: 'AOM governance readiness',
    x_label: 'Readiness score (0–100)',
    data: [{ label: 'Bretagne', value: 62.75308314 }],
  }} />)
  expect(screen.getByText('62.75')).toBeInTheDocument()
  expect(screen.queryByText('62.75308314')).not.toBeInTheDocument()
})
