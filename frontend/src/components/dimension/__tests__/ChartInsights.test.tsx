import {render,screen,within} from '@testing-library/react'
import {MemoryRouter, Route, Routes} from 'react-router'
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
 expect(container.querySelector('[data-stat="r"] dd')).toHaveTextContent(/^0\.000$/)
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

it('formats unrounded HHI, France readiness ranking, and C7 length stats in SectionCard', () => {
 const hhiCard = render(<MemoryRouter initialEntries={['/app/france/network']}><SectionCard section={{
  section_id: 'c3_operator_hhi', dimension: 'route_network', suppressed: false, narrative: '', chart_data: {},
  stats: { hhi: 1500.01234, top_operator: 'Transdev', top_operator_share: 54.32109 },
  fields: { '/hhi': { state: 'value', value: 1500.01234 } },
 }} featured /></MemoryRouter>)
 expect(hhiCard.container.querySelector('[data-stat="hhi"]')).toHaveTextContent('1,500 / 10,000')
 expect(hhiCard.container.querySelector('[data-stat="top_operator_share"]')).toHaveTextContent('54.3%')
 hhiCard.unmount()

 render(<MemoryRouter initialEntries={['/app/france/policy']}><SectionCard section={{
  section_id: 'bsa1_franchising_readiness', dimension: 'bus_services_act', suppressed: false, narrative: '', chart_data: {},
  stats: {
   best: { name: 'Bretagne', value: 62.75308314 },
   worst: { name: 'Corse', value: 44.129 },
   national_avg: 58.1249,
   unit: 'Readiness score (0–100)',
  },
 }} featured /></MemoryRouter>)
 expect(screen.getAllByText(/62\.75/).length).toBeGreaterThanOrEqual(2)
 expect(screen.getAllByText(/44\.13/).length).toBeGreaterThanOrEqual(2)
 expect(screen.queryByText(/62\.75308314/)).not.toBeInTheDocument()
})

it.each([
  ['england', '0.300', 'weak'],
  ['ireland', '0.2996', 'negligible'],
  ['netherlands', '0.300', 'weak'],
  ['france', '0.300', 'weak'],
])('keeps %s scatter, details and association label in sync', async (country, coefficient, strength) => {
  const stats = { r: 0.2996, strength: 'negligible', direction: 'positive' }
  const scatter = { type: 'scatter_regression', r: stats.r, data: [{ x: 1, y: 2 }, { x: 2, y: 1 }] }
  const evidence: SectionItem = {
    ...section, section_id: country === 'france' ? 'd9e_barriers_access' : 'd1_coverage_deprivation',
    dimension: 'correlations',
    stats: { ...stats, ...(country === 'france' ? { social_housing: stats } : {}) },
    chart_data: { ...scatter, title: 'Main relationship',
      ...(country === 'france' ? { social_housing: { ...scatter, title: 'HLM relationship' } } : {}) },
  }
  const { container } = render(<MemoryRouter initialEntries={[`/app/${country}/correlations`]}>
    <Routes><Route path="/app/:country/correlations" element={<SectionCard section={evidence} />} /></Routes>
  </MemoryRouter>)
  const plot = await screen.findByRole('img', { name: country === 'england' ? 'Source predictor and Source service measure' : 'Main relationship' })
  expect(plot.querySelector('h3')?.textContent).toBe(`r = ${coefficient}`)
  expect(container.querySelector('[data-stat="r"] dd')?.textContent).toBe(coefficient)
  expect(screen.getByRole('region', { name: 'Key points' })).toHaveTextContent(`${strength} positive association (r = ${coefficient})`)
  if (country === 'france') {
    expect((await screen.findByRole('img', { name: 'HLM relationship' })).querySelector('h3')?.textContent).toBe('r = 0.300')
    expect(container.querySelector('[data-stat="social_housing.r"] dd')).toHaveTextContent(/^0\.300$/)
    expect(container.querySelector('[data-stat="social_housing.strength"] dd')).toHaveTextContent(/^weak$/)
  }
})
