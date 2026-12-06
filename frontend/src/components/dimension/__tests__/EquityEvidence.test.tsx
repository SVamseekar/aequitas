import {render,screen,within} from '@testing-library/react'
import {MemoryRouter} from 'react-router'
import {describe,it,expect,vi} from 'vitest'
import type {SectionItem} from '@/api/types'
import {EquityEvidence} from '../EquityEvidence'
vi.mock('@/components/charts/ChartRenderer',()=>({ChartRenderer:()=>null}))
const source:SectionItem={section_id:'f1_gini',dimension:'equity',stats:{gini:0,palma:1,concentration_index:0,n_lsoas:12},chart_data:{},narrative:'Guaranteed policy effects',suppressed:false}
describe('reference equity composition',()=>{
 it('retains actual zero measures, source count and working provenance entry',()=>{
  render(<MemoryRouter><EquityEvidence section={source} /></MemoryRouter>)
  expect(screen.getByRole('heading',{name:'Gini coefficient'}).parentElement).toHaveTextContent('0.0000')
  expect(screen.getByText('12')).toBeVisible()
  expect(screen.getByRole('button',{name:'Show Gini coefficient provenance'})).toBeVisible()
  expect(screen.queryByText('Guaranteed policy effects')).toBeNull()
  expect(within(screen.getByRole('region',{name:'Key points'})).getAllByText('0.0000')).toHaveLength(2)
 })
 it('shows the signed CI, exact Palma definition and an unavailable ratio',()=>{
  render(<MemoryRouter><EquityEvidence section={{...source,stats:{...source.stats,palma:null,concentration_index:-0.25}}} /></MemoryRouter>)
  const palma=screen.getByRole('heading',{name:'Palma ratio'}).parentElement!
  expect(palma).toHaveTextContent('Unavailable')
  expect(palma).toHaveTextContent('Service share of the least-deprived 10% divided by the service share of the most-deprived 40%.')
  const ci=screen.getByRole('heading',{name:'Concentration index'}).parentElement!
  expect(ci).toHaveTextContent('-0.2500')
  expect(ci).toHaveTextContent('Negative values indicate concentration among more deprived people.')
 })
 it('keeps suppressed observations unavailable',()=>{
  render(<MemoryRouter><EquityEvidence section={{...source,suppressed:true}} /></MemoryRouter>)
  expect(screen.getByText('Not available for this filter')).toBeVisible()
  expect(screen.queryByText('12')).toBeNull()
 })
 it('does not fill a missing source count with another population or zero',()=>{
  render(<MemoryRouter><EquityEvidence section={{...source,stats:{gini:0}}} /></MemoryRouter>)
  const count=screen.getByRole('heading',{name:'Small area count'}).parentElement!
  expect(count).toHaveTextContent('—')
 })
})

it('shows the same rounded England coefficient in the ethnicity inspector and its label', () => {
  render(<MemoryRouter><EquityEvidence section={{
    ...source, section_id: 'f3_ethnic_access',
    stats: { r: 0.2996, strength: 'negligible', direction: 'positive' },
  }} /></MemoryRouter>)
  expect(screen.getByRole('heading', { name: 'Correlation (Pearson’s r)' }).nextElementSibling).toHaveTextContent(/^0\.300$/)
  expect(screen.getByRole('region', { name: 'Chart insight' })).toHaveTextContent('weak positive association (r = 0.300)')
})

it('uses the stored scatter probability in the England ethnicity inspector when the summary omits it', () => {
  render(<MemoryRouter><EquityEvidence section={{
    ...source, section_id: 'f3_ethnic_access',
    stats: { r: 0.3, strength: 'weak' },
    chart_data: { type: 'scatter_regression', p_value: 0.00006 },
  }} /></MemoryRouter>)
  expect(screen.getByText('Significance (p)').nextElementSibling).toHaveTextContent(/^< 0\.0001$/)
})
