import * as echarts from './echarts.esm.min.js';

export const colors = {
  solar: '#ffc857', house: '#63c7ff', grid: '#a99aff', export: '#55dbc5',
  battery: '#61e1a0', charge: '#fa9a70', thermal: '#ff9475', muted: '#a5b8ce',
};
export const observed = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
const names = ['Household demand','Solar production','Grid import','Grid export','Battery charge','Battery discharge'];
const fields = ['house_energy_kwh','solar_energy_kwh','grid_import_energy_kwh','grid_export_energy_kwh',
  'battery_charge_energy_kwh','battery_discharge_energy_kwh'];
const palette = [colors.house,colors.solar,colors.grid,colors.export,colors.charge,colors.battery];

function format(unit, value) {
  if (observed(value) === null) return 'Unavailable';
  const magnitude = Math.abs(value);
  if (unit === 'kWh' && magnitude >= 1000) return `${(value / 1000).toLocaleString(undefined,{maximumFractionDigits:2})} MWh`;
  if (unit === 'W' && magnitude >= 1000) return `${(value / 1000).toLocaleString(undefined,{maximumFractionDigits:2})} kW`;
  return `${value.toLocaleString(undefined,{maximumFractionDigits:2})} ${unit}`.trim();
}
const safeText = value => String(value??'').replace(/[&<>"']/g, char => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;',
}[char]));
const axis = { axisLabel: { color: colors.muted }, splitLine: { lineStyle:{ color:'#263851' } } };
function series(rows, name, field, color, type='line', extra={}) {
  return { name, type, color, showSymbol:rows.length===1, connectNulls:false,
    data:rows.map(row=>observed(row[field])), ...extra };
}
function cartesian(rows, seriesList, unit, options={}) {
  const visible=seriesList.filter(item=>item.data.some(value=>value!==null));
  if (!visible.length) return null;
  return {
    legend:{ top:0, type:'scroll', textStyle:{color:'#cedbef'} },
    grid:{ top:45, bottom:67, left:15, right:16, containLabel:true },
    tooltip:{ trigger:'axis', valueFormatter:value=>format(unit,value) },
    xAxis:{ ...axis, type:'category', data:rows.map(row=>row.at??row.date), axisLabel:{
      ...axis.axisLabel, hideOverlap:true, formatter:value=>value.includes('T')?value.slice(0,16).replace('T',' '):value,
    } },
    yAxis:{ ...axis, type:'value', axisLabel:{...axis.axisLabel,formatter:value=>format(unit,value)} },
    dataZoom:rows.length>1?['inside','slider'].map(type=>({type,bottom:12,height:17,
      filterMode:'filter',start:rows.length>500?100*(1-500/rows.length):0,
      textStyle:{color:colors.muted}})):[],
    series:visible,
    ...options,
  };
}
function localHourAxis(option, rows, zone, unit, keys=[]) {
  if (!option) return option;
  const short=new Intl.DateTimeFormat(undefined,{timeZone:zone,hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  const long=new Intl.DateTimeFormat(undefined,{timeZone:zone,month:'short',day:'numeric',
    hour:'2-digit',minute:'2-digit',hourCycle:'h23',timeZoneName:'shortOffset'});
  const offsets=new Intl.DateTimeFormat('en',{timeZone:zone,timeZoneName:'shortOffset'});
  const names=rows.map(row=>short.format(new Date(row.at)));
  const counts=new Map();
  for(const name of names)counts.set(name,(counts.get(name)??0)+1);
  option.xAxis.axisLabel.formatter=value=>counts.get(short.format(new Date(value)))>1
    ?`${short.format(new Date(value))} ${offsets.formatToParts(new Date(value)).find(part=>part.type==='timeZoneName')?.value??''}`:short.format(new Date(value));
  option.tooltip.formatter=items=>{
    if(!items.length)return '';
    const row=rows[items[0].dataIndex];
    const start=new Date(row.at),end=new Date(+start+3600000);
    const values=items.map(item=>`${safeText(item.seriesName)}: ${safeText(format(unit,item.value))}${row.partial?.includes(keys[item.seriesIndex])?' · Partial coverage':''}`);
    return [`${safeText(long.format(start))} – ${safeText(long.format(end))}`,...values].join('<br>');
  };
  return option;
}
function analytics(rows,{zone='UTC',period}={}) {
  const option=cartesian(rows,fields.map((key,i)=>series(rows,names[i],key,palette[i],i<2?'line':'bar',
    i>=2?{stack:i===2||i===5?'supply':'sinks'}:{})),'kWh');
  return period==='today'?localHourAxis(option,rows,zone,'kWh'):option;
}
function finance(rows,{currency='CHF',zone='UTC',period}={}) {
  const items=[['Covered grid cost','cost',colors.grid],['Covered export income','income',colors.export],
    ['Covered grid expenditure','expenditure',colors.house],['Grid-only energy cost','gridOnly',colors.muted],
    ['Covered gross solar','solar',colors.solar],['Covered gross battery','battery',colors.battery]];
  const option=cartesian(rows,items.map(([name,key,color])=>series(rows,name,key,color,'bar')),currency);
  const keys=option?.series.map(series=>items.find(([name])=>name===series.name)?.[1])??[];
  if(period==='today')return localHourAxis(option,rows,zone,currency,keys);
  if(option)option.tooltip.formatter=points=>{
    if(!points.length)return '';
    const row=rows[points[0].dataIndex];
    return [safeText(row.date),...points.map(item=>`${safeText(item.seriesName)}: ${safeText(format(currency,item.value))}${row.partial?.includes(keys[item.seriesIndex])?' · Partial coverage':''}`)].join('<br>');
  };
  return option;
}
function power(rows,{unit='W',metrics=[['Electrical power','power',colors.grid],['Thermal power','thermal',colors.thermal]],events={},range=[],zone='UTC',period='today'}={}) {
  const option=cartesian(rows,metrics.map(([name,key,color])=>series(rows,name,key,color)),unit);
  if (!option) return null;
  const labelOptions=period==='today'?{hour:'2-digit',minute:'2-digit',hourCycle:'h23'}
    :period==='year'?{month:'short'}:{month:'short',day:'numeric'};
  const date=new Intl.DateTimeFormat(undefined,{timeZone:zone,...labelOptions});
  option.xAxis={...axis,type:'time',min:range[0],max:range[1],splitNumber:period==='year'?4:5,
    axisLabel:{...axis.axisLabel,hideOverlap:true,showMinLabel:false,showMaxLabel:false,
      formatter:stamp=>date.format(stamp)}};
  const fullDate=new Intl.DateTimeFormat(undefined,{timeZone:zone,month:'short',day:'numeric',year:'numeric',
    hour:'2-digit',minute:'2-digit',timeZoneName:'shortOffset'});
  option.tooltip={...option.tooltip,formatter:items=>{
    const rows=Array.isArray(items)?items:[items];
    if(!rows.length)return '';
    const label=fullDate.format(new Date(rows[0].value[0]));
    return [safeText(label),...rows.map(item=>`${safeText(item.seriesName)}: ${safeText(format(unit,item.value[1]))}`)].join('<br>');
  }};
  const visible=new Set(option.series.map(series=>series.name));
  option.series=metrics.filter(([name])=>visible.has(name)).map(([name,key,color])=>({name,color,type:'line',showSymbol:(events[key]?.length??0)<2,
    connectNulls:false,data:(events[key]??[]).map(row=>[row.at,observed(row.value)])}));
  return option;
}
function forecast(rows) {
  return cartesian(rows,[series(rows,'V2','v2',colors.house),series(rows,'Measured PV','actual',colors.solar),
    series(rows,'Experimental candidate','candidate',colors.battery),series(rows,'V2 signed error','error',colors.charge,'bar'),
    series(rows,'Absolute error','absolute',colors.muted)],'kWh');
}
export const graphs=Object.freeze({analytics,finance,power,forecast});

export class ZeusGraph extends HTMLElement {
  #chart;
  #resize;
  #input=[];
  #options={};
  #frame;
  #viewKey;
  static observedAttributes=['graph','height','width','title'];
  set input(value) { this.#input=value; this.#schedule(); }
  set options(value) { this.#options=value??{}; this.#schedule(); }
  attributeChangedCallback() { this.#schedule(); }
  connectedCallback() {
    if (!this.shadowRoot) {
      this.attachShadow({mode:'open'}).innerHTML=`<style>
        :host{display:block;min-width:0;color:#eef5ff;background:#101c30;border:1px solid #273b55;border-radius:16px;padding:14px;box-sizing:border-box}
        :host(:fullscreen){overflow:auto;padding:24px}
        :host(:fullscreen) .chart{height:calc(100dvh - 112px)!important;width:100%!important}
        header{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:0 0 10px}
        h3{margin:0;font:600 1rem system-ui}button{background:#172943;color:#eaf5ff;border:1px solid #3c5677;border-radius:8px;padding:7px 10px;cursor:pointer}
        .chart{position:relative;min-width:0}.empty{display:grid;place-items:center;min-height:26px;color:#a5b8ce;font:1rem system-ui}
        [hidden]{display:none}
      </style><header><h3></h3><button type="button">Full screen</button></header>
      <div class="chart" role="img"></div><div class="empty" hidden>No qualified data in this view</div>`;
      this.shadowRoot.querySelector('button').onclick=()=>document.fullscreenElement?
        document.exitFullscreen():this.requestFullscreen?.().catch(()=>{});
    }
    if(!this.#resize){
      this.#resize=new ResizeObserver(()=>this.#chart?.resize());
      this.#resize.observe(this);
    }
    this.#schedule();
  }
  disconnectedCallback() {
    queueMicrotask(()=>{
      if(this.isConnected)return;
      this.#dispose();
    });
  }
  #dispose(){
    cancelAnimationFrame(this.#frame);
    this.#frame=undefined;
    this.#resize?.disconnect();
    this.#resize=undefined;
    this.#chart?.dispose();
    this.#chart=undefined;
    this.#viewKey=undefined;
  }
  #schedule() {
    if (!this.isConnected || !this.shadowRoot || this.#frame!==undefined) return;
    this.#frame=requestAnimationFrame(()=>{this.#frame=undefined;this.#render();});
  }
  #render() {
    const root=this.shadowRoot, host=root.querySelector('.chart');
    const title=this.getAttribute('title')??'Zeus graph';
    root.querySelector('h3').textContent=title;
    host.setAttribute('aria-label',title);
    const height=Number(this.getAttribute('height'))||360;
    const width=Number(this.getAttribute('width'));
    host.style.height=`${Math.max(160,Math.min(1000,height))}px`;
    host.style.width=width>0?`min(100%, ${width}px)`:'100%';
    const builder=graphs[this.getAttribute('graph')];
    const option=builder?.(this.#input,this.#options);
    root.querySelector('.empty').hidden=Boolean(option);
    host.hidden=!option;
    if (!option) { this.#chart?.dispose(); this.#chart=undefined; this.#viewKey=undefined; return; }
    this.#chart??=echarts.init(host,null,{renderer:'canvas',devicePixelRatio:Math.min(devicePixelRatio,2)});
    this.#chart.resize();
    const viewKey=JSON.stringify([this.getAttribute('graph'),this.#options.period,this.#options.range,
      option.xAxis?.data?.[0],option.xAxis?.data?.at(-1)]);
    if(this.#viewKey===viewKey){
      const current=this.#chart.getOption();
      if(current.legend?.[0]?.selected&&option.legend)option.legend.selected=current.legend[0].selected;
      option.dataZoom?.forEach((zoom,i)=>{
        const previous=current.dataZoom?.[i];
        if(previous){zoom.start=previous.start;zoom.end=previous.end;}
      });
    }
    this.#viewKey=viewKey;
    this.#chart.setOption({animation:false,textStyle:{color:'#d0dcf0',fontFamily:'system-ui'},
      tooltip:{backgroundColor:'#121f35',borderColor:'#324864',textStyle:{color:'#eef5ff'}},...option},
      {notMerge:true});
    this.dispatchEvent(new CustomEvent('zeus-graph-rendered'));
  }
}
if (!customElements.get('zeus-graph')) customElements.define('zeus-graph',ZeusGraph);
