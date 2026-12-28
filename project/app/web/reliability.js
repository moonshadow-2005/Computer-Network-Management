// Poll separately from the heavier dashboard. Never represent silence as recovery.
(() => {
  'use strict';
  const page='#fault/reliability', notice=$('pulse-notice'), detail=$('pulse-detail');
  const active=()=>location.hash===page;
  const state={disabled:'未启用',starting:'启动中',ok:'采样正常',partial:'部分样本无效',
    stale:'心跳过期',write_error:'采样未提交',offline:'网管连接中断'};
  const peer={unconfigured:'尚未接入',ready:'已核对',unavailable:'读取失败',invalid:'数据无效',
    stale:'证据过期',no_overlap:'时刻不重叠',same_site:'重复观测点'};
  const label={reply:'有响应',loss:'连续丢包',unknown:'待核实'};
  const el=(tag,text='',cls='')=>{
    const n=document.createElement(tag);n.textContent=text;n.className=cls;return n;
  };
  const seconds=v=>v==null?'—':v+' 秒';
  const stamp=v=>v?localTime(v):'—';
  function witnessPanel(data,open){
    const h=data.heartbeat,fresh=['ok','partial'].includes(h.state);
    const ready=data.witness==='ready',count=Object.keys(data.peers||{}).length;
    const scope=ready?(fresh?'已对照 '+count+' / '+Object.keys(h.nodes).length+' 个节点':'本地心跳异常，暂停对照'):
      (peer[data.witness]||'状态未知');
    const panel=el('div','','pulse-tip');
    panel.append(el('span','第二观测点 · '+scope,'badge '+(ready&&fresh?'ok':'partial')));
    if(ready&&fresh){
      panel.append(el('p','只对有同期证据的节点作双点判断。其余节点仍以 DEV 单点观测为准。','footer-note'));
      return panel;
    }
    const message={
      unconfigured:'当前仅有 DEV 单点观测，无法区分本地路径异常和目标失联。',
      unavailable:'检查快照是否为可读的本机普通文件，并使用绝对路径。',
      invalid:'核对心跳 JSON、观测标识和格式，文件不能超过 16 KiB。',
      same_site:'双方观测标识相同。转发 DEV 自身的心跳不能提供第二份证据。',
      stale:'核对时钟与快照更新时间。只采用最近 45 秒内的有效心跳。',
      no_overlap:'检查两端是否有共同节点，且同一节点的记录相差不超过 30 秒。'
    };
    panel.append(el('p',message[data.witness]||'先恢复本地采样，再核对双点证据。','footer-note'));
    const steps=el('details','','witness-steps');
    steps.open=Boolean(open);
    steps.append(el('summary','如何接入另一台已授权主机'));
    const list=el('ol');
    list.append(el('li','确认另一台已授权主机独立采样相同节点，并校准两端时钟。'),
      el('li','用 tools.reliability_watch 的 --export 导出该实例的心跳，通过受信渠道持续同步到 DEV 的专用文件。'),
      el('li','管理员将 NMS_WITNESS_FILE 设为该普通文件的绝对路径，重启服务。检查最近 45 秒内的快照及节点记录，两端同节点采样应相差不超过 30 秒。'));
    steps.append(list);panel.append(steps);
    return panel;
  }
  function card(caption,value,note,tone=''){
    const box=el('div','','pulse-card '+tone);
    box.append(el('span',caption),el('strong',value),el('small',note));return box;
  }
  function summary(h){
    const losses=Object.entries(h.nodes||{}).filter(([,n])=>n.state==='loss').map(([id])=>id);
    let problem='';
    if(['offline','stale','write_error'].includes(h.state)){
      problem=state[h.state]+'，此前的在线状态可能过期。先检查采集器和连接。';
    }else if(losses.length){
      problem=losses.join('、')+' 连续丢包。'+(losses.length>1?'请先核对共同路径。':'请对照管理协议与第二观测点。');
    }else if(h.inventory_late){
      problem='设备盘点已超过 '+h.inventory_age_s+' 秒未完成，请核对接口数据时间。';
    }else if(h.state==='partial'){
      problem='本轮仅取得 '+h.measured+' / '+h.expected+' 份有效测量，缺测项需复核。';
    }
    notice.hidden=!problem||active();
    notice.textContent=problem+'　查看监控可靠性 →';
    if(!active())return;
    const root=$('pulse-summary');
    root.replaceChildren();
    if(h.state==='disabled'){
      root.append(el('p','当前实例未启用独立采样。演示库和仅手动采集的实例不会自动发包。','pulse-tip'));return;
    }
    if(problem)root.append(el('p',problem,'pulse-tip caution'));
    const grid=el('div','','pulse-grid');
    grid.append(card('采样心跳',state[h.state],h.seq?'第 '+h.seq+' 轮 · '+seconds(h.age_s)+'前提交':'等待新证据',h.state==='ok'?'good':''),
      card('有效测量',h.expected?h.measured+' / '+h.expected:'—','包含别名，全丢包也属有效测量'),
      card('相邻提交间隔',seconds(h.gap_s),h.interval_s?'目标间隔 '+seconds(h.interval_s):'等待连接'),
      card('设备盘点',h.inventory_late?'更新延迟':h.inventory_run?'#'+h.inventory_run:'等待首轮',
        h.inventory_run?({succeeded:'成功',partial:'部分完成',failed:'失败'}[h.inventory_state]||'待核对')+' · '+seconds(h.inventory_age_s)+'前完成':'与 Ping 独立运行'));
    root.append(grid);
  }
  const diagnosis={
    shared_path:'共同路径候选',boundary_port:'有异常接口可核对',contradiction:'存在相反证据',
    observer:'优先检查观测端',observation:'继续观察',path_disagreement:'两处观测结果不同',
    simultaneous:'同一时段出现，尚无共同节点证据',single:'单点失联'
  };
  function cases(parent,data,compact=false){
    const expanded=new Set(Array.from(parent.querySelectorAll('details[open]')).map(d=>d.dataset.key));
    parent.replaceChildren();
    const selected=$('fault-device').value;
    for(const g of data.groups){
      const d=g.diagnosis;if(!d)continue;
      const members=data.events.filter(e=>g.event_ids.includes(e.event_id));
      if(compact&&(!g.confirmed||selected&&!members.some(e=>e.device_id===selected)))continue;
      const row=el('article','','incident-card'),head=el('div','','incident-title');
      head.append(el('b',diagnosis[d.kind]),el('span',g.confirmed+' 条已核实 · '+(members.length-g.confirmed)+' 条观察'));
      row.append(head,el('p',g.nodes.join('、')+'　·　首次异常或记录于 '+stamp(g.since)));
      for(const c of d.candidates){
        row.append(el('strong','优先核对 '+c.node+' 及其接入链路'),
          el('p','按逻辑拓扑，移除 '+c.node+' 会同时隔开 '+c.affected.join('、')+'。请再对照实际路由和端口状态。'));
      }
      for(const c of d.conflicts)row.append(el('p',c.responding.join('、')+' 仍响应，不能用 '+c.node+' 整体中断解释全部现象。'));
      for(const p of d.ports){
        const a=el('a',p.interface+' 运行关闭 · 事件 #'+p.event+' ↗');a.href='/events/'+p.event;
        row.append(a,el('p','该接口与 '+p.peer+' 处于同一双节点子网，先核对接口和对端。'));
      }
      for(const signal of g.signals||[]){
        const a=el('a',signal.node+' · '+window.NmsAnalytics.signalLabels[signal.kind]+' #'+signal.number+' ↗');
        a.href='/risks/'+signal.number;
        const line=el('p','同机独立风险 · '+stamp(signal.at)+'　');line.append(a);row.append(line);
      }
      if(d.boundary.length)row.append(el('p','仍有响应的相邻节点　'+d.boundary.join('、')));
      if(d.kind==='observer')row.append(el('p','DEV 自测或其他设备响应不足，先查观测端、采集心跳和出口。'));
      else if(d.kind==='observation')row.append(el('p','仍有在线证据或核实条件不足，暂不判定整机不可达。'));
      else if(!d.candidates.length&&!d.ports.length)row.append(el('p',g.summary));
      row.append(el('small',(d.reference?'部分连接引用历史清单。':'')+'同一时段与逻辑连接只能提供线索，根因仍需核实。'));
      const list=el('details'),key=g.event_ids.join('-');
      list.dataset.key=key;list.open=expanded.has(key);
      list.append(el('summary','展开 '+members.length+' 条原始事件与判定依据'));
      for(const e of members){
        const a=el('a',e.node+' · 事件 #'+e.event_id+' ↗');a.href='/events/'+e.event_id;
        list.append(a,el('p',e.alarm_reason));
        if(e.online){
          const when={before:'首次异常之前',since:'首次异常时或之后',unknown:'首次异常时间未知'}[e.online.timing];
          const channel={interface:'接口可读',ping:'地址有回复',inventory:'地址表有返回'}[e.online.channel];
          list.append(el('p',stamp(e.online.at)+' · '+channel+' · '+when));
        }
      }
      const tools=el('div','','incident-tools');
      tools.append(window.NmsAnalytics.ui.btn('回放这一组',()=>window.NmsAnalytics.openEvent(members.at(-1))),
        window.NmsAnalytics.ui.btn('让助手综合诊断',()=>window.NmsAnalytics.suggest(
          '综合诊断 '+g.nodes.join('、')+' 的关联告警，核实最近 1 小时的影响范围、根因候选与反证。')));
      row.append(list,tools);parent.append(row);
    }
    parent.hidden=!parent.children.length;
  }
  function show(data){
    const h=data.heartbeat;
    const previous=detail.querySelector('.incident-groups')||el('div','','incident-groups');
    const expanded=detail.querySelector('.witness-steps')?.open;
    detail.replaceChildren();
    if(h.state==='disabled')return;
    const fresh=['ok','partial'].includes(h.state);
    detail.append(witnessPanel(data,expanded),el('h4','关联诊断'));
    if(!data.groups.length)detail.append(el('p',fresh?'暂未发现达到连续丢包门槛的可达性事件。':'监控证据不足，暂停判断当前故障。','pulse-tip'));
    cases(previous,data);detail.append(previous);
    detail.append(el('h4','观测点对照'),
      el('p','仅合并 60 秒内先后失联、对照证据相同的事件。横线表示没有可比较的第二点记录。','footer-note'));
    const matrix=el('div','','pulse-nodes');
    for(const [name,n] of Object.entries(h.nodes)){
      const other=data.peers[name];
      const item=el('div','','pulse-node '+(fresh?n.state:'unknown'));
      item.append(el('b',name),el('span',fresh?label[n.state]:'过期'),el('small','第二点 · '+(fresh&&other?label[other.state]:'—')));
      item.title='DEV '+stamp(n.at)+' / 第二点 '+stamp(other?.at);
      matrix.append(item);
    }
    detail.append(matrix,el('h4','可达性事件计时'),
      el('p','发现和恢复均从首次异常样本算起。知悉耗时从首次核实算起。缺少时间记录时留空，不能推断实际断电时刻。','footer-note'));
    if(!data.events.length)detail.append(el('p','暂无实网不可达事件。','pulse-tip'));
    for(const e of data.events){
      const row=el('div','','pulse-case');
      const a=el('a',e.node+' · 事件 #'+e.event_id+' ↗');a.href='/events/'+e.event_id;
      row.append(a,el('b',({confirmed:'已核实',observation:'待核实',recovered:'已恢复'})[e.alarm_state]),
        el('p','发现 '+seconds(e.detection_s)+'　知悉 '+seconds(e.acknowledgement_s)+'　恢复 '+seconds(e.recovery_s)),
        el('small','首次异常 '+stamp(e.first_failure)+'　首次核实 '+stamp(e.confirmed_at)+'　恢复 '+stamp(e.recovered_at)));
      detail.append(row);
    }
    detail.append(el('h4','最近的心跳中断'));
    if(!data.gaps.length)detail.append(el('p','暂无超过 '+seconds(h.deadline_s)+' 的已恢复心跳间隔。','pulse-tip'));
    for(const g of data.gaps)detail.append(el('p',stamp(g.previous_at)+' → '+stamp(g.resumed_at)+'　间隔 '+seconds(g.seconds),'pulse-tip'));
  }
  let busy=false, pending=false;
  async function check(){
    const selected=active(),current=$('current-incidents');
    const onCurrent=()=>['#fault/current','#fault'].includes(location.hash);
    for(const id of ['fault-filter-row','fault-filter-summary'])$(id).hidden=selected;
    if(busy){pending=true;return;}
    busy=true;
    const controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),8000);
    try{
      const h=await api('/monitor/heartbeat',{signal:controller.signal,cache:'no-store'});
      summary(h);
      if(active()||onCurrent()){
        if(h.state==='disabled'){detail.replaceChildren();current.hidden=true;}
        if(h.state!=='disabled'){
          try{
            const d=await api('/monitor/reliability',{signal:controller.signal,cache:'no-store'});
            if(active()){summary(d.heartbeat);show(d);}
            else if(onCurrent())cases(current,d,true);
          }catch{current.hidden=true;detail.replaceChildren(el('p','本次未能读取事件明细，请检查数据库。','pulse-tip caution'));}
        }
      }
    }catch{
      current.hidden=true;summary({state:'offline'});detail.replaceChildren();
    }finally{
      clearTimeout(timer);busy=false;
      if(pending){pending=false;check();}
    }
  }
  window.addEventListener('hashchange',check);
  $('refresh').addEventListener('click',check);
  $('fault-device').addEventListener('change',check);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)check();});
  setInterval(()=>{if(!document.hidden&&$('auto-refresh').checked)check();},10000);
  check();
})();
