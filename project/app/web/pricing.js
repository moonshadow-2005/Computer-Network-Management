// Prices stay in the browser. All rows refer to the same monthly scenario.
(() => {
  'use strict';
  const {defaults,calculate}=window.NmsPricing;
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
      case 'flat': return '每月收取一次';
      case 'usage': return gb(billed)+' × ¥'+fmt(s.unit,'/GB',4);
      case 'tiered': return '前 '+gb(s.tier)+' 每 GB ¥'+fmt(s.first,'',4)+'，超出每 GB ¥'+fmt(s.extra,'',4);
      case 'peak': return fmt(r.peakMbps,' Mbps',5)+' × ¥'+fmt(s.peak,'/Mbps',4);
      case 'p95': return r.p95Mbps===null?'至少需 20 个有效区间':fmt(r.p95Mbps,' Mbps',5)+' × ¥'+fmt(s.p95,'/Mbps',4);
    }
  }
  function composition(data,r,s){
    const box=div('pr-source'),legend=div('pr-legend');
    if(!data.profile){
      box.append(el('span','当月汇总不可用，仅按所选样本有效时段的平均用量外推整月。','pr-warning'));
      return box;
    }
    const portion=el('progress');
    portion.max=r.month.seconds;
    portion.value=r.observedSeconds;
    portion.setAttribute('aria-label','账月实测时间占比');
    const kind=s.scale===1?'':'原始';
    legend.append(el('span',kind+'实测 '+gb(r.observedGB),'pr-real'),
      el('span',r.missingSeconds?kind+'补估 '+gb(r.estimatedGB):'整月已测，无需外推','pr-fill'),
      el('span','月内时间覆盖 '+fmt(100*r.observedSeconds/r.month.seconds,'%',2),'pr-cover'));
    box.append(legend,portion);
    return box;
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
    notes.append(el('div',text,'pr-sample'));
    if(r.missingSeconds && (data.covered_s<3600 || pct<80))
      notes.append(el('div','样本较短或覆盖不足，补估误差可能较大。建议选择更有代表性的时段。','pr-warning'));
    const method=r.missingSeconds?
      '用样本有效时段的平均流量补齐 '+fmt(r.missingSeconds/3600,' 小时',2)+'的缺测与未来时段。带宽按实测速率和缺口对应的样本时长占比计算。':
      '本月时间已全部覆盖，直接使用实测流量和速率。';
    notes.append(el('div',method+'每月免费额度 '+gb(s.free)+'，仅用于按量与阶梯方案。所有价格均为模拟值。','pr-note'));
    const row=div('pr-extra');
    row.append(el('span',r.spikeGB===null?'P95 尖峰分析缺少样本':'整月超过 P95 的流量 '+fmt(r.spikeGB,' GB',6)+' · 按量增费 '+money(r.spikeCost)),
      el('span',data.overhead_bytes==null?'样本期全网 SNMP 盘点暂无数据':'样本期全网 SNMP 盘点 '+fmt(data.overhead_bytes*s.scale/1e6,' MB',3)+' · 独立试算 '+money(r.overheadCost)));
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
    title.append(el('h3','五种套餐月费对比'),el('span',month.year+' 年 '+month.month+' 月 · '+month.days+' 天 · '+data.interface_id+' · '+direction));
    head.append(title,control);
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
    root.append(head,results,details);
    container.replaceChildren(root);
    function draw(){
      const settings={scale:Number(slider.value)};
      multiplier.textContent=settings.scale.toFixed(1)+'×';
      results.replaceChildren();
      for(const [key,input] of Object.entries(inputs)){
        const value=input.valueAsNumber;
        if(!Number.isFinite(value)||value<0){
          results.append(el('p','请填写有效的非负数值。','pr-note'));return;
        }
        settings[key]=value;
      }
      const r=calculate(data,settings);
      if(r.volumeGB===null || r.forecast===null || !Number.isFinite(r.plans.find(p=>p.id==='tiered').cost)){
        results.append(el('p','无法估算月费，请核对样本和费率。','pr-note'));return;
      }
      const summary=div('pr-summary');
      const scaled=settings.scale!==1;
      summary.append(stat(scaled?'模拟月流量':r.missingSeconds?'预计月流量':'实测月流量',gb(r.volumeGB)),
        stat('月峰值带宽',fmt(r.peakMbps,' Mbps',5)),stat('月时间加权 P95',fmt(r.p95Mbps,' Mbps',5)));
      results.append(summary,composition(data,r,settings),comparison(r,settings),explanation(data,r,settings));
    }
    slider.addEventListener('input',draw);draw();
  }
  window.NmsPricingUI={render};
})();
