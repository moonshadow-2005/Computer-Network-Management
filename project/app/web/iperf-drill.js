// Only explicit administrator actions perform transfers. Topology, traffic and health remain live.
(() => {
  const toggle = document.getElementById('drill-toggle');
  const panel = document.getElementById('drill-panel');
  if (!toggle || !panel) return;
  const map = panel.closest('.machine-map');
  const stages = {starting:'正在建立基线', baseline:'首次传输成功', retrying:'正在重试',gap:'传输中断',
    restoring:'正在重建接收端', restored:'复测通过', cancelled:'已取消', expired:'计划已过期',
    interrupted:'演练已中断', inconclusive:'证据不足'};
  let data, busy=false, generation=0, timer;
  const make=(tag,t,cl='')=>{
    const e=document.createElement(tag); e.textContent=t; e.className=cl;return e;
  };
  const label=(name,cb,style='')=>{
    const e=make('button',name,style);e.type='button';e.onclick=cb;return e;
  };
  const bytes=v=>v.toLocaleString('zh-CN')+' B';
  function close(){
    panel.hidden=true;
    toggle.setAttribute('aria-expanded','false');
    map.classList.remove('drill-open');
    delete map.dataset.drill;
    clearTimeout(timer);
  }
  function show(job,opts={}){
    if(panel.hidden)return;
    clearTimeout(timer);
    const state=job?.state||'ready';
    const active=['baseline','gap'].includes(state);
    const pending=['starting','retrying','restoring'].includes(state);
    const title=make('div','','dr-head');
    title.append(make('strong','实网服务演练'),label('收起',close,'dr-quiet'));
    panel.replaceChildren(title);
    const route=make('div','','dr-pair');
    route.append(make('strong','R1'),make('span','发送  →  接收'),make('strong','R6'));
    panel.append(route,make('p','host-1  →  host-2   ·   1 秒   ·   2 Mbit/s','dr-small'));
    map.dataset.drill=state;
    const status=make('div','','dr-status');
    status.append(make('strong',opts.title||stages[state]||'已授权的测速端点'),
      make('p',opts.note||job?.message||'先完成一次限速传输，再重试已退出的一次性接收端。仅测试服务，不改设备配置。'));
    panel.append(status);
    if (job?.before || job?.after){
      const list=make('div','','dr-facts');
      for(const [name,v] of [['首次',job.before],['复测',job.after]]){
        if(!v)continue;
        const line=make('div','','dr-measure');
        line.append(make('span',name+'接收'),make('b',bytes(v.server_bytes)));
        list.append(line);
      }
      panel.append(list);
    }
    if(opts.busy)return;
    const actions=make('div','','dr-actions');
    if(data.enabled&&!opts.error){
      if(state==='gap'){
        panel.append(make('p','预设方案 · 仅为下一次传输重建 R6 接收端，核对两份接收统计，再自动退出。','dr-plan'));
      }
      if(!pending){
        const [step,caption]=state==='gap'?['restore','确认重建并复测']:state==='baseline'?
          ['retry','重试已退出的接收端']:['start',job?'开始新一轮限速传输':'开始首次限速传输'];
        actions.append(label(caption,()=>execute(step,job),'dr-primary'));
        if(active)actions.append(label('取消演练',()=>execute('cancel',job),'dr-quiet'));
      }
    }
    actions.append(label('刷新记录',()=>load(true),'dr-quiet'));
    panel.append(actions);
    if(job){
      panel.append(make('div','演练记录 · '+job.id.slice(0,8),'dr-small'));
      for(const entry of job.history){
        const t=new Date(entry.at).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
        panel.append(make('div',t+'　'+stages[entry.state],'dr-log'));
      }
      if(!pending&&job.history.length)panel.append(label('回放这次演练',()=>{close();window.NmsAnalytics.openExercise(job);},'dr-quiet'));
      if(!pending)panel.append(label('导出 Markdown',()=>download(job),'dr-quiet'));
    }
    if(active||pending)timer=setTimeout(()=>load(true),pending?3000:Math.max(1000,(job.expires-data.server_time+1)*1000));
  }
  function download(job){
    const lines=['# 实网测速服务演练', '', 'R1 → R6，仅本次测速任务。设备状态以正式拓扑为准。','',
      '编号 '+job.id,'','状态 '+stages[job.state],''];
    for(const item of job.history)lines.push('- '+localTime(item.at)+'　'+item.message);
    for(const [name,v] of [['首次传输',job.before],['复测',job.after]]){
      if(v)lines.push('',name+'　发送 '+bytes(v.sent_bytes)+'，客户端报告接收 '+bytes(v.received_bytes)+'，接收端实收 '+bytes(v.server_bytes)+'。');
    }
    window.NmsAnalytics.ui.save('实网服务演练-'+job.id.slice(0,8)+'.md',lines.join('\n'));
  }
  async function load(render){
    if(busy)return;
    const id=++generation;
    try{
      const result=await api('/iperf-drill');
      if(id!==generation)return;
      data=result;toggle.hidden=!data.enabled&&!data.jobs.length;
      if(render)show(data.jobs[0]);
    }catch(e){
      if(render&&id===generation)show(null,{title:'无法读取演练状态',note:e.message,error:true});
    }
  }
  async function execute(step,job){
    if(busy)return;
    busy=true;++generation;
    const progress={start:'正在核对首次传输',retry:'正在重试同一传输',restore:'正在重建并复测',cancel:'正在取消'};
    show(job,{title:progress[step],note:'请等待实网端点返回结果。',busy:true});
    let failure;
    try{
      await api('/tasks/iperf3',{method:'POST',
        headers:{'Content-Type':'application/json','X-Admin-Token':document.getElementById('admin-token').value},
        body:JSON.stringify({exercise:'receiver_gap',step,previous:job?.id||'none',approved:true})});
    }catch(e){failure=e.message;}
    finally{busy=false;}
    if(failure)show(null,{title:'请刷新演练记录',note:failure,error:true});
    else await load(true);
  }
  toggle.onclick=()=>{
    if(!panel.hidden){close();return;}
    panel.hidden=false;toggle.setAttribute('aria-expanded','true');
    map.classList.add('drill-open');
    if(busy)show(null,{title:'正在处理上一步',note:'请等待实网端点返回。',busy:true});
    else load(true);
  };
  load(false);
})();
