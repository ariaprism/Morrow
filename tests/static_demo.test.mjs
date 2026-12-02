import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import fs from 'node:fs';

function setup(saved, timers={setTimeout,clearTimeout}) {
  const backing={...saved}, calls=[];
  const localStorage=Object.defineProperties(backing,{
    getItem:{value:key=>backing[key]??null},
    setItem:{value:(key,value)=>{backing[key]=String(value);}},
    removeItem:{value:key=>{delete backing[key];}},
  });
  const context=vm.createContext({
    Response,ReadableStream,TextEncoder,DOMException,URL,Date,AbortController,...timers,
    localStorage,location:{href:'https://demo.example.test/',origin:'https://demo.example.test'},
    document:{addEventListener(){},querySelector(){return null;}},
    fetch:async (...args)=>{calls.push(args);return new Response('{}');},
  });
  for(const name of ['seed.js','runtime.js'])vm.runInContext(fs.readFileSync(new URL('../demo/'+name,import.meta.url),'utf8'),context);
  const request=async(path,method='GET',body)=>context.fetch(path,{method,...(body?{body:JSON.stringify(body)}:{})});
  return {context,request,calls,backing};
}

function fakeClock() {
  let now=0,id=0;const queue=new Map();
  const flush=()=>new Promise(resolve=>setImmediate(resolve));
  return {
    timers:{setTimeout(fn,ms){const key=++id;queue.set(key,{at:now+ms,fn});return key;},clearTimeout(key){queue.delete(key);}},
    pending:()=>queue.size,
    async advance(ms){
      const target=now+ms;await flush();
      while(true){
        const item=[...queue].filter(([,v])=>v.at<=target).sort((a,b)=>a[1].at-b[1].at)[0];
        if(!item)break;
        now=item[1].at;queue.delete(item[0]);item[1].fn();await flush();
      }
      now=target;await flush();
    }
  };
}

test('preset reply pauses briefly but acknowledges the session immediately',async()=>{
  const clock=fakeClock(),{request}=setup(undefined,clock.timers);
  const r=await request('/api/chat/send','POST',{session_id:1,message:'薄荷'});
  const chunks=[],reader=r.body.getReader();
  const consume=(async()=>{while(true){const item=await reader.read();if(item.done)break;chunks.push(new TextDecoder().decode(item.value));}})();
  await clock.advance(0);
  assert.match(chunks.join(''),/"type":"session"/);
  await clock.advance(499);
  assert.doesNotMatch(chunks.join(''),/"type":"delta"/);
  await clock.advance(501);
  assert.match(chunks.join(''),/"type":"delta"/);
  assert.match(chunks.join(''),/"type":"done"/);
  await consume;
});

test('stopping during the pause clears its timer without saving an assistant reply',async()=>{
  const clock=fakeClock(),{request,context}=setup(undefined,clock.timers),control=new AbortController();
  const r=await context.fetch('/api/chat/send',{method:'POST',body:JSON.stringify({session_id:1,message:'下雨了'}),signal:control.signal});
  const text=r.text();
  await clock.advance(200);control.abort();
  await assert.rejects(text,{name:'AbortError'});
  assert.equal(clock.pending(),0);
  assert.equal((await(await request('/api/chat/messages/1')).json()).at(-1).role,'user');
});

