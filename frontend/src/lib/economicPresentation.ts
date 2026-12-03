import type { SectionItem } from '@/api/types'
import { finiteObservation as finite, serviceNumber as number } from './serviceData'
export interface EconomicMetric { label:string; value:string; unit:string }
const scaled=(value:unknown,divisor:number,digits:number,prefix='')=>finite(value)?`${prefix}${number(value/divisor,digits)}`:'—'

/** Display unit conversions only. The appraisal calculation remains in the warehouse. */
export function economyMetrics(section:SectionItem):EconomicMetric[] {
  const s=section.stats
  const money = s.currency === 'EUR' ? '€' : '£'
  const appraisal = (value:unknown, divisor:number, digits:number, prefix='') =>
    finite(value) ? scaled(value, divisor, digits, prefix) : 'Unavailable'
  switch(section.section_id){
    case 'j1_economic_value':return [
      {label:'Annual passenger time benefit',value:appraisal(s.annual_benefit,1e6,1,money),unit:'million / year'},
      {label:'Additional passenger journeys',value:appraisal(s.n_trips,1e6,1),unit:'million / year'},
      {label:'Value of time',value:appraisal(s.vot,1,2,money),unit:'per hour'}]
    case 'j2_bcr': {
      const metrics = [
        {label:'Benefit-cost ratio',value:appraisal(s.bcr,1,2),unit:typeof s.vfm_band === 'string' ? s.vfm_band : 'Band unavailable'},
        {label:'Present value of costs',value:appraisal(s.investment_m,1,1,money),unit:'million'},
      ]
      if (finite(s.appraisal_years) && [s.bcr, s.time_benefit, s.pv_benefits].some(finite)) {
        metrics.push({label:'Appraisal period',value:scaled(s.appraisal_years,1,0),unit:'years'})
      }
      return metrics
    }
    case 'j3_carbon':return [
      {label:'Net CO₂ saved',value:appraisal(s.co2_saving_tonnes,1,1),unit:'tonnes / year'},
      {label:'Carbon price (source)',value:scaled(s.carbon_price,1,2,'£'),unit:'per tonne'},
      {label:'Indicative carbon value',value:appraisal(s.co2_value_k,1,2,'£'),unit:'thousand / year'}]
    default:return [{label:'Average investment gap',value:scaled(s.national_avg,1,2,'£'),unit:'per year'},{label:'Measure',value:'Annual investment gap',unit:'pounds / year; additional warehouse exhibit'}]
  }
}
