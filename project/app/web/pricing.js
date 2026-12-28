// Browser-only comparisons. Keep rates and budget out of API requests.
(() => {
  'use strict';
  const defaults={scale:1,free:0,unit:1,flat:50,tier:10,first:1,extra:1.5,peak:10,p95:8,budget:100};
  const labels={free:'免费额度（GB）',unit:'按量单价（元/GB）',flat:'窗口固定费（元）',tier:'首档额度（GB）',
    first:'首档（元/GB）',extra:'超额（元/GB）',peak:'峰值（元/Mbps）',p95:'P95（元/Mbps）',budget:'月预算（元）'};
  function el(tag,text,cls){
    const node=document.createElement(tag);
    if(cls)node.className=cls;
    if(text!=null)node.textContent=text;
    return node;
  }
  const div=cls=>el('div',null,cls);
  const fmt=(x,unit='',places=3)=>Number.isFinite(x)?x.toLocaleString('zh-CN',{maximumFractionDigits:places})+unit:'—';
  const money=x=>!Number.isFinite(x)?'—':x>0&&x<.01?'< ¥0.01':'¥'+x.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
  function render(container,data){
    const root=el('section',null,'pr-panel'),head=div('pr-head'),control=el('label',null,'pr-scale');
    const slider=el('input'),multiplier=el('b'),results=div('pr-results'),fields=div('pr-fields'),inputs={};
    slider.type='range';slider.min='0.1';slider.max='10';slider.step='0.1';slider.value='1';
    slider.setAttribute('aria-label','流量倍数');
    control.append(el('span','流量倍数'),slider,multiplier);
    const title=div('pr-title');
    title.append(el('h3','五种计费方案试算'),el('span',data.interface_id+' · 仅在本机计算，单价可调'));
    head.append(title,control);
    const details=el('details'),reset=el('button','恢复示例价格','secondary');
    reset.type='button';
    for(const [key,name] of Object.entries(labels)){
      const field=el('label',name),input=el('input');
      input.type='number';input.min='0';input.step='any';input.required=true;
      input.value=String(defaults[key]);inputs[key]=input;
      input.addEventListener('input',draw);field.append(input);fields.append(field);
    }
    reset.addEventListener('click',()=>{
      for(const [key,input] of Object.entries(inputs))input.value=String(defaults[key]);
      slider.value='1';draw();
    });
    details.append(el('summary','调整单价、额度与月预算'),fields,reset);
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
      const r=window.NmsPricing.calculate(data,settings);
      const summary=div('pr-summary'),main=div('pr-main'),bars=div('pr-bars'),extra=div('pr-aside');
      const stat=(name,value)=>{
        const cell=div('pr-stat');cell.append(el('span',name),el('strong',value));return cell;
      };
      const pct=data.duration_s>0?100*data.covered_s/data.duration_s:null;
      summary.append(stat('模拟用量',fmt(r.volumeGB,' GB',6)),stat('峰值',fmt(r.peakMbps,' Mbps')),
        stat('时间加权 P95',fmt(r.p95Mbps,' Mbps')),stat('实测覆盖',fmt(pct,'%',2)));
      const valid=r.plans.filter(p=>Number.isFinite(p.cost)),max=Math.max(0,...valid.map(p=>p.cost));
      const winners=valid.filter(p=>r.cheapest.includes(p.id)).map(p=>p.name);
      const verdict=el('strong',winners.length?'可比方案中最低 · '+winners.join('、'):'暂无可比较的费用','pr-verdict');
      verdict.setAttribute('aria-live','polite');bars.append(verdict);
      for(const plan of r.plans){
        const available=Number.isFinite(plan.cost),best=available&&r.cheapest.includes(plan.id);
        const line=div('pr-line'+(best?' pr-best':''));
        const meter=el('progress');meter.max=max||1;meter.value=available?plan.cost:0;
        meter.setAttribute('aria-hidden','true');
        line.append(el('span',plan.name),meter,el('strong',available?money(plan.cost):'缺少样本'));
        bars.append(line);
      }
      extra.append(stat('按量月费预测',money(r.forecast)),
        el('span','月预算 '+money(settings.budget)+' · '+(r.exhausted?'预计'+r.exhausted+'用尽':
          Number.isFinite(r.forecast)?'未预测到用尽时间':'暂无预测')),
        el('p','超过 P95 的流量 '+fmt(r.spikeGB,' GB',6)+'，按量费用 '+money(r.spikeCost)),
        el('p','全网 SNMP 盘点 '+fmt(Number.isFinite(data.overhead_bytes)?data.overhead_bytes*settings.scale/1e6:null,' MB',6)+' · '+money(r.overheadCost)+'（独立统计，不计入本接口）'));
      main.append(bars,extra);
      const note='五项费用按同一窗口比较。月费预测要求有效采样至少 1 小时且覆盖率不低于 80%，按窗口结束所在月的天数及有效时段平均用量估算。P95 按区间时长加权，至少需 20 个有效区间。'
        +(pct<100?'当前窗口存在缺测，预测可能偏差较大。':'')+'试算仅供比较。';
      results.append(summary,main,el('p',note,'pr-note'));
    }
    slider.addEventListener('input',draw);draw();
  }
  window.NmsPricingUI={render};
})();