test('cycle records, settings and autofill persist without resetting older demo data',async()=>{
  const {request,backing,context,calls}=setup();
  const get=()=>request('/api/cycle?from=2026-11-01&to=2026-12-31');
  assert.equal((await get()).status,200);
  assert.equal((await request('/api/cycle/settings','PUT',{cycle_days:14,period_days:5})).status,400);
  assert.equal((await request('/api/cycle/records/2026-02-30','PUT',{})).status,400);
  await request('/api/cycle/settings','PUT',{cycle_days:30,period_days:3});
  await request('/api/cycle/records/2026-12-02','PUT',{menstruation:true,flow:2,pain:1,symptoms:['乏力','乏力'],auto_fill:true});
  // Autofilling existing days must preserve their detailed observations.
  await request('/api/cycle/records/2026-12-03','PUT',{menstruation:true,flow:3,pain:2,symptoms:[]});
  await request('/api/cycle/records/2026-12-02','PUT',{menstruation:true,auto_fill:true});
  let data=await(await get()).json();
  assert.equal(data.records.length,3);assert.deepEqual(data.period_starts,['2026-12-02']);
  assert.equal(data.records[1].flow,3);
  const reloaded=setup(backing);data=await(await reloaded.request('/api/cycle?from=2026-12-01&to=2026-12-31')).json();
  assert.equal(data.prediction.cycle_days,30);assert.equal(data.records.length,3);
  await request('/api/cycle/records/2026-12-03','DELETE');
  data=await(await get()).json();assert.deepEqual(data.period_starts,['2026-12-02','2026-12-04']);
  assert.equal((await request('/api/cycle?from=2026-01-01&to=2026-12-31')).status,400);
  const legacy=context.MorrowDemo.getState();delete legacy.cycle;
  const migrated=setup({'morrow-demo:state:v1':JSON.stringify(legacy)});
  assert.equal(migrated.context.MorrowDemo.getState().messages.length,legacy.messages.length);
  assert.equal(migrated.context.MorrowDemo.getState().cycle.prediction.cycle_days,28);
  assert.equal(calls.length,0);
});

test('cycle intimacy entries can be added, edited and removed locally',async()=>{
  const {request,backing}=setup();
  assert.equal((await request('/api/cycle/intimacy','POST',{date:'2026-12-02',time:'25:00'})).status,400);
  const item=await(await request('/api/cycle/intimacy','POST',{date:'2026-12-02',time:'20:15',note:'示例备注'})).json();
  await request('/api/cycle/intimacy/'+item.id,'PUT',{time:'21:00',note:'修改后的示例'});
  const reload=setup(backing),data=await(await reload.request('/api/cycle?from=2026-12-01&to=2026-12-31')).json();
  assert.equal(data.intimacy[0].record_time,'21:00');assert.equal(data.intimacy[0].note,'修改后的示例');
  await request('/api/cycle/intimacy/'+item.id,'DELETE');
  assert.equal((await(await request('/api/cycle?from=2026-12-01&to=2026-12-31')).json()).intimacy.length,0);
});

test('keepsakes snapshot visible messages, survive edits and support favorites and comments',async()=>{
  const {request,context,backing,calls}=setup();
  const message=context.MorrowDemo.getState().messages.find(m=>m.session_id===1);
  const body={session_id:1,message_ids:[message.id],note:'窗台那盆薄荷'};
  assert.equal((await request('/api/keepsakes','POST',{...body,message_ids:[]})).status,400);
  assert.equal((await request('/api/keepsakes','POST',{...body,message_ids:[999999]})).status,409);
  const r=await request('/api/keepsakes','POST',body);assert.equal(r.status,201);const item=await r.json();
  assert.equal((await request('/api/keepsakes','POST',body)).status,409);
  assert.equal(item.snapshot[0].message_id,message.id);assert.equal(item.snapshot[0].content,message.content);
  assert.equal(Object.hasOwn(item.snapshot[0],'reasoning'),false);
  await request('/api/chat/message/'+message.id+'/version','POST',{content:'修改后的聊天内容'});
  await request('/api/keepsakes/'+item.id+'/favorite','PUT',{favorite:true});
  assert.equal((await request('/api/keepsakes/'+item.id+'/comments','POST',{content:'',author:'user'})).status,400);
  const comment=await(await request('/api/keepsakes/'+item.id+'/comments','POST',{content:'明天少浇一点水',author:'user'})).json();
  const reload=setup(backing);let saved=await(await reload.request('/api/keepsakes/'+item.id)).json();
  assert.equal(saved.favorite,true);assert.equal(saved.comments[0].id,comment.id);assert.equal(saved.snapshot[0].content,message.content);
  await request('/api/keepsakes/comments/'+comment.id,'DELETE');
  saved=await(await request('/api/keepsakes/'+item.id)).json();assert.equal(saved.comments.length,0);
  await request('/api/keepsakes/'+item.id,'DELETE');
  assert.equal((await request('/api/keepsakes/'+item.id)).status,404);
  assert.equal((await request('/api/keepsakes','POST',body)).status,201);
  assert.equal(calls.length,0);
});

