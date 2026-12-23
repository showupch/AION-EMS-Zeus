/** Optional standalone controls for one experimental Zeus graph. */
import './graphs.js?rev=ui-visibility-01';
import {state,loadGraphData,graphRequestKey,energyInput,financeInput,heatInput,heatGraphs,forecastInput} from './data.js?v=16.1.5';

export const graphComponents=Object.freeze({
  G01:['analytics','Energy by Interval'],G02:['finance','Energy Value'],
  ...Object.fromEntries(Object.entries(heatGraphs).map(([id,graph])=>[id,['power',graph.title]])),
  G08:['forecast','Forecast versus Actual'],
});

export function mountZeusGraph(target,{id,getHass,height=360,width,period='today',options={},sharedPeriod=false,summary=false}){
  const spec=graphComponents[id];
  if(!spec)throw new RangeError('Unknown Zeus graph identifier');
  const controls=document.createElement('div'), graph=document.createElement('zeus-graph');
  const select=document.createElement('select'), targetDay=document.createElement('select');
  const button=document.createElement('button'), status=document.createElement('output');
  const root=document.createElement('section');
  let generation=0,destroyed=false,lastKey,activeKey;
  const forecast=id==='G08';
  select.setAttribute('aria-label',forecast?'Resolution':'Period');
  targetDay.setAttribute('aria-label','Target day');
  targetDay.hidden=true;
  button.type='button';button.textContent='Refresh data';
  graph.setAttribute('graph',spec[0]);
  graph.setAttribute('title',spec[1]);
  graph.setAttribute('height',height);
  if(width)graph.setAttribute('width',width);
  const choices=forecast?['daily','hourly']:['today','week','month','year'];
  for(const value of choices)select.add(new Option(value[0].toUpperCase()+value.slice(1),value));
  select.value=choices.includes(period)?period:choices[0];
  controls.append(select,targetDay,button,status);
  if(sharedPeriod){select.hidden=true;button.hidden=true;}
  const totals=document.createElement('output'), diagnostics=document.createElement('details');
  if(summary||forecast){
    const label=document.createElement('summary');
    label.textContent='Diagnostics';
    diagnostics.append(label,document.createElement('p'));
    if(summary)controls.append(totals);
    if(forecast)diagnostics.lastElementChild.textContent='Uses archived forecast comparisons. Unavailable measurements appear as gaps.';
  }
  root.append(controls,graph);
  if(summary||forecast)root.append(diagnostics);
  target.append(root);

  async function refresh(force=false){
    if(destroyed)return;
    const attempt=++generation,hass=getHass(),scope=select.value;
    const type=heatGraphs[id]?'heat':'snapshot', request={period:scope,component:id,finance:id==='G02'};
    const requestKey=graphRequestKey(hass,type,request);
    activeKey=requestKey;
    const isCurrent=()=>!destroyed&&attempt===generation&&getHass().user?.is_admin&&
      requestKey===graphRequestKey(getHass(),type,request);
    status.textContent='Loading';
    totals.textContent='';
    if(summary)diagnostics.lastElementChild.textContent='';
    if(lastKey!==requestKey)graph.input=[];
    if(!forecast||scope!=='hourly')targetDay.hidden=true;
    try{
      let zone=hass.config?.time_zone??'UTC',input,display={};
      if(heatGraphs[id]){
        const heat=await loadGraphData(hass,'heat',{period:scope,refresh:force});
        ({rows:input,options:display}=heatInput(heat,id,scope,zone));
      }else{
        const snapshot=await loadGraphData(hass,'snapshot',{finance:id==='G02',refresh:force});
        if(!isCurrent()){
          if(!destroyed&&attempt===generation){graph.input=[];status.textContent='Data changed. Refresh to continue.';}
          return;
        }
        zone=snapshot.timezone??zone;
        if(id==='G01')input=energyInput(hass,snapshot,scope);
        else if(id==='G02'){
          const result=financeInput(hass,snapshot,scope);
          input=result.rows??[];
          display.currency=state(hass,'finance_summary').currency??'CHF';
          if(summary){
            const money=new Intl.NumberFormat(undefined,{style:'currency',currency:display.currency});
            const labels={gridOnly:'Grid-only consumption',expenditure:'Net grid expenditure',solar:'Gross solar',battery:'Gross battery',income:'Export credit',cost:'Grid cost'};
            totals.textContent=Object.entries(result.summary??{}).filter(([key,value])=>labels[key]&&Number.isFinite(value))
              .map(([key,value])=>labels[key]+' '+money.format(value)).join(' · ');
            if(result.summary?.partial?.length)totals.textContent+=' · Partial coverage';
            diagnostics.lastElementChild.textContent='Only qualified financial intervals are shown. Missing values appear as gaps.';
          }
        }else{
          const candidates=scope==='hourly'?snapshot.hourly_forecast??[]:[];
          const chosen=targetDay.value;
          targetDay.replaceChildren(...candidates.map(day=>new Option(day.date,day.date)));
          const date=candidates.some(day=>day.date===chosen)?chosen:candidates.at(-1)?.date;
          targetDay.hidden=!date;
          if(date){
            targetDay.value=date;
            const result=await loadGraphData(hass,'forecast',{date,refresh:force});
            input=forecastInput(snapshot,{date,actual:new Map(result.actual.map(row=>[row.at,row.actual]))});
          }else input=scope==='hourly'?[]:forecastInput(snapshot);
        }
        display={...display,period:scope,zone};
      }
      if(!isCurrent()){
          if(!destroyed&&attempt===generation){graph.input=[];status.textContent='Data changed. Refresh to continue.';}
          return;
        }
      graph.options={...display,...options};
      graph.input=input;
      lastKey=requestKey;
      status.textContent='';
    }catch{
      if(!destroyed&&attempt===generation)status.textContent='Data unavailable';
    }
  }

  select.onchange=targetDay.onchange=()=>refresh();
  button.onclick=()=>refresh(true);
  const ready=refresh();
  return {root,graph,ready,refresh,
    setPeriod(value){if(choices.includes(value)&&value!==select.value){select.value=value;return refresh();}},
    sync(){const hass=getHass(),key=graphRequestKey(hass,heatGraphs[id]?'heat':'snapshot',{period:select.value,component:id,finance:id==='G02'});if(key!==activeKey)return refresh();},
    destroy(){
    destroyed=true;
    ++generation;
    select.onchange=targetDay.onchange=button.onclick=null;
    root.remove();
  }};
}
