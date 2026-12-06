import {act,fireEvent,render,screen,waitFor} from '@testing-library/react'
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest'
import {QueryClient,QueryClientProvider} from '@tanstack/react-query'
import {MemoryRouter} from 'react-router'
import {useEffect} from 'react'
import {ResearchExport} from '../ResearchExport'
const state=vi.hoisted(()=>({country:'ireland' as 'ireland'|'netherlands',region:'dublin',urbanRural:'urban',pack:'2026-08-01',mode:'bus' as const,fetch:vi.fn(),mapReady:true,finishMap:()=>undefined as void}))
vi.mock('@/api/client',()=>({fetchJson:state.fetch}))
vi.mock('@/api/hooks',()=>({
 useFilters:()=>state,
 usePackDates:()=>({data:{ireland:{dates:[{pack_id:'2026-08-01',as_of:'2026-08-01',current:true}]}}}),
 useSections:()=>({data:{sections:[{section_id:'b3_weekend_penalty',stats:{pct_sunday_desert:0}}]}}),
}))
vi.mock('@/components/charts/ChoroplethMap',()=>({default:function MapFixture({onStatus}:{onStatus?:(status:'ready'|'unavailable')=>void}){useEffect(()=>{state.finishMap=()=>onStatus?.('ready');if(state.mapReady)onStatus?.('ready')},[onStatus]);return <div>Actual map renderer fixture</div>}}))
const source={snapshot_id:'a'.repeat(64),coverage_map:{geography:'ireland_county',metric_label:'Coverage (%)',data:[{area_code:'dublin',area_name:'Dublin',value:0}]},place:'Dublin · urban',filter:{country:'ireland',region:'dublin',urban_rural:'urban',pack:'2026-08-01',mode:'bus'},vintages:{network:'Stored network source',census:'Stored census source'},score:{score:0,components:[{id:'pop_within_400m',value:0},{id:'weekday_frequency',value:null},{id:'evening_served',value:0.5}],n_areas:12,note:null},reach:{available:false,median:null,status:'mixed_snapshot',dest_type:'jobs',cutoff:45,note:'No stored calculation'},bands:{empty:true,empty_reason:'No service band data'},studio:null,caveats:['Source caveat']}
function mount(){render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={['/app/ireland?view=export&region=dublin&urban_rural=urban&pack=2026-08-01']}><ResearchExport /></MemoryRouter></QueryClientProvider>)}
describe('Research preview from stored data',()=>{
 beforeEach(()=>{state.country='ireland';state.region='dublin';state.pack='2026-08-01';state.mapReady=true;state.fetch.mockReset()})
 afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks()})
 it('waits for the newly selected map before permitting print after a scope change',async()=>{
  state.fetch.mockImplementation((_path:string,context:{region:string})=>Promise.resolve({...source,filter:{...source.filter,region:context.region}}))
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}})
  const content=()=> <QueryClientProvider client={client}><MemoryRouter initialEntries={['/app/ireland?view=export']}><ResearchExport /></MemoryRouter></QueryClientProvider>
  const view=render(content())
  await waitFor(()=>expect(screen.getByRole('button',{name:'Print this preview'})).toBeEnabled())
  const finishPreviousMap=state.finishMap
  state.mapReady=false;state.region='cork';view.rerender(content())
  await waitFor(()=>expect(state.fetch).toHaveBeenLastCalledWith('/export/pack.json',expect.objectContaining({region:'cork'})))
  await screen.findByRole('heading',{name:'Aequitas research briefing — Ireland'})
  expect(screen.getByRole('button',{name:'Print this preview'})).toBeDisabled()
  const finishCurrentMap=state.finishMap
  act(()=>finishPreviousMap())
  expect(screen.getByRole('button',{name:'Print this preview'})).toBeDisabled()
  act(()=>finishCurrentMap())
  expect(screen.getByRole('button',{name:'Print this preview'})).toBeEnabled()
 })
 it('retains exact scope, zero, missing values and genuine source metadata',async()=>{
  state.fetch.mockResolvedValue(source);mount()
  await screen.findByRole('heading',{name:'Aequitas research briefing — Ireland'})
  expect(state.fetch).toHaveBeenCalledWith('/export/pack.json',expect.objectContaining({country:'ireland',region:'dublin',urban_rural:'urban',pack:'2026-08-01'}))
  expect(screen.getByText('Stored census source')).toBeInTheDocument()
  expect(screen.getByText('0.0 / 100')).toBeInTheDocument()
  expect(screen.getByText('0.0 %')).toBeInTheDocument()
  expect(screen.getAllByText('Unavailable').length).toBeGreaterThan(0)
  expect(screen.getByText('Printable HTML (tables)')).toBeEnabled()
  expect(screen.getByText('No stored calculation')).toBeInTheDocument()
  expect(screen.getByText('Mixed snapshots')).toBeInTheDocument()
  expect(screen.getByText('PDF (tables)')).toBeEnabled()
 })
 it('does not fetch or export a historical pack under current results',()=>{
  state.pack='2020-01-01';mount()
  expect(screen.getByText(/Historical research packs are unavailable/)).toBeInTheDocument()
  expect(state.fetch).not.toHaveBeenCalled()
  expect(screen.queryByText('Printable HTML (tables)')).not.toBeInTheDocument()
 })
 it('keeps downloads disabled when the preview omits the requested network',async()=>{
  state.fetch.mockResolvedValue({...source,filter:{...source.filter,pack:undefined}});mount()
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not load research evidence')
  expect(screen.queryByText('PDF (tables)')).not.toBeInTheDocument()
 })
 it('exports the Netherlands pack with the same country scope',async()=>{
  state.country='netherlands';state.pack='current';state.region='groningen'
  state.fetch.mockResolvedValue({...source,filter:{...source.filter,country:'netherlands',region:'groningen',pack:'current'}})
  const fetchExport=vi.fn().mockResolvedValue(new Response(null,{status:403}))
  vi.stubGlobal('fetch',fetchExport)
  mount()
  await screen.findByRole('heading',{name:'Aequitas research briefing — Netherlands'})
  fireEvent.click(screen.getByText('PDF (tables)'))
  expect(fetchExport).toHaveBeenCalledWith(expect.stringContaining('country=netherlands'),{credentials:'include'})
  expect(await screen.findByText('Research PDF could not be downloaded (403).')).toBeInTheDocument()
 })
 it('retains scope on load failure and permits retry',async()=>{
  state.fetch.mockRejectedValueOnce(new Error('Offline')).mockResolvedValueOnce(source);mount()
  await screen.findByRole('alert')
  expect(screen.queryByRole('button',{name:'Print this preview'})).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button',{name:'Retry research pack'}))
  await waitFor(()=>expect(screen.getByRole('button',{name:'Print this preview'})).toBeEnabled())
 })
 it.each([
  ['CSV (data tables)','csv'],['Printable HTML (tables)','html'],['PDF (tables)','pdf'],
 ])('refreshes a stale %s export before another download',async(label,format)=>{
  const updated={...source,snapshot_id:'b'.repeat(64),score:{...source.score,score:42}}
  state.fetch.mockResolvedValueOnce(source).mockResolvedValueOnce(updated)
  const fetchExport=vi.fn().mockResolvedValueOnce(new Response(null,{status:409}))
   .mockResolvedValueOnce(new Response('Fresh file'))
  vi.stubGlobal('fetch',fetchExport)
  const createObjectURL=vi.fn(()=> 'blob:fresh-research')
  vi.stubGlobal('URL',class extends URL {static createObjectURL=createObjectURL;static revokeObjectURL=vi.fn()})
  const click=vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(()=>undefined)
  mount()
  await screen.findByRole('heading',{name:'Aequitas research briefing — Ireland'})
  fireEvent.click(screen.getByText(label))
  await waitFor(()=>expect(state.fetch).toHaveBeenCalledTimes(2))
  expect(screen.getByText(/Research values changed/)).toBeInTheDocument()
  expect(await screen.findByText('42.0 / 100')).toBeInTheDocument()
  expect(fetchExport).toHaveBeenCalledTimes(1)
  expect(createObjectURL).not.toHaveBeenCalled()
  await waitFor(()=>expect(screen.getByText(label)).toBeEnabled())
  fireEvent.click(screen.getByText(label))
  await waitFor(()=>expect(click).toHaveBeenCalledTimes(1))
  expect(fetchExport.mock.calls.map(([url])=>{
   const request=new URL(url,'http://localhost')
   return [request.pathname,request.searchParams.get('snapshot_id'),request.searchParams.get('pack')]
  })).toEqual([[`/api/export/pack.${format}`,source.snapshot_id,'2026-08-01'],[`/api/export/pack.${format}`,updated.snapshot_id,'2026-08-01']])
 })
})