test('boot routes and fictional pages work without an API server',async()=>{
  const {request,calls}=setup();
  assert.equal((await(await request('/api/auth/check')).json()).authed,true);
  for(const path of ['/api/chat/sessions','/api/study/runs','/api/alarms','/api/notes/all','/api/memory/entries','/api/diary']){
    const r=await request(path);assert.equal(r.status,200);assert.ok(Array.isArray(await r.json()));
  }
  assert.equal(calls.length,0);
});
test('all API writes and external services fail closed unless explicitly supported',async()=>{
  const {request,context,calls,backing}=setup();
  for(const path of ['/api/providers','/api/study/runs','/api/push/subscribe','/api/backup/export'])assert.equal((await request(path,'POST',{api_key:'synthetic-key-only'})).status,501);
  assert.equal((await request('/api/unknown')).status,404);
  assert.equal((await context.fetch('https://other.example.test/api/send')).status,403);
  assert.equal(calls.length,0);assert.ok(!JSON.stringify(backing).includes('synthetic-key-only'));
});
test('chat emits the production SSE protocol and persists in this browser',async()=>{
  const {request,backing}=setup();
  const r=await request('/api/chat/send','POST',{session_id:1,message:'薄荷今天好一点了'});
  const events=(await r.text()).trim().split('\n\n').map(x=>JSON.parse(x.slice(6)));
  assert.equal(events[0].type,'session');assert.equal(events.at(-1).type,'done');
  assert.ok(events.some(x=>x.type==='delta'));
  const reloaded=setup(backing);
  const messages=await(await reloaded.request('/api/chat/messages/1')).json();
  assert.equal(messages.at(-2).content,'薄荷今天好一点了');assert.equal(messages.at(-1).role,'assistant');
});
test('editing local todos and memories survives reload',async()=>{
  const {request,backing}=setup();
  const item=await(await request('/api/todos','POST',{text:'买两个番茄'})).json();
  await request('/api/todos/'+item.id,'PUT',{done:1});
  const memory=await(await request('/api/memory/entries','POST',{content:'示例记忆',kind:'fixed'})).json();
  const reload=setup(backing);
  assert.equal((await(await reload.request('/api/todos')).json()).find(x=>x.id===item.id).done,1);
  assert.ok((await(await reload.request('/api/memory/entries')).json()).some(x=>x.id===memory.id));
});
test('demo preferences never clear other same-origin storage',()=>{
  const {context,backing}=setup({'another-app':'keep'});
  context.MorrowDemo.storage.setItem('prefNight','1');context.MorrowDemo.storage.clear();
  assert.equal(backing['another-app'],'keep');assert.equal(context.MorrowDemo.storage.getItem('prefNight'),null);
});
test('reading details never cancels alarms or changes completed todos',async()=>{
  const {request,context}=setup();
  const before=JSON.stringify(context.MorrowDemo.getState());
  for(const path of ['/api/alarms/2','/api/todos/2','/api/memory/entries/1','/api/diary/1','/api/chat/sessions/1'])assert.equal((await request(path)).status,200);
  assert.equal(JSON.stringify(context.MorrowDemo.getState()),before);
});
test('provider endpoint validation prevents accidental credentials or insecure URLs',()=>{
  const {context}=setup();
  assert.equal(context.MorrowDemo.endpoint('https://api.example.test/v1'),'https://api.example.test/v1/chat/completions');
  for(const url of ['http://api.example.test/v1','https://name:secret@example.test/v1','https://api.example.test/v1?key=secret','javascript:alert(1)'])assert.throws(()=>context.MorrowDemo.endpoint(url));
});
test('cancelled demo replies are never saved as completed messages',async()=>{
  const {request,context}=setup();
  const control=new AbortController();
  const r=await context.fetch('/api/chat/send',{method:'POST',body:JSON.stringify({session_id:1,message:'下雨了'}),signal:control.signal});
  control.abort();await assert.rejects(r.text());
  const messages=await(await request('/api/chat/messages/1')).json();
  assert.equal(messages.at(-1).role,'user');
});
