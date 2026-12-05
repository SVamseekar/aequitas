import {render,screen,within} from '@testing-library/react'
import {MemoryRouter} from 'react-router'
import {describe,expect,it} from 'vitest'
import type {SectionItem} from '@/api/types'
import {SectionCard} from '../SectionCard'
const section:SectionItem={section_id:'a1_route_density',dimension:'accessibility',stats:{best:{name:'Actual high region',value:12},worst:{name:'Actual low region',value:0},national_avg:6,unit:'routes'},chart_data:{},narrative:'Unsupported: this proves a guaranteed benefit-cost ratio of 3.',suppressed:false}
describe('Visible chart findings',()=>{
 it('shows actual findings beside the chart without replacing them with method text',()=>{
  render(<MemoryRouter><SectionCard section={section} featured /></MemoryRouter>)
  const findings=screen.getByRole('region',{name:'Key points'})
  expect(findings).toBeVisible()
  expect(within(findings).getByText('Actual high region')).toBeVisible()
  expect(findings).toHaveTextContent('12.00')
  expect(findings).toHaveTextContent('0.00')
  expect(findings.closest('details')).toBeNull()
  expect(screen.queryByText(/guaranteed benefit-cost/)).toBeNull()
 })
})

it('renders paired counts and nested reasons alongside observed metrics', () => {
 const evidence:SectionItem={section_id:'d9e_barriers_access',dimension:'correlations',stats:{r:0,n:12,social_housing:{r:null,n:2,unavailable:{r:'Too few matched housing observations'}}},chart_data:{},narrative:'',suppressed:false}
 const {container}=render(<MemoryRouter initialEntries={['/app/france/correlations']}><SectionCard section={evidence} featured /></MemoryRouter>)
 expect(container.querySelector('[data-stat="social_housing.r"]')).toHaveTextContent('Too few matched housing observations')
 expect(container.querySelector('[data-stat="social_housing.n"]')).toHaveTextContent('2')
 expect(container.querySelector('[data-stat="r"]')).toHaveTextContent('0.0000')
})

it('keeps a typed chart cell associated with its source row and uses the supplied reason', async () => {
 const evidence: SectionItem = {
  ...section, section_id: 'b3_weekend_penalty', dimension: 'service_quality',
  stats: { pct_sunday_desert: null, n_observed: 1, reason: 'Some calendar data is missing' },
  chart_data: { type: 'horizontal_bar', title: 'Sunday observations', data: [{ label: 'Corse', value: 0 }, { label: 'Bretagne', value: null }] },
  fields: { '/pct_sunday_desert': { state: 'null', value: null, reason: 'No measured Sunday service share' } },
  chart_fields: { '/data/1/value': { state: 'null', value: null, reason: 'Bretagne feed has no usable Sunday' } },
 }
 const { container } = render(<MemoryRouter><SectionCard section={evidence} featured /></MemoryRouter>)
 expect(container.querySelector('[data-stat="pct_sunday_desert"]')).toHaveTextContent('No measured Sunday service share')
 screen.getByText('View data table').click()
 const table = await screen.findByRole('table', { name: 'Sunday observations' })
 expect(within(table).getByRole('row', { name: 'Corse 0' })).toBeVisible()
 expect(within(table).getByRole('row', { name: /Bretagne.*no usable Sunday/ })).toBeVisible()
})
