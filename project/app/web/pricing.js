// Prices stay in the browser. All rows refer to the same monthly scenario.
(() => {
  'use strict';
  const {defaults,calculate,scenarios,scenario}=window.NmsPricing;
  const labels={free:'每月免费额度（GB）',unit:'按量单价（元/GB）',flat:'固定月费（元/月）',tier:'每月首档额度（GB）',
    first:'首档（元/GB）',extra:'超额（元/GB）',peak:'峰值月价（元/Mbps）',p95:'P95 月价（元/Mbps）',budget:'按量月预算（元）'};
  function el(tag,text,cls){
    const node=document.createElement(tag);
    if(cls)node.className=cls;
    if(text!=null)node.textContent=text;
    return node;
  }
  const div=cls=>el('div',null,cls);
  const fmt=(x,unit='',places=3)=>!Number.isFinite(x)?'—':
    x>0 && x<10**-places ? '< '+10**-places+unit : x.toLocaleString('zh-CN',{maximumFractionDigits:places})+unit;
  const money=x=>!Number.isFinite(x)?'—':x>0&&x<.01?'< ¥0.01':'¥'+x.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
  const gb=x=>fmt(x,' GB',4);
  const stamp=iso=>new Date(Date.parse(iso)+28800000).toISOString().slice(5,19).replace('T',' ');
  function stat(name,value){
    const cell=div('pr-stat');
    cell.append(el('span',name),el('strong',value));
    return cell;
  }
  function basis(plan,r,s){
    const billed=Math.max(0,r.volumeGB-s.free);
    switch(plan.id){
      case 'flat': return '每月固定 ¥'+fmt(s.flat,'',4)+'，用量不限';
      case 'usage': return gb(billed)+' × ¥'+fmt(s.unit,'/GB',4);
      case 'tiered': return gb(Math.min(billed,s.tier))+' × ¥'+fmt(s.first,'',4)+' + '+gb(Math.max(0,billed-s.tier))+' × ¥'+fmt(s.extra,'',4);
      case 'peak': return fmt(r.peakMbps,' Mbps',5)+' × ¥'+fmt(s.peak,'/Mbps',4);
      case 'p95': return r.p95Mbps===null?'至少需 20 个有效区间':fmt(r.p95Mbps,' Mbps',5)+' × ¥'+fmt(s.p95,'/Mbps',4);
    }
  }
  function svg(tag,attrs){
    const item=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [key,value] of Object.entries(attrs))item.setAttribute(key,value);
    return item;
  }
  function gaps(profile){
    const panel=el('details',null,'pr-audit');
    const reasons={invalid_gap:'区间无效',month_boundary:'跨越账月',overlap:'区间重叠',source_mismatch:'来源不同',
      unverified_pair:'原始读数无法配对',invalid_counter:'计数异常',counter_reset_or_wrap:'计数回退',
      invalid_ticks:'缺少有效时间标记',counter_discontinuity:'计数中断',uptime_mismatch:'运行时间不连续'};
    const rejected=Object.entries(profile.recovery_rejections || {});
    const count=rejected.reduce((n,[,v])=>n+v,0);
    panel.append(el('summary','长间隔核对 · 恢复 '+profile.recovered_intervals+' 段 · 未通过 '+count+' 段'));
    if(profile.recovered_intervals){
      panel.append(el('p','两端原始计数连续，设备运行时长与间隔相符，中断标记未变。仅恢复总字节，跨日按时长分摊。以下列出最长的 '+profile.recovery_evidence.length+' 段（北京时间）。'));
      for(const item of profile.recovery_evidence){
        const row=div('pr-gap');
        row.append(el('strong',stamp(item.interval_start)+' → '+stamp(item.sampled_at)),
          el('b',gb(Number(item.bytes)/1e9)+' · '+fmt(item.seconds/3600,' 小时',2)),
          el('small','原始样本 #'+item.source_sample_ids.join(' → #')+' · 运行时间 '+item.uptime_ticks.join(' → ')+
            '（百分之一秒） · 中断标记 '+item.discontinuity_ticks.join(' → ')));
        panel.append(row);
      }
    }
    if(count)panel.append(el('p','未通过的区间保留为缺测。'+rejected.map(([key,n])=>(reasons[key]||'未核实')+' '+n+' 段').join('，')+'。'));
    return panel;
  }
  function composition(data,r,s){
    const box=div('pr-source'),legend=div('pr-legend');
    if(data.scenario){
      const {active,low,high}=data.scenario;
      const schedule=active===100?'全时段 '+fmt(high/1000,' kbps'):
        active+'% 的时间为 '+fmt(high/1000,' kbps')+'，其余时间为 '+fmt(low/1000,' kbps');
      box.append(el('span','模拟场景 · '+schedule+'。按相同分布模拟整月，未写入实测记录。','pr-sim'));
      return box;
    }
    if(!data.profile){
      box.append(el('span','当月汇总不可用，仅按所选样本有效时段的平均用量外推整月。','pr-warning'));
      return box;
    }
    const kind=s.scale===1?'':'原始';
    const pct=seconds=>fmt(100*seconds/r.month.seconds,'%',2);
    const bar=svg('svg',{viewBox:'0 0 100 1',preserveAspectRatio:'none',class:'pr-portion',role:'img'});
    const parts=[['实测',r.observedGB,r.observedSeconds,'real'],['计数恢复',r.recoveredGB,r.recoveredSeconds,'recovered'],
      ['补估',r.estimatedGB,r.missingSeconds,'fill']];
    let offset=0;
    for(const [label,amount,seconds,cls] of parts){
      const width=100*seconds/r.month.seconds;
      if(width)bar.append(svg('rect',{x:offset,y:0,width,height:1,class:'pr-'+cls}));
      offset+=width;
      legend.append(el('span',kind+label+' '+gb(amount)+' · '+pct(seconds),'pr-'+cls));
    }
    bar.setAttribute('aria-label','账月时间分布，'+legend.textContent);
    legend.append(el('span','按账月时长占比','pr-cover'));
    box.append(legend,bar);
    if(data.profile.recovered_intervals || Object.keys(data.profile.recovery_rejections||{}).length)
      box.append(gaps(data.profile));
    return box;
  }
  function rationale(r,s){
    const [id]=r.cheapest;
    const pct=r.peakMbps>0 && r.p95Mbps!==null ? fmt(100*r.p95Mbps/r.peakMbps,'%',1) : null;
    if(r.cheapest.length>1)return '这些方案按当前价格计算出的月费相同。';
    if(id==='usage')return '扣除免费额度后，按量计费 '+gb(Math.max(0,r.volumeGB-s.free))+'。';
    if(id==='tiered')return '按首档与超额单价分段计算，超出首档 '+gb(Math.max(0,r.volumeGB-s.free-s.tier))+'。';
    if(id==='flat')return '月流量达到 '+gb(r.volumeGB)+'，固定月费不随负载增加。';
    if(pct && s.p95>0)return 'P95 为峰值的 '+pct+'。两种带宽方案在 '+fmt(100*s.peak/s.p95,'%',1)+' 时同价。';
    return '按当前带宽单价与月内速率分布计算。';
  }
  function comparison(r,s){
    const main=div('pr-main'),bars=div('pr-bars'),aside=div('pr-aside');
    const valid=r.plans.filter(p=>Number.isFinite(p.cost));
    const max=Math.max(0,...valid.map(p=>p.cost));
    const winners=valid.filter(p=>r.cheapest.includes(p.id)).map(p=>p.name);
    const caption=div('pr-caption');
    caption.append(el('strong','五种套餐任选一种'),el('span','月费（元/月）'));
    bars.append(caption);
    for(const plan of r.plans){
      const available=Number.isFinite(plan.cost),best=r.cheapest.includes(plan.id);
      const line=div('pr-line'+(best?' pr-best':''));
      line.dataset.plan=plan.id;
      const meter=el('progress'),description=div('pr-description');
      meter.max=max||1;meter.value=available?plan.cost:0;
      meter.setAttribute('aria-hidden','true');
      description.append(el('span',plan.name),el('small',basis(plan,r,s)));
      line.append(description,meter,el('strong',available?money(plan.cost):'缺少样本'));
      bars.append(line);
    }
    const headline=el('strong',winners.join('、'),'pr-verdict');
    headline.setAttribute('aria-live','polite');
    const discount=r.forecast-r.minimum;
    aside.append(el('span',(valid.length<5?'可比套餐中':'')+'最低月费'+(winners.length>1?' · 并列':'')),
      el('strong',money(r.minimum),'pr-price'),headline);
    if(discount>0)aside.append(el('span','比按流量每月节省 '+money(discount),'pr-save'));
    aside.append(el('span',rationale(r,s),'pr-why'));
    const budget=div('pr-budget');
    const remaining=s.budget-r.forecast;
    const status=s.budget===0?'未设置月预算':r.exhausted?'预计'+r.exhausted+'用尽预算':'预计月末剩余 '+money(remaining);
    budget.append(el('span','按流量月费 / 月预算'),el('strong',money(r.forecast)+' / '+money(s.budget)),
      el('span',status,'pr-budget-state'));
    aside.append(budget);
    main.append(bars,aside);
    return main;
  }
  function explanation(data,r,s){
    const source=data.data_source==='sample'?'演示样本':'所选样本';
    const pct=data.covered_s/data.duration_s*100;
    const text=source+' '+stamp(data.from)+' – '+stamp(data.to)+'（北京时间） · '+fmt(r.sampleGB,' GB',6)+
      ' · 有效 '+fmt(data.covered_s,' 秒')+' · 样本覆盖 '+fmt(pct,'%',2);
    const notes=div('pr-info');
    if(!data.scenario)notes.append(el('div',text,'pr-sample'));
    if(!data.scenario && r.missingSeconds && (data.covered_s<3600 || pct<80))
      notes.append(el('div','样本较短或覆盖不足，补估误差可能较大。建议选择更有代表性的时段。','pr-warning'));
    const method=data.scenario?'':(r.missingSeconds?
      '按样本有效时段的均速补估 '+fmt(r.missingSeconds/3600,' 小时',2)+'。':'月流量无需外推。')+
      (r.recoveredSeconds?'计数恢复不增加实测覆盖率。':'')+
      (r.observedSeconds<r.month.seconds?'峰值和 P95 使用实测速率，缺少速率的时段沿用样本分布。':'');
    notes.append(el('div',method+'每月免费额度 '+gb(s.free)+'，用于按量和阶梯方案。价格仅供模拟，各套餐独立计费。','pr-note'));
    const row=div('pr-extra');
    row.append(el('span',r.spikeGB===null?'P95 尖峰分析缺少样本':'按速率分布模拟，超 P95 流量 '+fmt(r.spikeGB,' GB',6)+' · 按量增费 '+money(r.spikeCost)));
    if(!data.scenario)row.append(el('span',data.overhead_bytes==null?'样本期全网 SNMP 盘点暂无数据':
      '样本期全网 SNMP 盘点 '+fmt(data.overhead_bytes/1e6,' MB',3)+' · 独立试算 '+money(r.overheadCost)+'，不随倍数变化'));
    notes.append(row);
    return notes;
  }
  function render(container,data){
    const root=el('section',null,'pr-panel'),head=div('pr-head'),control=el('label',null,'pr-scale');
    const slider=el('input'),multiplier=el('b'),results=div('pr-results'),fields=div('pr-fields'),inputs={};
    slider.type='range';slider.min='0.1';slider.max='10';slider.step='0.1';slider.value='1';
    slider.setAttribute('aria-label','流量倍数');
    control.append(el('span','流量倍数'),slider,multiplier);
    const title=div('pr-title');
    const direction={in:'仅入方向',out:'仅出方向',both:'收发合计'}[data.direction]||'收发合计';
    const month=window.NmsPricing.monthBounds(data.to);
    const scope=el('span'),switches=div('pr-switches');
    title.append(el('h3','五种套餐月费对比'),scope);
    head.append(title,control);
    switches.setAttribute('role','group');
    switches.setAttribute('aria-label','选择所选样本或模拟流量场景');
    let selected='';
    for(const [key,spec] of Object.entries({'':{name:data.data_source==='sample'?'样例数据':'实测样本'},...scenarios})){
      const button=el('button',spec.name,'secondary');
      button.type='button';button.dataset.scenario=key;
      button.addEventListener('click',()=>{selected=key;draw();});
      switches.append(button);
    }
    const details=el('details'),reset=el('button','恢复示例价格','secondary');
    reset.type='button';
    for(const [key,name] of Object.entries(labels)){
      const field=el('label',name),input=el('input');
      input.type='number';input.min='0';input.step='any';input.required=true;
      input.name=key;input.value=String(defaults[key]);inputs[key]=input;
      input.addEventListener('input',draw);field.append(input);fields.append(field);
    }
    reset.addEventListener('click',()=>{
      for(const [key,input] of Object.entries(inputs))input.value=String(defaults[key]);
      slider.value='1';draw();
    });
    details.append(el('summary','调整月费、单价、额度与预算'),fields,reset);
    details.className='pr-settings';
    root.append(head,switches,results,details);
    container.replaceChildren(root);
    function draw(){
      const settings={scale:Number(slider.value)},source=scenario(data,selected);
      for(const button of switches.children)button.setAttribute('aria-pressed',String(button.dataset.scenario===selected));
      scope.textContent=month.year+' 年 '+month.month+' 月 · '+month.days+' 天 · '+
        (source.scenario?'模拟 · '+source.scenario.name:data.interface_id+' · '+direction);
      multiplier.textContent=settings.scale.toFixed(1)+'×';
      results.replaceChildren();
      for(const [key,input] of Object.entries(inputs)){
        const value=input.valueAsNumber;
        if(!Number.isFinite(value)||value<0){
          results.append(el('p','请填写有效的非负数值。','pr-note'));return;
        }
        settings[key]=value;
      }
      const r=calculate(source,settings);
      if(r.volumeGB===null || r.forecast===null || !Number.isFinite(r.plans.find(p=>p.id==='tiered').cost)){
        results.append(el('p','无法估算月费，请核对样本和费率。','pr-note'));return;
      }
      const summary=div('pr-summary');
      const scaled=settings.scale!==1;
      summary.append(stat(scaled||source.scenario?'模拟月流量':r.missingSeconds?'预计月流量':r.recoveredSeconds?'核对月流量':'实测月流量',gb(r.volumeGB)),
        stat('月峰值带宽',fmt(r.peakMbps,' Mbps',5)),stat('月时间加权 P95',fmt(r.p95Mbps,' Mbps',5)));
      results.append(summary,composition(source,r,settings),comparison(r,settings),explanation(source,r,settings));
    }
    slider.addEventListener('input',draw);draw();
  }
  window.NmsPricingUI={render};
})();
