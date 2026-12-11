/* Data & account maintenance; no credentials or deployment commands in the browser. */
(() => {
  'use strict';
  const el = id => document.getElementById(id);
  let latest = null, timer = null, opening = false, lastHealth = '', lastDeployment = '', busy = false, repository = '', currentDeployment = {};
  const labels = {dispatching:'正在提交部署',queued:'部署排队中',in_progress:'正在测试、备份与部署',waiting:'等待部署或批准',pending:'部署等待中',requested:'部署已请求',uncertain:'提交结果待核实，请勿重复更新',verifying:'部署已结束，等待确认运行版本',updated:'新版本已运行',failed:'本次部署未完成，请查看流水线',dismissed:'本次记录已收起'};
  const active = status => status && !['updated','failed','dismissed'].includes(status);
  async function call(path, method = 'GET', body) {
    const response = await fetch('/api/maintenance' + path, {method, credentials:'same-origin', cache:'no-store',
      headers:{'Content-Type':'application/json'},body:body === undefined ? undefined : JSON.stringify(body),signal:AbortSignal.timeout(25000)});
    const data = await response.json().catch(()=>({error:response.status===401?'请重新登录。':'暂时无法读取维护状态。'}));
    if (!response.ok) throw new Error(data.error || '请求失败');
    return data;
  }
  function error(message='') {el('maintenanceError').textContent=message;}
  for(const kind of ['Update','Health']){
    const card=el('maintenance'+kind+'Card'),toggle=el('maintenance'+kind+'Toggle');
    toggle.onclick=()=>{const open=card.classList.toggle('open');toggle.setAttribute('aria-expanded',String(open));};
  }
  function deployment(state={}) {
    currentDeployment=state;
    const serialized=JSON.stringify(state);
    el('maintenanceDeployState').textContent=labels[state.status]||'';
    if(state.status&&state.status!=='dismissed')el('maintenanceUpdateSummary').textContent=labels[state.status]||'检查更新';
    if(state.detail)el('maintenanceDeployState').textContent+='\n'+state.detail;
    const link=el('maintenanceRunLink');
    const validRepository=/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository);
    link.hidden=!state.run_id||!validRepository;
    if(!link.hidden)link.href='https://github.com/'+repository+'/actions/runs/'+Number(state.run_id);
    el('maintenanceDismiss').hidden=!['failed','verifying'].includes(state.status);
    el('maintenanceInstall').disabled=busy||active(state.status)||!latest?.available||!el('maintenanceInstall').dataset.allowed;
    if(state.status==='updated'&&lastDeployment!==serialized){
      latest=null;el('maintenanceInstall').hidden=true;
      el('maintenanceVersion').textContent='已运行新版本 · '+state.target.slice(0,7)+'。刷新页面即可载入新界面。';
      el('maintenanceReload').hidden=false;
    }
    lastDeployment=serialized;
  }
  function health(report={}) {
    const names={healthy:'检查通过',warning:'有事项需要留意',error:'发现异常'};
    el('maintenanceHealthState').textContent=report.running?'检查中…':names[report.status]||'尚未检查';
    if(!report.running&&report.checked_at&&Date.now()-Date.parse(report.checked_at)>36*3600000)el('maintenanceHealthState').textContent='结果已过时，请重新检查';
    el('maintenanceHealthDot').className='dot'+(report.status==='healthy'?' ok':report.status==='error'?' bad':'');
    el('maintenanceCheckHealth').dataset.running=report.running?'1':'';
    el('maintenanceCheckHealth').disabled=!!report.running;
    el('maintenanceHealthTime').textContent=report.checked_at?'上次检查 · '+new Date(report.checked_at).toLocaleString('zh-CN',{hour12:false}):'可手动检查，或开启每天早上 6:30 的自动体检。';
    const serialized=JSON.stringify(report.items||[]);
    if(serialized===lastHealth)return;
    lastHealth=serialized;const list=el('maintenanceHealthItems');list.replaceChildren();
    for(const item of report.items||[]){
      const li=document.createElement('li'),title=document.createElement('strong'),detail=document.createElement('small');
      li.dataset.status=item.status;title.textContent=item.title;detail.textContent=item.detail;li.append(title,detail);list.append(li);
    }
  }
  function visible(){return !document.hidden&&!el('set-panel-data').hidden&&el('view-settings').classList.contains('active');}
  async function refresh(poll=false){
    const state=await call('');health(state.health);repository=state.update.repository||'';
    el('maintenanceVersion').textContent='当前 · '+state.update.current.version+(state.update.current.commit_short?' · '+state.update.current.commit_short:'');
    el('maintenanceUpdateSummary').textContent=latest?.available?'有新版本 · '+latest.sha.slice(0,7):el('maintenanceVersion').textContent;
    el('maintenanceConfig').textContent=state.update.reason||'跟随 GitHub '+state.update.branch+' 的版本。更新会先测试和备份，再切换；失败时尝试回滚。';
    el('maintenanceCheckUpdate').disabled=!state.update.configured;
    el('maintenanceInstall').dataset.allowed=state.update.can_update?'1':'';
    if(!el('maintenanceDaily').disabled)el('maintenanceDaily').checked=state.schedule.enabled;
    el('maintenanceNotify').textContent=state.push_devices?'异常变化与恢复会尝试发送到已订阅通知的设备；本页也保留结果。':'还没有手机通知订阅。体检结果会保留在这里；可在偏好设置开启通知。';
    const record=poll&&active(state.deployment.status)?await call('/updates/status','POST'):state.deployment;
    deployment(record);
  }
  async function loop(){
    clearTimeout(timer);if(!visible())return;
    try{await refresh(true);error();}catch(e){error(e.message+' 更新期间短暂断开属正常情况，会继续重连。');}
    timer=setTimeout(loop,8000);
  }
  window.MorrowMaintenance={open:async()=>{
    clearTimeout(timer);if(opening)return;opening=true;
    try{await refresh(true);error();}catch(e){error(e.message);}finally{opening=false;timer=setTimeout(loop,8000);}
  }};
  async function action(button,work){button.disabled=true;error();try{await work();}catch(e){error(e.message);}finally{button.disabled=!!button.dataset.running;}}
  el('maintenanceCheckUpdate').onclick=()=>action(el('maintenanceCheckUpdate'),async()=>{
    const state=await call('/updates/check','POST');latest=state.latest;
    el('maintenanceLatest').textContent=({identical:'已经是正式分支最新版本。',ahead:'有新版本 · '+latest.sha.slice(0,7),behind:'当前版本领先正式分支，请核实部署来源。',diverged:'版本历史有分歧，需人工核实。',unknown:'尚不能比较当前版本。'})[latest.relation]+'\n'+latest.message;
    el('maintenanceInstall').hidden=!latest.available;await refresh();
  });
  el('maintenanceInstall').onclick=async()=>{
    if(!latest?.available||busy||el('maintenanceInstall').disabled)return;
    const target=latest;
    busy=true;el('maintenanceInstall').disabled=true;
    try{
      if(!await bubbleConfirm({title:'更新到 '+target.sha.slice(0,7)+'？',message:target.message,
        note:'会先测试和备份，再切换版本，期间会短暂断开。建议等当前回复完成后更新。',confirmText:'更新'}))return;
      deployment(await call('/updates/start','POST',{sha:target.sha}));clearTimeout(timer);timer=setTimeout(loop,2000);
    }catch(e){
      error(e.message);deployment({status:'uncertain',detail:'正在重新读取部署状态，请勿重复更新。'});
      clearTimeout(timer);timer=setTimeout(loop,2000);
    }finally{busy=false;deployment(currentDeployment);}
  };
  el('maintenanceCheckHealth').onclick=()=>action(el('maintenanceCheckHealth'),async()=>{await call('/health','POST',{});await refresh();clearTimeout(timer);timer=setTimeout(loop,2000);});
  el('maintenanceDaily').onchange=async()=>{
    const input=el('maintenanceDaily'),wanted=input.checked;input.disabled=true;error();
    try{await call('/schedule','PUT',{enabled:wanted});}
    catch(e){input.checked=!wanted;error(e.message);}
    finally{input.disabled=false;}
  };
  el('maintenanceDismiss').onclick=()=>action(el('maintenanceDismiss'),async()=>{deployment(await call('/updates/dismiss','POST',{}));await refresh();});
  el('maintenanceReload').onclick=()=>location.reload();
  document.addEventListener('visibilitychange',()=>{
    clearTimeout(timer);if(visible())window.MorrowMaintenance.open();
  });
})();
