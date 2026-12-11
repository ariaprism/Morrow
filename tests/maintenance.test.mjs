import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source=fs.readFileSync(new URL('../static/maintenance.js',import.meta.url),'utf8');
const target='b'.repeat(40);

function harness(){
  class Element{
    constructor(){this.dataset={};this.hidden=false;this.disabled=false;this.checked=false;this.children=[];this.attributes={};
      this.classes=new Set();this.classList={contains:name=>this.classes.has(name),toggle:name=>{
        if(this.classes.has(name)){this.classes.delete(name);return false;}this.classes.add(name);return true;
      }};
    }
    setAttribute(name,value){this.attributes[name]=value;}
    replaceChildren(){this.children=[];}
    append(...children){this.children.push(...children);}
  }
  const nodes=new Map(),listeners=new Map(),requests=[],timers=new Map();let nextTimer=0;
  const node=id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);};
  const document={hidden:false,getElementById:node,createElement:()=>new Element(),addEventListener:(name,fn)=>listeners.set(name,fn)};
  node('view-settings').classes.add('active');
  const state={health:{running:false,items:[]},schedule:{enabled:false},deployment:{},push_devices:0,
    update:{configured:true,can_update:true,repository:'example-owner/example-repository',branch:'main',reason:'',
      current:{version:'test',commit_short:'aaaaaaa'}}};
  const latest={sha:target,relation:'ahead',available:true,message:'Fictional release <strong>title</strong>'};
  const context={document,window:{},AbortSignal:{timeout:()=>undefined},Date,location:{reload(){}},
    setTimeout:fn=>{const id=++nextTimer;timers.set(id,fn);return id;},clearTimeout:id=>timers.delete(id),
    bubbleConfirm:async options=>{context.confirmations.push(options);return context.approve;},confirmations:[],approve:true,
    fetch:async(url,options)=>{
      const path=url.replace('/api/maintenance','');requests.push({path,method:options.method,body:options.body});
      if(context.failPath===path)throw Error('synthetic connection interruption');
      if(path==='/schedule'&&context.scheduleError)return {ok:false,status:400,json:async()=>({error:'synthetic save error'})};
      let result=state;
      if(path==='/updates/check')result={latest};
      if(path==='/updates/start')result={status:'queued',target,request_id:'c'.repeat(32)};
      if(path==='/updates/status')result=context.polled;
      if(path==='/schedule')result={enabled:JSON.parse(options.body).enabled};
      return {ok:true,json:async()=>structuredClone(result)};
    }};
  vm.runInNewContext(source,context,{filename:'maintenance.js'});
  return {context,state,document,nodes,node,requests,timers,listeners,open:()=>context.window.MorrowMaintenance.open()};
}

test('cards start folded and health text is rendered without HTML interpretation',async()=>{
  const h=harness();h.state.health={running:false,status:'healthy',checked_at:new Date().toISOString(),
    items:[{key:'database',title:'Database',status:'healthy',detail:'<img src=x onerror=alert(1)>'}]};
  await h.open();
  h.node('maintenanceHealthToggle').onclick();
  assert.equal(h.node('maintenanceHealthToggle').attributes['aria-expanded'],'true');
  h.node('maintenanceHealthToggle').onclick();
  assert.equal(h.node('maintenanceHealthToggle').attributes['aria-expanded'],'false');
  const item=h.node('maintenanceHealthItems').children[0];
  assert.equal(item.children[1].textContent,'<img src=x onerror=alert(1)>');
  assert.equal(item.children[1].innerHTML,undefined);
});

test('cancelled shared confirmation never submits a deployment',async()=>{
  const h=harness();await h.open();await h.node('maintenanceCheckUpdate').onclick();
  h.context.approve=false;
  await h.node('maintenanceInstall').onclick();
  assert.equal(h.context.confirmations.length,1);
  assert(h.context.confirmations[0].title.includes(target.slice(0,7)));
  assert.equal(h.requests.filter(r=>r.path==='/updates/start').length,0);
  assert.equal(h.node('maintenanceInstall').disabled,false);
});

test('a rapid second install click cannot submit or open another confirmation',async()=>{
  const h=harness();await h.open();await h.node('maintenanceCheckUpdate').onclick();
  let approve;h.context.bubbleConfirm=()=>new Promise(resolve=>{approve=resolve;});
  const first=h.node('maintenanceInstall').onclick();
  await h.node('maintenanceInstall').onclick();approve(true);await first;
  const submitted=h.requests.filter(r=>r.path==='/updates/start');
  assert.equal(submitted.length,1);
  assert.equal(JSON.parse(submitted[0].body).sha,target);
  assert.equal(h.node('maintenanceInstall').disabled,true);
  assert.equal(h.timers.size,1);
});

test('an interrupted submission stays disabled and only resumes status polling',async()=>{
  const h=harness();await h.open();await h.node('maintenanceCheckUpdate').onclick();h.context.failPath='/updates/start';
  await h.node('maintenanceInstall').onclick();await h.node('maintenanceInstall').onclick();
  assert.equal(h.requests.filter(r=>r.path==='/updates/start').length,1);
  assert.equal(h.node('maintenanceInstall').disabled,true);
  assert.match(h.node('maintenanceDeployState').textContent,/待核实/);
});

test('a completed verified update exposes reload and the configured repository link',async()=>{
  const h=harness();h.state.deployment={status:'queued'};
  h.context.polled={status:'updated',target,run_id:42};await h.open();
  assert.equal(h.node('maintenanceReload').hidden,false);
  assert.equal(h.node('maintenanceInstall').hidden,true);
  assert.equal(h.node('maintenanceRunLink').href,'https://github.com/example-owner/example-repository/actions/runs/42');
  assert.equal(h.requests.filter(r=>r.path==='/updates/start').length,0);
});

test('a failed schedule save restores the switch and hidden pages stop polling',async()=>{
  const h=harness();await h.open();h.context.scheduleError=true;
  h.node('maintenanceDaily').checked=true;await h.node('maintenanceDaily').onchange();
  assert.equal(h.node('maintenanceDaily').checked,false);
  assert.equal(h.node('maintenanceDaily').disabled,false);
  assert.equal(h.node('maintenanceError').textContent,'synthetic save error');
  h.document.hidden=true;h.listeners.get('visibilitychange')();
  assert.equal(h.timers.size,0);
});

test('checking a public repository does not enable installation without server credentials',async()=>{
  const h=harness();h.state.update.can_update=false;h.state.update.reason='Synthetic missing credential';
  await h.open();await h.node('maintenanceCheckUpdate').onclick();
  assert.equal(h.node('maintenanceInstall').hidden,false);
  assert.equal(h.node('maintenanceInstall').disabled,true);
  await h.node('maintenanceInstall').onclick();
  assert.equal(h.requests.filter(r=>r.path==='/updates/start').length,0);
});
