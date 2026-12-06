import {render,screen} from '@testing-library/react'
import {describe,expect,it} from 'vitest'
import {ScenarioModel} from '../ScenarioModel'
import type {SectionItem} from '@/api/types'
import { MemoryRouter, Route, Routes } from 'react-router'
const section:SectionItem={section_id:'g5_scenario_model',dimension:'correlations',stats:{scenario:{name:'Actual stored scenario',population_affected:999}},chart_data:{tiles:[{label:'Population affected',value:0,unit:'people'},{label:'Annual cost',value:null,unit:'£m/yr'}],proportion:{series:[{data:[0]},{data:[100]}]}},narrative:'',suppressed:false}
describe('Stored scenario composition',()=>{
 it('derives the share only from the paired source observations, retaining observed zero and unavailable cost',()=>{
  render(<ScenarioModel section={section} />)
  expect(screen.getByRole('img',{name:'Population affected: 0.0%; Population remaining: 100.0%'})).toBeInTheDocument()
  expect(screen.queryByText('999')).not.toBeInTheDocument()
  expect(screen.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(1)
  expect(screen.getByRole('table', { name: 'Paired population' })).toHaveTextContent('100 people')
 })
 it('does not invent a national denominator from the targeting population',()=>{
  render(<ScenarioModel section={{...section,chart_data:{tiles:[]}}} />)
  expect(screen.getByText('No paired population is stored for this scope.')).toBeInTheDocument()
  expect(screen.queryByRole('img')).not.toBeInTheDocument()
 })
})

it('links all four stored model references to scoped scenario evidence', () => {
  const ids = ['ps1_freq_restoration', 'ps2_evening_extension', 'ps3_drt_rural', 'ps4_franchise']
  const model: SectionItem = {
    ...section, stats: { points_at: ids, reason: 'The model refers to the individual scenarios.' }, chart_data: {},
  }
  render(<MemoryRouter initialEntries={['/app/netherlands/correlations?region=utrecht&urban_rural=rural&pack=archive&mode=all&view=g5_scenario_model']}>
    <Routes><Route path="/app/:country/correlations" element={<ScenarioModel section={model} />} /></Routes>
  </MemoryRouter>)
  const links = screen.getAllByRole('link')
  expect(links).toHaveLength(4)
  links.forEach((link, index) => {
    const url = new URL(link.getAttribute('href')!, 'https://example.test')
    expect(url.pathname).toBe('/app/netherlands/scenarios')
    expect(Object.fromEntries(url.searchParams)).toEqual({
      region: 'utrecht', urban_rural: 'rural', pack: 'archive', mode: 'all', view: ids[index],
    })
  })
  expect(screen.getByText('The model refers to the individual scenarios.')).toBeInTheDocument()
  expect(screen.queryByRole('heading', { name: 'Annual operating cost' })).not.toBeInTheDocument()
})
