// Fixed plans from the server. Navigation and AI can only open this view.
(() => {
  'use strict';
  const hash='#operations/remediation', root=document.getElementById('rm-center');
  const msg=document.getElementById('rm-message');
  const names={detected:'检测到异常',preview:'待确认',applying:'执行中',verifying:'等待复测',succeeded:'复测通过',
    failed:'执行失败',interrupted:'中断待核实',rolling_back:'正在回滚',rolled_back:'已回滚',rollback_failed:'回滚待核查',
    expired:'预览已过期',cancelled:'已取消',superseded:'现场已变化',inconclusive:'需人工复核'};
  const title={lab_link:'隔离链路',lab_address:'地址配置',collector:'采集线程'};
  const fmt=t=>localTime(t*1000);
  const el=(tag,text='',cls='')=>{
    const n=document.createElement(tag); n.className=cls;n.textContent=text;return n;
  };
  const div=cls=>el('div','',cls);
  function btn(label,fn,cls='secondary'){
    const b=el('button',label,cls);b.type='button';b.onclick=fn;return b;
  }
  function link(text,href){
    const a=el('a',text);a.href=href;return a;
  }
  const text=(s,c='rm-note')=>el('p',s,c);
  const badge=(s,c='')=>el('span',s,'rm-tag '+c);
  let busy=false, selection, queue, autoTimer;
  function message(s,warning=false){msg.textContent=s;msg.classList.toggle('rm-error',warning);}
  function evidence(snapshot){
    if(!snapshot)return '尚未建立隔离环境';
    if(snapshot.kind==='collector')return (snapshot.healthy?'线程正在运行':'周期线程已停止')+' · 间隔 '+snapshot.interval+' 秒';
    if(snapshot.kind==='lab_link')return snapshot.peer+' · 管理'+(snapshot.admin==='up'?'开启':'关闭')+' · 本端 '+snapshot.monitor_oper;
    return snapshot.address+' · 直连路由 '+(snapshot.route||'未知');
  }
  function check(v){
    if(!v)return '尚未复测';
    if(v.observed?.kind==='collector'){
      if(v.new_run)return '第 '+v.new_run.run_id+' 轮采集已成功完成';
      if(v.heartbeat_advanced)return '数据库读取成功，独立心跳序号已递增';
      if(v.database_read)return '线程已就绪，等待新的成功采集轮次';
      return v.ok?'已确认本次创建的线程停止':'未验证线程或心跳';
    }
    return (v.ping_ok===true?'连通正常':v.ping_ok===false?'目标不可达':'无有效结果')+
      ' · '+(v.attempts?.length||1)+' 次复核 · 最后发送 '+(v.sent??'—')+' / 收到 '+(v.received??'—');
  }
  async function mutate(path,payload){
    if(busy)return;
    busy=true;
    root.querySelectorAll('button').forEach(b=>b.disabled=true);
    message('正在处理，请等待本次操作返回…');
    try{
      const j=await api('/remediation/'+path,{method:'POST',
        headers:{'Content-Type':'application/json','X-Admin-Token':$('admin-token').value},
        body:JSON.stringify(payload)});
      selection=j.id;
      message(j.history.at(-1).note,['failed','interrupted','rollback_failed','inconclusive','superseded'].includes(j.state));
    }catch(error){message(error.message,true);}
    finally{busy=false;await refreshCenter();}
  }
  function timing(j){
    const t=j.timing||{}, value=x=>x==null?'—':x+' 秒';
    return '等待确认 '+value(t.wait_s)+' · 执行 '+value(t.execution_s)+' · 复测 '+value(t.verification_s)+' · 发现至通过 '+value(t.total_s);
  }
  function download(j){
    const lines=['# 智能处置记录','',j.lab?'隔离演练':'项目服务', '','编号 '+j.id,
      '','对象 '+title[j.kind],'','状态 '+names[j.state],'','处置前　'+evidence(j.before),
      '','执行后　'+(j.after?evidence(j.after):'尚未执行'),'','独立复测　'+check(j.verification),
      '','回滚核对　'+(j.rollback_check?check(j.rollback_check):'无'),timing(j),'','## 时间线','',
      ...j.history.map(x=>'- '+fmt(x.at)+'　'+(x.actor==='system'?'系统':'管理员')+'　'+names[x.state]+'　'+x.note)];
    window.NmsAnalytics.ui.save('处置记录-'+j.id.slice(0,8)+'.md',lines.join('\n'));
  }
  function details(j,data){
    const panel=div('rm-focus');
    if(!j){panel.append(el('h4','处置记录'),text('目前没有处置任务。检测到异常后，这里会显示证据、修复范围和复测结果。'));return panel;}
    const target=data.targets.find(x=>x.kind===j.kind);
    const latest=data.jobs.find(x=>x.kind===j.kind)?.id===j.id;
    const head=div('rm-row');
    head.append(el('h4',title[j.kind]+' · '+names[j.state]),btn('下载 Markdown',()=>download(j)));
    panel.append(head,text((j.lab?'隔离演练':'项目服务')+'　'+fmt(j.created)+'　编号 '+j.id.slice(0,8)));
    const steps=div('rm-steps');
    const info=[['诊断证据',j.before?evidence(j.before):'未取得证据'],
      ['修复方案',target?.change||'仅查看历史'],
      ['复测结果',check(j.verification)]];
    for(const [h,v] of info){const stage=div('rm-stage');stage.append(el('b',h),text(v));steps.append(stage);}
    panel.append(steps,text(timing(j)));
    if(j.diagnosis?.observed)panel.append(text('处置前连通性　'+check(j.diagnosis)));
    if(j.after)panel.append(text('执行后　'+evidence(j.after)));
    if(j.rollback_check)panel.append(text('回滚核对　'+check(j.rollback_check)));
    const bar=div('rm-actions');
    if(latest&&target&&data.enabled){
      if(j.state==='preview'){
        panel.append(text('复测方式　'+target.verify),text('回滚影响　'+target.undo),
          text('确认期限　'+fmt(j.expires)+'。仅提交预览的管理员可以确认。','rm-hint'));
        bar.append(btn('确认执行修复',()=>mutate(j.id+'/confirm',{approved:true}),'rm-primary'),
          btn('取消计划',()=>mutate(j.id+'/cancel',{})));
      }
      if(['succeeded','verifying'].includes(j.state)){
        bar.append(btn('再次复测',()=>mutate(j.id+'/verify',{})));
        if(j.lab&&j.state==='succeeded'&&j.undo_until>data.now&&target.snapshot?.generation===j.after?.generation){
          bar.append(btn('预览回滚',()=>{
            bar.replaceChildren(text(target.undo,'rm-hint'),
              btn('确认恢复原故障状态',()=>mutate(j.id+'/rollback',{approved:true}),'rm-risk'),
              btn('保留修复',()=>render(data)));
          }));
        }
      }
    }
    panel.append(bar);
    const history=el('ol','','rm-track');
    for(const x of j.history){
      const row=el('li');row.append(el('time',fmt(x.at).split(' ').at(-1)),
        el('b',names[x.state]),el('span',(x.actor==='system'?'系统':'管理员')+' · '+x.note));
      history.append(row);
    }
    panel.append(history);return panel;
  }
  function render(data){
    const banner=div('rm-banner'), intro=div('rm-intro');
    intro.append(el('h3','智能处置中心'),text(data.lab?'独立实验网络 · 只影响临时虚拟接口和演练采集线程':
        '只允许恢复本项目停止的采集线程。共享设备上的告警仅提供核查建议。'));
    banner.append(intro,badge(data.lab?'隔离演练':data.enabled?'项目服务':'只读模式'),
      btn('刷新证据',()=>{message('');refreshCenter();}));
    const cards=div('rm-cards'+(data.lab?'':' rm-single'));
    for(const t of data.targets){
      const c=div('rm-card'),head=div('rm-row'),o=t.snapshot;
      c.dataset.target=t.kind;
      head.append(el('h4',t.title),badge(!o?'未启动':o.healthy?'正常':'异常',!o?'':o.healthy?'ok':'warn'));
      c.append(head,text(o?evidence(o):data.lab?'模拟故障后会创建独立网络。':'当前没有运行中的采集任务。'));
      if(t.kind==='collector')c.append(text(data.auto?'已启用自动恢复，每次进程启动最多尝试一次。':'自动恢复已关闭。'));
      const job=data.jobs.find(x=>x.kind===t.kind);
      const bar=div('rm-actions');
      if(data.enabled){
        if(job&&['applying','verifying','rolling_back','preview'].includes(job.state)){
          bar.append(btn('查看当前计划',()=>{selection=job.id;render(data);}));
        }else if(o?.healthy===false){
          c.append(text(t.diagnosis,'rm-alert'));
          bar.append(btn('诊断并预览',()=>mutate('preview',{kind:t.kind}),'rm-primary'));
        }else if(data.lab){
          bar.append(btn('模拟故障',()=>mutate('inject',{kind:t.kind})));
        }else c.append(text('状态正常，无需处置。'));
      }else c.append(text('服务端未启用处置写入。'));
      c.append(bar);cards.append(c);
    }
    const main=div('rm-main'),list=div('rm-archive');
    list.append(el('h4','近期任务 · '+data.jobs.length));
    const selected=data.jobs.find(j=>j.id===selection)||data.jobs[0];
    for(const j of data.jobs){
      const row=btn('',()=>{selection=j.id;render(data);},'rm-entry');
      row.setAttribute('aria-pressed',String(j===selected));
      row.append(el('b',title[j.kind]+' · '+names[j.state]),el('small',fmt(j.created)+'　'+j.id.slice(0,8)));
      list.append(row);
    }
    if(!selected)list.append(text('暂无历史记录'));
    main.append(details(selected,data),list);
    root.replaceChildren(banner,cards,main);
    if(queue)root.append(queue);
    clearTimeout(autoTimer);
    if(data.jobs.some(j=>['verifying','preview'].includes(j.state))||data.auto)
      autoTimer=setTimeout(()=>{if(!busy&&location.hash===hash&&!document.hidden)refreshCenter();},10000);
  }
  function tasks(overview,risks){
    const group=div('rm-care');
    group.append(el('h4','需要人工核查的告警与风险'));
    const items=[...overview.recent_alarms,...risks.items].slice(0,8);
    if(!items.length)group.append(text('当前没有已核实的故障或未解除的风险。'));
    for(const r of items){
      const row=div('rm-case'), risk=!!r.risk_id;
      const url=risk?'/risks/'+r.risk_id:'/events/'+r.event_id;
      const advice=r.evidence?.recommendation||r.alarm_reason||
        (r.rule_id?.startsWith('high_utilization_')?'对照同一时段的接口速率与流量排行。':'检查证据时间与服务基线，由维护方复核。');
      row.append(link((r.data_source==='sample'?'样例 · ':'')+r.device_id+' · '+named(r.rule_id||r.type),url),text(advice));
      group.append(row);
    }
    group.append(link('全部风险记录 →','#security/risks'),link('当前故障 →','#fault/current'));
    return group;
  }
  let generation=0;
  async function refreshCenter(){
    if(location.hash!==hash||busy)return;
    const id=++generation;
    try{
      const data=await api('/remediation');
      if(id!==generation||busy)return;
      render(data);
      const [summary,open,ack]=await Promise.all([api('/overview'),api('/risks?state=open&limit=8'),api('/risks?state=acknowledged&limit=8')]);
      if(id!==generation||busy)return;
      queue?.remove();queue=tasks(summary,{items:[...open.items,...ack.items]});root.append(queue);
    }catch(e){if(id===generation)message(e.message,true);}
  }
  window.addEventListener('hashchange',refreshCenter);
  refreshCenter();
})();
