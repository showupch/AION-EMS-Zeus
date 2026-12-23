import {mountZeusGraph} from './standalone.js?rev=ui-visibility-01';

const groups={energy:['G01'],forecast:['G08'],finance:['G02'],heat:['G03','G04','G05','G06']};

class ZeusIntegratedGraphs extends HTMLElement {
  #hass;
  #mounts=[];
  set hass(hass){
    this.#hass=hass;
    this.#sync();
  }
  connectedCallback(){this.#sync();}
  disconnectedCallback(){
    queueMicrotask(()=>{if(!this.isConnected)this.#dispose();});
  }
  #dispose(){
    for(const mount of this.#mounts)mount.destroy();
    this.#mounts=[];
    this.shadowRoot?.replaceChildren();
  }
  #sync(){
    if(!this.isConnected)return;
    if(!this.#hass?.user?.is_admin){this.#dispose();return;}
    if(this.#mounts.length){
      for(const mount of this.#mounts)mount.sync();
      return;
    }
    const ids=groups[this.getAttribute('group')];
    if(!ids)return;
    const root=this.shadowRoot??this.attachShadow({mode:'open'});
    const style=document.createElement('style');
    style.textContent=`
      :host{display:block;margin:0 0 20px;min-width:0}
      .grid{display:grid;grid-template-columns:minmax(0,1fr);gap:14px}.heat{grid-template-columns:repeat(2,minmax(0,1fr))}
      section{min-width:0}select,button{background:var(--surface2,#172943);color:var(--text,#eaf5ff);border:1px solid var(--line,#3c5677);border-radius:8px;padding:7px 10px;margin:0 8px 8px 0;font:inherit}
      button,summary{cursor:pointer}output,details{font-size:.875rem;color:var(--muted,#a5b8ce)}select+output{margin-left:4px}
      details{padding:8px 0} [hidden]{display:none!important}
      @media(max-width:760px){.heat{grid-template-columns:minmax(0,1fr)}}
    `;
    const grid=document.createElement('div');
    const heat=ids.length===4;
    grid.className=heat?'grid heat':'grid';
    root.append(style);
    if(heat){
      const period=document.createElement('select');
      period.setAttribute('aria-label','Heat Pump graph period');
      for(const value of ['Today','Week','Month','Year'])period.add(new Option(value,value.toLowerCase()));
      period.onchange=()=>{for(const mount of this.#mounts)mount.setPeriod(period.value);};
      root.append(period);
    }
    root.append(grid);
    this.#mounts=ids.map(id=>mountZeusGraph(grid,{
      id,getHass:()=>this.#hass,period:id==='G02'?'year':id==='G08'?'daily':'today',
      height:heat?270:320,sharedPeriod:heat,summary:id==='G02',
    }));
  }
}

if(!customElements.get('zeus-integrated-graphs'))customElements.define('zeus-integrated-graphs',ZeusIntegratedGraphs);
