import {Link} from 'react-router'
import {useMutation,useQueryClient} from '@tanstack/react-query'
import {apiPost} from '@/api/client'
import {useAuth} from '@/contexts/AuthContext'
import {savedContext,savedContextHref} from '@/lib/workspace'
import {EVIDENCE_VIEWS} from '@/lib/evidenceViews'
import {DIMENSION_API_IDS} from '@/lib/constants'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { missingEvidence } from '@/components/evidence/evidenceFields'
import type {Message} from '@/hooks/useChat'

function sourcePage(id: string) {
 for (const [dimension, views] of Object.entries(EVIDENCE_VIEWS)) {
  const view = views.find(item => item.sections.includes(id))
  const page = Object.entries(DIMENSION_API_IDS).find(([slug, api]) => api === dimension && !slug.includes('_'))?.[0]
  if (view && page) return { page, view: view.id }
 }
}
export function ChatFindingActions({message,question,streaming}:{message:Message;question:string;streaming:boolean}){
 const {user,activeTenant}=useAuth(),client=useQueryClient(),context=savedContext(message.viewContext)
 const save=useMutation({mutationFn:()=>apiPost('/saved-analyses',{title:(question||message.content).slice(0,160),content:message.content,dimension:context?DIMENSION_API_IDS[context.page]??context.page:null,section_id:message.sources?.[0]??null,tags:[],...(context?{view_context:context}:{})}),onSuccess:()=>{void client.invalidateQueries({queryKey:['workspace',user?.id,activeTenant?.id,'/saved-analyses']})}})
 if(!message.content.trim()||streaming)return null
 if(message.status==='error')return <p className='text-xs' role='status'>Answer incomplete. It cannot be saved as a finding.</p>
 return <div className='chat-finding-actions'>{Boolean(message.sources?.length)&&<section><h3>Source exhibits</h3><ul>{message.sources?.map(id=>{const target=sourcePage(id);return <li key={id}>{context&&target?<Link className='app-text-link' to={savedContextHref({...context,page:target.page,query:{...context.query,view:target.view,exhibit:id}})}>Open source {id}</Link>:<><span>{id}</span> · <EvidenceValue field={missingEvidence('A scoped exhibit link could not be resolved.')} /></>}</li>})}</ul></section>}
  {user?<button type='button' className='app-panel-button' disabled={save.isPending||save.isSuccess} onClick={()=>save.mutate()}>{save.isSuccess?'Finding saved':save.isPending?'Saving…':'Save finding'}</button>:<Link className='app-text-link' to='/auth'>Sign in to save this finding</Link>}{save.error&&<p role='alert'>{save.error.message}</p>}
 </div>
}
