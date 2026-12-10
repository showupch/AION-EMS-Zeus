/** Read-only data adapters for independently embedded Zeus graphs. */
const DOMAIN='aion_ems_zeus/';
const caches=new WeakMap();
const lifetime=60000;
export const state=(hass,key)=>hass.states?.['sensor.aion_ems_zeus_'+key]?.attributes??{};
const number=value=>typeof value==='number'&&Number.isFinite(value)?value:null;

function requestSpec(type,{period='today',date,finance=false}={}){
  return {
    snapshot:{type:DOMAIN+'graph_snapshot',with_finance:finance},
    heat:{type:DOMAIN+'graph_heat',period},
    forecast:{type:DOMAIN+'graph_forecast_day',date},
  }[type];
}

export function graphRequestKey(hass,type,options={}){
  const spec=requestSpec(type,options);
  if(!spec)throw new RangeError('Unknown graph data source');
  const zone=hass.config?.time_zone??'UTC';
  const civilDay=new Intl.DateTimeFormat('sv',{timeZone:zone,dateStyle:'short'}).format(new Date());
  const registry=state(hass,'registry_summary');
  const device=registry.devices?.find(row=>row.type==='heat_pump')??{};
  const heatingFields=['id','power_entity','thermal_power_entity','cop_entity','compressor_speed_entity',
    'outdoor_temperature_entity','total_input_electrical_energy_entity','total_input_thermal_energy_entity'];
  const mappings=Object.entries(registry.entity_mappings??{}).sort(([a],[b])=>a.localeCompare(b));
  const settings=registry.home_settings??{};
  const finance=state(hass,'finance_summary');
  const config=type==='heat'?heatingFields.map(key=>device[key]):[
    mappings,settings.pv_arrays,settings.solar_forecast_engine_mode,
    options.finance?[finance.history_generation,finance.configured,finance.currency,finance.tariff_mode,
      finance.import_tariff,finance.configured_import_tariff,finance.tou_periods,
      finance.export_tariff,finance.billing_year_start]:null,
  ];
  return JSON.stringify([spec,options.component,options.component?options.period:undefined,zone,civilDay,settings.data_epoch,finance.billing_year_start,config]);
}

export function loadGraphData(hass, type, options={}) {
  if (!hass?.user?.is_admin) return Promise.reject(new Error('Graph data requires administrator access'));
  const session=hass.connection??hass.callWS;
  if (!caches.has(session)) caches.set(session,new Map());
  const cache=caches.get(session);
  const spec=requestSpec(type,options);
  const key=graphRequestKey(hass,type,options);
  const previous=cache.get(key);
  if(previous&&(previous.pending||(!options.refresh&&performance.now()-previous.time<lifetime)))return previous.promise;
  for(const [id,item] of cache)if(!item.pending&&performance.now()-item.time>=lifetime)cache.delete(id);
  const entry={pending:true,time:0};
  entry.promise=Promise.resolve().then(()=>hass.callWS(spec)).then(data=>{
    entry.pending=false;
    entry.time=performance.now();
    return data;
  }).catch(error=>{if(cache.get(key)===entry)cache.delete(key);throw error;});
  cache.set(key,entry);
  return entry.promise;
}

function calendarGaps(rows,period){
  if(rows.length<2)return rows;
  const monthly=period==='year',points=new Map(rows.map(row=>[row.date,row]));
  const keys=[...points.keys()].sort(),current=new Date(keys[0]),end=new Date(keys.at(-1)),result=[];
  while(current<=end&&result.length<750){
    const date=current.toISOString().slice(0,monthly?7:10);
    result.push(points.get(date)??{date});
    if(monthly)current.setUTCMonth(current.getUTCMonth()+1);
    else current.setUTCDate(current.getUTCDate()+1);
  }
  return result.length?result:rows;
}

export function energyInput(hass,snapshot,period){
  if(period==='today')return snapshot.hourly_energy??[];
  const rows=state(hass,'historical_chart_data').chart_history?.[period]??[];
  const fields=['house','solar','grid_import','grid_export','battery_charge','battery_discharge'];
  return calendarGaps(rows.map(row=>({...row,...Object.fromEntries(fields.flatMap(key=>{
    const field=key+'_energy_kwh';
    return row[field]===0?[[field,null]]:[];
  }))})),period);
}

export function financeInput(hass,snapshot,period){
  const finance=state(hass,'finance_summary');
  if(finance.history_generation!=null&&finance.history_generation!==snapshot.finance_generation)return {};
  return snapshot.finance_periods?.[period]??{};
}

// IDs are compatible with the standalone graph builders in graphs.js.
export const heatGraphs=Object.freeze({
  G03:{title:'Electrical and Thermal Power',unit:'W',metrics:[['Electrical','power','#a99aff'],['Thermal','thermal','#ff9475']]},
  G04:{title:'COP',unit:'COP',metrics:[['COP','cop','#61e1a0']]},
  G05:{title:'Compressor Speed',unitKey:'speed_unit',metrics:[['Compressor speed','speed','#61e1a0']]},
  G06:{title:'Outdoor Temperature',unitKey:'temperature_unit',metrics:[['Outdoor temperature','outside','#63c7ff']]},
});
export function heatInput(data,id,period,zone){
  const graph=heatGraphs[id], events=data.series??{};
  const rows=new Map();
  for(const [,key] of graph.metrics){
    for(const row of events[key]??[]){
      if(!rows.has(row.at))rows.set(row.at,{at:row.at});
      rows.get(row.at)[key]=row.value;
    }
  }
  return {rows:[...rows.values()].sort((a,b)=>a.at.localeCompare(b.at)),options:{
    unit:graph.unit??data[graph.unitKey]??'',metrics:graph.metrics,events,
    range:[data.start,data.end],zone,period,
  }};
}

export function forecastInput(snapshot,{date,actual}={}){
  const rows=date?(snapshot.hourly_forecast??[]).find(day=>day.date===date)?.hours??[]:
    (snapshot.daily_forecast??[]).map(row=>({date:row.date_local,v2:row.v2_kwh,actual:row.actual_kwh,candidate:row.forecast_kwh}));
  return rows.map(row=>{
    const measured=date?actual?.get(row.at):row.actual;
    const error=[measured,row.v2].every(value=>number(value)!==null)?row.v2-measured:null;
    return {...row,actual:measured,error,absolute:error===null?null:Math.abs(error)};
  });
}
