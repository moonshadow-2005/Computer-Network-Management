// On-demand reads only. A direction is always relative to the test client.
(() => {
  'use strict';
  const {el, div, note, table, btn, stats, csv, save, time} = window.NmsAnalytics.ui;
  const source = $('iperf-source'), summary = $('iperf-coverage'), detail = $('iperf-evidence');
  const download = $('iperf-coverage-export');
  const roles = {client:'发送端', server:'接收端', reference:'样例参考点'};
  const reasons = {
    not_succeeded:'任务未成功', received_bytes_unavailable:'缺有效接收字节', invalid_window:'任务时间无效', invalid_result:'传输结果不完整',
    receiver_mismatch:'接收报告不一致', endpoint_mismatch:'端点不一致', missing_counters:'缺原始计数',
    counter_mismatch:'计数差分不一致', invalid_interval:'区间无效', no_samples:'无同期样本',
    too_many_intervals:'区间过多', incomplete:'覆盖不完整', overlap:'区间重叠'
  };
  const why = reason => reasons[reason] || named(reason);
  const bytes = n => n == null ? '—' : BigInt(n).toLocaleString('zh-CN') + ' B';
  function span(a,b) {
    if(!a || !b || !Number.isFinite(Date.parse(a)) || !Number.isFinite(Date.parse(b))) return '—';
    const start=time(a), end=time(b);
    return start+' 至 '+(start.slice(0,10)===end.slice(0,10)?end.slice(11):end);
  }
  let summaryId=0, detailId=0;
  function coverageRows(data) {
    return [['source','client','server','enabled_now','succeeded','failed','cancelled','unfinished',
      'unverified','latest_success_id','latest_success_finished_utc','received_bps','received_bytes','latest_attempt_id'],
      ...data.items.map(p=>[data.data_source,p.client_device_id,p.server_device_id,p.enabled,p.succeeded,
        p.failed,p.cancelled,p.unfinished,p.unverified,p.latest_success?.task_id,p.latest_success?.finished_at,
        p.latest_success?.received_bps,p.latest_success?.received_bytes,p.latest_attempt?.task_id])];
  }
  function observationRows({task:t,observations}) {
    return [['task_id','source','client','server','task_start_utc','task_end_utc','received_bytes','role',
      'interface_id','interval_start_utc','interval_end_utc','in_bytes','out_bytes','reason','metric_ids','counter_ids',
      'other_verified_task_count','overlapping_task_ids'],
      ...observations.map(o=>[t.task_id,t.data_source,t.client_device_id,t.server_device_id,t.started_at,
        t.finished_at,t.received_bytes,o.role,o.interface_id,o.start,o.end,o.in_bytes,o.out_bytes,o.reason,
        o.intervals.map(p=>p.metric_id).join(';'),[...new Set(o.intervals.flatMap(p=>p.source_sample_ids))].join(';'),
        o.overlapping_task_ids?.length,o.overlapping_task_ids?.join(';')])];
  }
  function button(task) {
    const b=btn('核对数据',()=>inspect(task),'an-link');
    b.setAttribute('aria-label','核对测速任务 '+task.task_id);
    return b;
  }
  function lookup(){
    const box=div('an-tools'), label=el('label','早期任务编号'), input=el('input'), status=note('');
    input.type='text';input.autocomplete='off';input.placeholder='粘贴网元对流量中的完整编号';
    label.append(input);
    function check(){
      const id=input.value.trim();
      const valid=source.value==='live'
        ? /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id)
        : source.value==='sample' && /^sample-iperf-[0-9]{1,8}$/.test(id);
      if(!valid){
        status.textContent='请核对来源并填写完整任务编号。';
        return;
      }
      status.textContent='';
      return inspect({task_id:id.toLowerCase(),data_source:source.value});
    }
    input.addEventListener('keydown',e=>{
      if(e.key==='Enter'&&!e.isComposing){e.preventDefault();check();}
    });
    box.append(label,btn('按编号核对',check),status);
    return box;
  }
  async function coverage(keepDetail=false) {
    const id=++summaryId;
    if(!keepDetail) { ++detailId; detail.replaceChildren(); }
    download.hidden=true;
    download.onclick=null;
    summary.replaceChildren(note('正在读取已保存的测速记录…'));
    try {
      const d=await api('/iperf/coverage?source='+source.value);
      if(id!==summaryId) return;
      if(!d.total) {
        summary.replaceChildren(note('该来源没有登记的测试主机对。'));
        return;
      }
      const rows=d.items.map(p=>{
        const t=p.latest_success;
        const state=p.latest_attempt ? (p.latest_attempt.reason && p.latest_attempt.task_state==='succeeded'
          ? '结果待核' : named(p.latest_attempt.task_state)) : '暂无记录';
        return [p.client_node+' → '+p.server_node,t?button(t):'—',t?rateLabel(t.received_bps):'—',
          p.succeeded,p.failed,p.enabled?'已配置':'未启用',state,t?time(t.finished_at):'—',
          p.cancelled,p.unfinished,p.unverified];
      });
      summary.replaceChildren(note(`${named(d.data_source)} · ${d.covered} / ${d.total} 个方向有有效结果。按历史普通任务统计，当前配置仅反映开关与名单。未测方向的性能未知。`),
        table(['方向','最近成功','接收速率','成功','失败','当前配置','最近状态','成功时间（北京）','取消','未完成','待核'],rows));
      summary.append(lookup());
      if(d.excluded) summary.append(note('另有 '+d.excluded+' 条记录与登记的主机对不符，已排除。'));
      download.hidden=false;
      download.onclick=()=>csv('测速方向-'+d.data_source,coverageRows(d));
    } catch(e) {
      if(id===summaryId) summary.replaceChildren(note('方向记录读取失败，'+e.message));
    }
  }
  // Select one observation per role by directional volume, never by inferred route.
  function timeline(t, rows) {
    const segments=[['任务',t.started_at,t.finished_at]];
    for(const role of ['client','server','reference']) {
      const o=rows.find(x=>x.role===role && !x.reason);
      if(o) segments.push([o.interface_id,o.start,o.end]);
    }
    if(segments.length===1) return null;
    const box=div('iperf-time');
    box.append(el('strong','任务与采样区间'),note('各端选取对应方向增量最大的接口。色条按实际时长绘制，竖线标记任务起止。'));
    const lo=Math.min(...segments.map(s=>Date.parse(s[1]))), hi=Math.max(...segments.map(s=>Date.parse(s[2])));
    const pos=s=>100*(Date.parse(s)-lo)/(hi-lo);
    for(const [i,[label,a,b]] of segments.entries()) {
      const line=div('iperf-track');
      const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
      svg.setAttribute('aria-hidden','true');
      function bar(x,width,fill) {
        const r=document.createElementNS(svg.namespaceURI,'rect');
        for(const [k,v] of Object.entries({x:x+'%',width:width+'%',y:3,height:10,rx:3,fill})) r.setAttribute(k,v);
        svg.append(r);
      }
      bar(0,100,'#e8edf6');
      bar(pos(a),pos(b)-pos(a),i===0?'#5853d5':'#008578');
      for(const mark of [t.started_at,t.finished_at]) {
        const tick=document.createElementNS(svg.namespaceURI,'line');
        for(const k of ['x1','x2']) tick.setAttribute(k,pos(mark)+'%');
        tick.setAttribute('y2','16'); tick.setAttribute('stroke','#302f76');
        svg.append(tick);
      }
      line.append(el('span',label),svg,el('b',(Date.parse(b)-Date.parse(a))/1000+' 秒'),el('small',span(a,b)));
      box.append(line);
    }
    return box;
  }
  function comparisons(rows) {
    if(!rows.some(o=>o.before || o.after)) return null;
    const wrap=el('details');
    wrap.append(el('summary','对照测速前后的接口速率'),
      note('发送端看出方向，接收端看入方向。每列按各自采样时长计算。缺少连续有效的相邻读数时留空。背景流量也会变化，不能将差值直接归给测速。'));
    const readings=rows.filter(o=>!o.reason && o.role!=='reference').map(o=>{
      const outgoing=o.role==='client';
      function rate(interval) {
        if(!interval) return '—';
        const duration=(Date.parse(interval.end)-Date.parse(interval.start))/1000;
        const n=outgoing?interval.out_bytes:interval.in_bytes;
        return formatRate(Number(BigInt(n)*8n)/duration)+' · '+duration+' 秒';
      }
      return [o.interface_id,outgoing?'出':'入',rate(o.before),rate(o),rate(o.after)];
    });
    if(!readings.length) return null;
    wrap.append(table(['接口','方向','前一区间','任务所在区间','后一区间'],readings));
    return wrap;
  }
  function overlap(item){
    const ids=item.overlapping_task_ids;
    if(!Array.isArray(ids))return '无法核对';
    if(!ids.length)return '未见重叠';
    const label=el('strong','重叠 '+ids.length+' 项','iperf-overlap');
    label.title=ids.join('、');
    return label;
  }
  function render(data) {
    const {task:t,observations}=data;
    const actions=div('an-tools');
    actions.append(btn('导出核对 JSON',()=>save('测速核对-'+t.task_id+'.json',JSON.stringify(data,null,2),'application/json')),
      btn('重新核对',()=>inspect(t)),btn('收起',()=>{++detailId;detail.replaceChildren();}));
    detail.replaceChildren(el('h3',t.client_device_id+' → '+t.server_device_id+' · '+named(t.data_source)),
      note(t.task_id+' · '+span(t.started_at,t.finished_at)+'（北京时间，含任务准备与结束）'),actions);
    if(t.reason) {detail.append(note(why(t.reason)+'，不计算接口对照。'));return;}
    detail.append(stats([['目标速率 · '+(t.duration_s??'—')+' 秒',formatRate(t.target_bps)],
      ['接收吞吐量',formatRate(t.received_bps)],['发送字节',bytes(t.sent_bytes)],['接收字节',bytes(t.received_bytes)]]),
      note((t.server_bytes==null?'没有独立的服务端接收记录':'两端接收统计一致')+
        '。'+(t.block_bytes?'TCP 写入长度为 '+bytes(t.block_bytes)+'。':'')+
        (t.retransmits==null?'未记录重传次数。':'TCP 重传 '+t.retransmits+' 次。')+'收发字节差不能折算为丢包率。目标速率用于限制发送，接收吞吐量反映本次受控传输，不能推断链路最大带宽。'));
    if(!observations.length) {detail.append(note('没有可核对的同源接口。'));return;}
    actions.prepend(btn('导出接口 CSV',()=>csv('测速接口-'+t.task_id,observationRows(data))));
    const ok=observations.filter(o=>!o.reason);
    detail.append(el('h4',`同期接口 · ${ok.length} / ${observations.length} 个观测点完整覆盖`),
      note('只取与任务重叠的完整采样区间。每行包含背景流量，接口彼此独立，不能相加或据此判定传输路径。'));
    if(ok.length){
      const other=data.overlapping_tasks||[];
      const hits=ok.filter(o=>o.overlapping_task_ids?.length);
      if(hits.length){
        const warning=div('iperf-overlap-note');
        warning.append(el('strong',hits.length+' 个接口的采样区间还与其他测速任务重叠'),
          note('采样区间可能比测速更长。下列任务与这些区间有时间交集，无法仅凭计数器拆分各次测速与背景流量。'),
          table(['其他测速方向','任务起止（北京）','任务编号'],other.map(t=>[
            t.client_device_id+' → '+t.server_device_id,span(t.started_at,t.finished_at),t.task_id])));
        detail.append(warning);
      }
      detail.append(note('重叠检查只比较同来源、结果可核实的成功测速任务，含准备和结束时间。未见重叠也不能排除其他流量。'));
    }
    if(observations.some(o=>o.role==='reference')) detail.append(note('样例参考点是独立的构造路由器，与测速端点无已知路径关系。'));
    const rows=observations.slice().sort((a,b)=>{
      const weight=o=>BigInt((o.role==='server'?o.in_bytes:o.out_bytes)??-1);
      return weight(a)===weight(b)?0:weight(a)>weight(b)?-1:1;
    });
    const chart=timeline(t,rows);
    if(chart) detail.append(chart);
    const comparison=comparisons(rows);
    if(comparison) detail.append(comparison);
    detail.append(table(['接口','入方向','出方向','其他测速','核对结果','观测点','区间（北京）','指标编号'],
      rows.map(o=>[o.interface_id,bytes(o.in_bytes),bytes(o.out_bytes),overlap(o),o.reason?why(o.reason):'差分一致',
        roles[o.role],span(o.start,o.end),o.intervals.map(p=>'#'+p.metric_id).join('、')||'—'])));
    const parts=rows.flatMap(o=>o.intervals.map(p=>[o.interface_id,'#'+p.metric_id,span(p.start,p.end),
      p.source_sample_ids.join(' → ')||'—',bytes(p.in_bytes),bytes(p.out_bytes),overlap(p),p.reason?why(p.reason):'差分一致']));
    if(parts.length) {
      const box=el('details');
      box.append(el('summary','采样区间与原始计数器编号'),table(['接口','指标','区间（北京）','计数样本','入增量','出增量','其他测速','状态'],parts));
      detail.append(box);
    }
  }
  async function inspect(task) {
    if(source.value!==task.data_source) {
      source.value=task.data_source;
      coverage();
    }
    const id=++detailId;
    detail.replaceChildren(note('正在复核接口计数器…'));
    try {
      const d=await api('/tasks/'+encodeURIComponent(task.task_id)+'/evidence');
      if(id!==detailId) return;
      if(d.task?.task_id!==task.task_id || d.task.data_source!==source.value){
        detail.replaceChildren(note('任务编号或来源不匹配，请核对当前选择。'));
        return;
      }
      render(d);
    } catch(e) {
      if(id!==detailId) return;
      detail.replaceChildren(note('核对失败，'+e.message));
    }
    if(location.hash==='#performance/iperf') {
      detail.focus({preventScroll:true});
      detail.scrollIntoView({block:'start'});
    }
  }
  let current='', shown='';
  function open() {
    if(location.hash!=='#performance/iperf' || !current || shown===current) return;
    shown=current;
    coverage(true);
  }
  function update(items) {
    if(!summaryId && !current && items[0]?.data_source==='sample') source.value='sample';
    current=JSON.stringify([currentHealth?.iperf3_enabled,currentHealth?.live_enabled,
      currentHealth?.iperf3_allowed_devices,items.map(t=>[t.task_id,t.task_state])]);
    open();
  }
  window.NmsIperfEvidence={button,update};
  source.addEventListener('change',()=>coverage());
  $('iperf-coverage-refresh').addEventListener('click',()=>coverage());
  window.addEventListener('hashchange',open);
})();
