// On-demand history, reporting and replay. All labels and user imports are text nodes.
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const day = 86400000, offset = 8*3600000;
  const local = t => new Date(new Date(t).getTime()+offset).toISOString().slice(0,19);
  const time = t => t ? local(t).replace('T',' ') : '—';
  const utc = t => new Date(t+'+08:00').toISOString().slice(0,19)+'Z';
  const now = () => Math.floor(Date.now()/1000)*1000;
  const at = (d,i) => (d.origin+d.step*i)*1000;
  const num = (n,unit='') => Number.isFinite(n) ? Number(n.toFixed(3))+unit : '—';
  const bytes = n => {
    if(n==null)return '—';
    let i=0,v=Number(n);
    while(v>=1000&&i<5){v/=1000;i++;}
    return num(v,' '+['B','KB','MB','GB','TB','PB'][i]);
  };
  const labels={rtt:'往返时延',loss:'丢包率',rate:'双向速率',rx:'入速率',tx:'出速率',util:'利用率',bytes:'接口流量'};
  const isRate=k=>['rx','tx','rate'].includes(k);
  const objectName=r=>[r.label!==r.id&&r.label,r.description,r.id].filter(Boolean).join(' · ');
  const levels={high:'强烈偏离',medium:'明显偏离',low:'轻度偏离'};
  const excess=a=>(a.value-a.baseline)/(a.threshold-a.baseline);
  const matchMetric=(a,key)=>!key||a.metric===key?a:key==='rate'&&a.combined?
    {...a,...a.combined,metric:key,combined:null}:null;
  const slotEnd=(d,i)=>Math.min(at(d,i+1),Date.parse(d.end));
  function show(k,v){
    if(v==null)return '—';
    if(k==='rtt')return num(v,' ms');
    if(k==='loss'||k==='util')return v>0&&v<.001?'<0.001%':num(v,'%');
    return k==='bytes'?bytes(v):formatRate(v);
  }
  const amount=p=>p?.inbound!=null&&p.outbound!=null?BigInt(p.inbound)+BigInt(p.outbound):null;
  const value=(p,k)=>k==='bytes'?amount(p):p?.[k];
  // Total loss supplies no RTT. A measured rate may lack a reference speed.
  // Older APIs expose these counts only in the individual buckets.
  function validCount(p,k,points=[]) {
    const field=k==='rtt'?'replies':k==='util'?'util_count':'good';
    return p[field]??points.reduce((n,b)=>n+(b[field]??0),0);
  }
  const colors=['#5455cf','#008675','#c45d26','#3a81c3','#a04188','#667794','#526c2b'];
  const ranges=new Map(), meters=new Map(), prices=new Map();
  const charts={'#performance/history':'performance-tab-history','#fault/replay':'fault-tab-replay',
    '#accounting/analysis':'accounting-tab-analysis','#operations/health':'operations-tab-health'};
  function el(tag,text='',cls=''){
    const n=document.createElement(tag);if(cls)n.className=cls;n.textContent=text;return n;
  }
  const div=cls=>el('div','',cls);
  const note=t=>el('p',t,'an-note');
  function btn(text,fn,cls='secondary'){
    const b=el('button',text,cls);b.type='button';b.addEventListener('click',fn);return b;
  }
  function field(text,input){
    const label=el('label',text);label.append(input);return label;
  }
  function select(options,chosen){
    const s=el('select');
    for(const [v,t] of options){const o=el('option',t);o.value=v;s.append(o);}
    if(chosen!=null)s.value=chosen;return s;
  }
  function input(type,value){
    const n=el('input');n.type=type;n.value=value;return n;
  }
  function table(headers,rows){
    const holder=div('an-table'),t=el('table'),head=el('thead'),body=el('tbody');
    function line(cells,tag){
      const r=el('tr');
      for(const v of cells){const c=el(tag);if(v instanceof Node)c.append(v);else c.textContent=v??'—';r.append(c);}
      return r;
    }
    head.append(line(headers,'th'));rows.forEach(row=>body.append(line(row,'td')));
    t.append(head,body);holder.append(t);return holder;
  }
  function stats(rows){
    const wrap=div('an-stats');
    for(const [k,v] of rows){const col=div('an-stat');col.append(el('span',k),el('strong',v));wrap.append(col);}
    return wrap;
  }
  async function read(path,query){
    const r=await fetch('/api/v1/'+path+(query?'?'+new URLSearchParams(query):''),{cache:'no-store'});
    if(r.status===503){
      const result=await r.json().catch(()=>null);
      throw Error(result?.error?.message||'历史分析正忙或超时，请稍后再试或缩短时段。');
    }
    if(!r.ok)throw Error(r.status===422?'请核对起止时间，最长 31 天。':'数据暂不可用，请刷新重试。');
    return (await r.json()).data;
  }
  function save(name,content,type='text/markdown'){
    const a=el('a');a.download=name;a.href=URL.createObjectURL(new Blob([content],{type}));
    a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
  }
  function csv(name,rows){
    const quote=v=>{let s=String(v??'');if(/^[=+@\-\t\r]/.test(s))s="'"+s;return '"'+s.replaceAll('"','""')+'"';};
    save(name+'.csv','\uFEFF'+rows.map(r=>r.map(quote).join(',')).join('\r\n'),'text/csv;charset=utf-8');
  }
  function inspect(id){
    $('assistant-dialog')?.close();location.hash='#overview';
    window.NmsTopology.highlight(id.split(':')[0]);$('machine-topology').scrollIntoView({block:'center'});
  }
  function suggest(text){
    if(!$('assistant-dialog').open)$('assistant-open').click();
    $('assistant-scope').value='auto';
    const q=$('assistant-question');q.value=text;q.focus();
  }
  function range(page){
    if(ranges.has(page))return ranges.get(page);
    const prefix=({'#accounting/interfaces':'traffic','#accounting/pairs':'traffic','#accounting':'traffic',
      '#performance/rates':'metric-trend','#performance/latency':'ping-trend','#performance':'ping-trend'})[page];
    if(!prefix||$(prefix+'-manual')?.getAttribute('aria-pressed')==='false')return;
    const a=$(prefix+'-from').value,b=$(prefix+'-to').value;
    if(a&&b&&a<b)return {from:utc(a),to:utc(b)};
  }
  function svg(tag,attrs,text=''){
    const n=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);n.textContent=text;return n;
  }
  function plot(box,d,rows,k,marker){
    const W=740,H=235,L=108,R=718,B=192;
    const x=i=>L+i*(R-L)/Math.max(1,d.slots-1);
    const values=rows.flatMap(s=>s.points.map(p=>value(p,k))).filter(v=>v!=null).map(Number);
    if(!values.length){
      if(rows.length===1&&isRate(k)){
        const strip=div('an-gaps');strip.append(el('span','','empty'));box.append(strip);
        box.append(note(objectName(rows[0])+' · 此时段无有效区间，无法计算均速。已读 '+rows[0].now.n+' 条记录。'));
      }else box.append(note('此时段没有可绘制的有效值。可换指标、调整时间或查看采集覆盖。'));
      return;
    }
    const flags=rows.map(r=>new Map(r.observations.flatMap(a=>{
      const match=matchMetric(a,k);
      return match?[[a.slot,match]]:[];
    })));
    const peaks=isRate(k)?flags.flatMap(f=>[...f.values()].filter(a=>a.basis==='interval')):[];
    const max=Math.max(...values,...peaks.map(a=>a.value))||1;
    const y=v=>B-Number(v)/max*164;
    const graph=svg('svg',{viewBox:'0 0 '+W+' '+H,role:'img','aria-label':labels[k]+'分段趋势'});
    for(let i=0;i<d.slots;i++){
      if(rows.every(r=>value(r.points[i],k)==null)){
        const start=i?(x(i-1)+x(i))/2:L,end=i+1===d.slots?R:(x(i+1)+x(i))/2;
        graph.append(svg('rect',{x:start,y:24,width:end-start,height:B-24,fill:'#e6ebf3'}));
      }
    }
    for(let i=0;i<=4;i++){
      const v=max*i/4;
      graph.append(svg('path',{d:'M'+L+' '+y(v)+'H'+R,stroke:'#dce5ef'}),
        svg('text',{x:L-9,y:y(v)+4,'text-anchor':'end'},show(k,v)));
    }
    for(const i of new Set([0,Math.floor(d.slots/2),d.slots-1])){
      graph.append(svg('text',{x:x(i),y:218,'text-anchor':i===0?'start':i===d.slots-1?'end':'middle'},
        time(at(d,i)).slice(5,19)));
    }
    const legend=div('an-legend');
    rows.forEach((r,j)=>{
      const color=colors[j%colors.length],swatch=el('span','● '+objectName(r));swatch.style.color=color;legend.append(swatch);
      let line='',connected=false;
      const points=[];
      for(const [i,p] of r.points.entries()){
        const v=value(p,k);
        if(v==null){connected=false;continue;}
        line+=(connected&&!p.break_before?'L':'M')+x(i)+' '+y(v);connected=true;
        const flag=flags[j].get(i),spike=flag?.basis==='interval';
        if(spike){
          const top=y(flag.value);
          const mark=svg('path',{d:'M'+x(i)+' '+(top-6)+'l6 10h-12Z',fill:'#b54f0c'});
          mark.append(svg('title',{},objectName(r)+' · '+time(flag.sampled_at)+' · 区间 '+show(k,flag.value)));
          points.push(svg('path',{d:'M'+x(i)+' '+y(v)+'V'+top,stroke:'#b54f0c','stroke-dasharray':'3 3'}),mark);
        }
        const dot=svg('circle',{cx:x(i),cy:y(v),r:flag&&!spike?4.5:2.6,fill:flag&&!spike?'#d46512':color});
        dot.append(svg('title',{},r.id+' · '+time(at(d,i))+' · '+show(k,v)+' · 有效 '+validCount(p,k)+'/'+p.n));
        points.push(dot);
      }
      graph.append(svg('path',{d:line,stroke:color,'stroke-width':2.2,fill:'none'}),...points);
    });
    if(marker!=null)graph.append(svg('path',{d:'M'+x(marker)+' 22V195',stroke:'#d65e28','stroke-width':2,'stroke-dasharray':'5 4'}));
    const cursor=svg('path',{stroke:'#586883','stroke-dasharray':'3 4'}),detail=note('悬停或触摸曲线查看分段值，空白表示没有有效值。');
    graph.append(cursor);
    graph.onpointermove=e=>{
      const px=(e.clientX-graph.getBoundingClientRect().left)/graph.getBoundingClientRect().width*W;
      const i=Math.max(0,Math.min(d.slots-1,Math.round((px-L)/(R-L)*(d.slots-1))));
      cursor.setAttribute('d','M'+x(i)+' 22V195');
      detail.textContent=time(at(d,i))+' 起 · '+rows.map((r,j)=>{
        const peak=flags[j].get(i);
        return r.id+' '+show(k,value(r.points[i],k))+(peak?.basis==='interval'?
          ' · 区间 '+show(k,peak.value)+'（'+time(peak.sampled_at).slice(11)+' 止）':'');
      }).join('  /  ');
    };
    if(peaks.length)legend.append(el('span','▲ 超阈值区间速率','an-spike-key'));
    box.append(legend,graph,detail);
    if(isRate(k))box.append(note('折线按区间终点分段，用有效字节 × 8 ÷ 有效秒数计算均速。灰底表示没有有效区间结束，空白不补零。'));
    if(rows.length===1&&isRate(k)&&rows[0].points.some(p=>p.gap_s!=null)){
      const row=rows[0],bar=div('an-gaps');
      let gaps=0;
      for(const [i,p] of row.points.entries()){
        const span=(slotEnd(d,i)-at(d,i))/1000;
        gaps+=p.gap_s;
        const cell=el('span','',p.gap_s===span?'empty':p.gap_s?'part':'full');
        cell.title=time(at(d,i))+' · 缺测 '+p.gap_s+' / '+span+' 秒';
        bar.append(cell);
      }
      box.append(bar,note('实际时间覆盖 · 绿为完整，黄为部分，灰为缺测。合计缺测 '+gaps.toLocaleString('zh-CN')+' 秒。'));
    }
  }
  function change(v,prev){
    if(v==null||prev==null||!Number(prev))return '—';
    const n=(Number(v)/Number(prev)-1)*100;return (n>0?'+':'')+num(n,'%');
  }
  function chart(box,d,opts={}){
    const control=div('an-tools'),body=div('an-body'),actions=div('an-tools');
    const metric=select(Object.entries(labels),opts.metric||'rtt');
    const filter=select([]);let selected='';
    function populate(){
      const isPing=['rtt','loss'].includes(metric.value);
      const list=isPing?d.pings:d.rates;
      const chosen=list.filter(r=>opts.targets?.some(t=>t===r.id||(!r.device||!t.includes(':'))&&t.split(':')[0]===(r.device||r.id)));
      const options=[['','有效对象对比'],...list.map(r=>[r.id,objectName(r)])];
      if(opts.targets?.length)options.unshift(['*','指定对象 · '+chosen.length]);
      const previous=filter.value;
      filter.replaceChildren(...Array.from(select(options).children));
      filter.value=list.some(r=>r.id===previous)?previous:opts.targets?.length?'*':'';
      draw();
    }
    function draw(){
      const k=metric.value;
      let rows=(['rtt','loss'].includes(k)?d.pings:d.rates).filter(r=>{
        if(filter.value==='*')return opts.targets.some(t=>t===r.id||(!r.device||!t.includes(':'))&&t.split(':')[0]===(r.device||r.id));
        return filter.value?r.id===filter.value:value(r.now,k)!=null;
      });
      rows.sort((a,b)=>Number(value(b.now,k)??-1)-Number(value(a.now,k)??-1));
      selected=rows[0]?.id;
      body.replaceChildren();actions.replaceChildren();
      if(!rows.length){body.append(note('没有符合筛选的观测。可选择具体对象检查有效样本数。'));return;}
      if(k!=='bytes')plot(body,d,rows.slice(0,6),k,opts.marker);
      if(rows.length>6&&k!=='bytes')body.append(note('图中显示均值最高的 6 项，下表列出全部匹配项。'));
      const list=rows.map(r=>{
        const v=value(r.now,k),prev=value(r.previous,k);
        const name=d.source==='live'?btn(objectName(r),()=>inspect(r.id),'an-link'):objectName(r);
        return [name,show(k,v),show(k,prev),change(v,prev),validCount(r.now,k,r.points)+'/'+r.now.n,...(r.device?[num(100*r.now.covered/(Date.parse(d.end)/1000-d.origin),'%')]:[])];
      });
      body.append(table(['对象',labels[k],'上期','环比','有效 / 总数',...(rows[0].device?['速率时间覆盖']:[])],list));
      actions.append(btn('导出分段 CSV',()=>csv('监测分段',[['对象','北京时间','指标','原始值（ms、%、bit/s 或 B）','有效数','记录数','来源'],
        ...rows.flatMap(r=>r.points.map((p,i)=>[r.id,time(at(d,i)),labels[k],value(p,k),validCount(p,k),p.n,d.source]))])));
      if(!opts.large)actions.append(btn('放大查看',()=>{
        const dialog=el('dialog','','analytics an-enlarge'),inner=div('an-chart');
        dialog.append(btn('关闭',()=>dialog.close()),note(period(d)),inner);document.body.append(dialog);
        dialog.onclose=()=>dialog.remove();dialog.showModal();
        chart(inner,d,{...opts,large:true,metric:k,targets:filter.value?rows.map(r=>r.id):[]});
      }));
      if(d.source==='live'&&(selected||opts.highlight)){
        const focus=filter.value&&filter.value!=='*'?selected:opts.highlight||selected;
        actions.append(btn('拓扑定位 '+focus,()=>inspect(focus)));
      }
    }
    metric.onchange=populate;
    filter.onchange=draw;
    control.append(field('指标',metric),field('对象',filter));box.append(control,body,actions);populate();
  }
  const period=d=>(d.source==='live'?'实网':'构造样例')+' · 北京时间 '+time(d.start)+' 至 '+time(d.end);
  function evidence(d,r,a){
    const dialog=el('dialog','','analytics an-enlarge an-evidence'),body=div('an-body');
    const k=a.metric,raw=a.basis==='interval',unit=raw?'区间':'分段';
    const score=excess(a);
    const heading=labels[k]+' · '+objectName(r);
    dialog.setAttribute('aria-label',heading);
    const header=div('an-evidence-head');
    header.append(el('h3',heading),btn('关闭',()=>dialog.close()));
    dialog.append(header,note((d.source==='live'?'实网':'构造样例')+' · 北京时间 '+
      time(raw?a.interval_start:at(d,a.slot))+' 至 '+time(raw?a.sampled_at:slotEnd(d,a.slot))),
      stats([['基线中位数',show(k,a.baseline)],['阈值',show(k,a.threshold)],[unit+'观测',show(k,a.value)],
        ['超过基线的幅度',num(score,' 倍阈值增量')]]));
    const explain=div('an-reason');
    explain.append(el('strong',levels[a.severity]||'偏离基线'),
      note('此前 '+(a.history_count||'8–24')+' 个有效'+unit+'的中位数为基线。阈值增量取基线的 50%、'+
        (raw?'绝对偏差中位数的 6 倍、2 kbps':'绝对偏差中位数的 4 倍、'+({util:'10 个百分点',loss:'5 个百分点',rtt:'2 ms'}[k]||'最低增量'))+
        ' 中的最大值。偏离幅度达到增量的 2 倍、4 倍时分别标记明显、强烈。'));
    if(raw){
      const seconds=(Date.parse(a.sampled_at)-Date.parse(a.interval_start))/1000;
      const delta=k==='rx'?a.inbound:k==='tx'?a.outbound:amount(a);
      explain.append(note('指标 #'+a.metric_id+' · '+delta+' B × 8 ÷ '+seconds+' s = '+num(a.value,' bit/s')+
        '。同一分段的加权均速为 '+show(k,value(r.points[a.slot],k))+'。'));
      if(a.combined)explain.append(note('同一区间的双向速率 '+show('rate',a.combined.value)+
        ' 也超过阈值 '+show('rate',a.combined.threshold)+'，合并展示。'));
    }
    explain.append(note('连续 '+a.consecutive+' 个'+unit+'偏离。仅用于历史复查，无法据此判断原因或确认故障。'));
    dialog.append(explain,body);
    document.body.append(dialog);
    dialog.onclose=()=>dialog.remove();
    plot(body,d,[r],k,a.slot);
    dialog.showModal();
  }
  function observations(box,d,targets){
    const rows=[...d.pings,...d.rates].flatMap(r=>r.observations.map(a=>({a,r})));
    const section=el('section','','an-observations'),heading=el('h3','偏离历史基线');
    section.append(heading,note('入、出和双向速率逐区间比较，橙色三角标出偏离峰值。各方向每段保留最高偏离速率，同一区间的双向重复项合并。时延、丢包和利用率按完整有效分段比较。缺测中断连续计数。'));
    if(!rows.length){section.append(note('没有发现满足条件的偏离。少于 8 个历史有效值时无法建立基线。'));box.append(section);return;}
    const objects=new Map([...d.pings,...d.rates].map(r=>[r.id,objectName(r)]));
    const focus=targets?.length===1?targets[0]:'';
    if(focus&&!objects.has(focus))objects.set(focus,focus);
    const target=select([['','全部对象'],...objects],focus);
    const metric=select([['','全部指标'],...Object.entries(labels).filter(([k])=>k!=='bytes')],'');
    const control=div('an-tools'),body=div('an-body');
    control.append(field('偏离对象',target),field('偏离指标',metric));
    const detail=el('span','','an-note');detail.setAttribute('aria-live','polite');control.append(detail);
    const pageSize=12;
    function draw(offset=0){
      const items=rows.filter(({r})=>!target.value||target.value===r.id)
        .map(({a,r})=>({a:matchMetric(a,metric.value),r})).filter(item=>item.a)
        .sort((x,y)=>excess(y.a)-excess(x.a)||y.a.consecutive-x.a.consecutive||y.a.slot-x.a.slot);
      detail.textContent='按偏离幅度排序 · 共 '+items.length+' 项';
      const cards=div('an-deviations');
      for(const {a,r} of items.slice(offset,offset+pageSize)){
        const raw=a.basis==='interval';
        const card=div('an-deviation'),title=div('an-evidence-head'),text=div('an-severity '+a.severity);
        text.textContent=levels[a.severity]||'偏离基线';
        title.append(text,el('b',labels[a.metric]));
        const reading=div('an-reading');
        reading.append(el('strong',show(a.metric,a.value)),el('span','阈值 '+show(a.metric,a.threshold)));
        const action=btn('查看依据',()=>evidence(d,r,a),'an-link');
        action.setAttribute('aria-label',objectName(r)+' '+labels[a.metric]+' 查看依据');
        const foot=div('an-evidence-head');
        foot.append(el('span','基线 '+show(a.metric,a.baseline)),action);
        card.append(title,el('strong',objectName(r)),note(time(raw?a.sampled_at:at(d,a.slot))+
          (raw?' 止':' 起')+' · 连续 '+a.consecutive+(raw?' 区间':' 段')+(a.consecutive>=3?' · 持续偏离':'')),reading,foot);
        cards.append(card);
      }
      body.replaceChildren(items.length?cards:note('所选对象与指标没有偏离记录。'));
      if(items.length>pageSize){
        const page=div('an-tools');
        const back=btn('上一页',()=>draw(offset-pageSize)),forward=btn('下一页',()=>draw(offset+pageSize));
        back.disabled=!offset;forward.disabled=offset+pageSize>=items.length;
        page.append(back,el('span',(offset/pageSize+1)+' / '+Math.ceil(items.length/pageSize)),forward);
        body.append(page);
      }
    }
    target.onchange=metric.onchange=()=>draw();
    section.append(control,body);draw();
    box.append(section);
    const jump=btn('查看 '+rows.length+' 项历史偏离 ↓',()=>section.scrollIntoView({block:'start'}),'an-link');
    box.querySelector('.an-stats')?.after(jump);
  }
  function ranking(box,d){
    const group=select([['id','接口'],['device','设备登记'],['network','子网']]);
    const price=input('number','');price.min=0;price.step='any';price.placeholder='填写单价';
    const toolbar=div('an-tools'),body=div('an-body');
    toolbar.append(field('按什么汇总',group),field('模拟单价（元 / GB）',price));box.append(toolbar,body);
    function draw(){
      const by=new Map();
      for(const r of d.rates){
        const key=group.value==='network'?(r.networks.length===1?r.networks[0]:'归属不明确'):r[group.value];
        if(!by.has(key))by.set(key,{key,rx:0n,tx:0n,old:0n,good:0,n:0,missing:false});
        const g=by.get(key);g.good+=r.now.good;g.n+=r.now.n;
        if(r.now.good){g.rx+=BigInt(r.now.inbound);g.tx+=BigInt(r.now.outbound);}
        if(amount(r.previous)==null||!r.now.good)g.missing=true;else g.old+=amount(r.previous);
      }
      const list=[...by.values()].filter(g=>g.good).sort((a,b)=>Number(b.rx+b.tx-a.rx-a.tx));
      const total=list.reduce((n,r)=>n+r.rx+r.tx,0n);
      const cost=v=>window.NmsAccounting.estimate(v,price.value);
      body.replaceChildren(stats([['有效分组',list.length+' / '+by.size],['接口收发合计',list.length?bytes(total):'—'],['模拟费用',list.length?cost(total):'—']]),
        note('全网业务总量未知。同一传输可能经过多个接口。子网按窗口结束前最近的地址发现归类，多归属单列。只计窗口内完整有效区间，缺测会影响环比。'));
      if(!list.length){body.append(note('当前时段没有有效接口增量。'));return;}
      body.append(table(['排名 / 对象','入方向','出方向','收发合计','占比','环比','有效 / 总数','模拟费用'],list.map((r,i)=>{
        const sum=r.rx+r.tx;
        const pct=total?Number(sum)*100/Number(total):null;
        const totalCell=div('an-bar'),bar=el('progress');bar.max=100;bar.value=pct||0;
        totalCell.append(el('strong',bytes(sum)),bar);
        return [(i+1)+' · '+r.key,bytes(r.rx),bytes(r.tx),totalCell,num(pct,'%'),change(sum,r.missing?null:r.old),r.good+'/'+r.n,cost(sum)];
      })),btn('导出排行 CSV',()=>csv('接口排行',[['分组','入字节','出字节','上期合计','有效数','总数','模拟费用'],
        ...list.map(r=>[r.key,r.rx,r.tx,r.missing?null:r.old,r.good,r.n,cost(r.rx+r.tx)])])));
    }
    group.onchange=draw;price.oninput=draw;draw();flowImport(box,d);
  }
  function flowImport(box,d){
    const links=div('an-tools');
    links.append(btn('按本期生成模拟账单',()=>window.NmsAccounting.open('bills',d)),
      btn('本地分析 NetFlow / IPFIX 文件',()=>window.NmsAccounting.open('matrix',d,'file')));
    box.append(links);
  }
  function timeline(box,d,eventId,exercise){
    const target=d.events.find(e=>e.event_id===eventId);
    const first=d.replay?.markers.find(m=>exercise?m.kind==='exercise'&&m.status==='gap':m.kind==='event'||m.kind==='exercise');
    const start=target?Math.max(0,Math.floor((Date.parse(target.first_seen)/1000-d.origin)/d.step)):first?.slot??d.slots-1;
    playback(box,d,start,'event-map');
    const filter=$('fault-device').value;
    const events=d.events.filter(e=>eventId?e.event_id===eventId:!filter||e.device_id===filter);
    if(!events.length){box.append(note('此时段和设备筛选下没有连续丢包或接口关闭事件。'));return;}
    const choices=select(events.map(e=>[e.event_id,'#'+e.event_id+' · '+(e.interface_id||e.device_id)+' · '+time(e.first_seen)]));
    const content=div('an-body');box.append(field('事件',choices),content);
    let generation=0;
    async function showEvent(){
      const count=++generation,e=events[choices.selectedIndex],t=Date.parse(e.first_seen);
      const duration=d.source==='sample'?30000:1800000;
      const query={from:new Date(t-duration).toISOString().slice(0,19)+'Z',to:new Date(t+duration).toISOString().slice(0,19)+'Z',source:d.source};
      content.replaceChildren(stats([['首次记录',time(e.first_seen)],['确认知悉',time(e.acknowledged_at)],['恢复',time(e.recovered_at)]]));
      const link=el('a','查看事件 #'+e.event_id+' 的原始证据 ↗');link.href='/events/'+e.event_id;
      content.append(link,note('橙色竖线为首次记录。历史事件包括待复核记录，是否为当前故障请看当前故障页。'));
      try{
        const near=d.start===query.from&&d.end===query.to?d:await read('analysis',query);if(count!==generation||!content.isConnected)return;

        const mark=Math.floor(duration/1000/near.step);
        content.append(note(period(near)));
        chart(content,near,{marker:mark,targets:[e.interface_id||e.device_id],metric:e.interface_id?'rate':'loss'});
        const cfg=near.configs.find(c=>c.device===e.device_id);
        content.append(el('h3','附近的配置变化'));
        if(!cfg?.diffs.length)content.append(note('未找到可比较的同设备快照变化，无法据此排除配置问题。'));
        for(const delta of cfg?.diffs||[]){
          const row=el('details');row.append(el('summary',time(delta.at)+' · 快照 #'+delta.before+' → #'+delta.after+(delta.incomplete.length?' · 部分缺测':'')));
          row.ontoggle=async()=>{
            if(!row.open||row.childElementCount>1)return;
            try{
              const result=await read('config-diff',{before_id:delta.before,after_id:delta.after});
              row.append(table(['对象','变化前','变化后'],result.changes.slice(0,50).map(c=>[c.kind+' '+c.id,JSON.stringify(c.before),JSON.stringify(c.after)])));
            }catch{row.append(note('快照读取失败。'));}
          };content.append(row);
        }
        if(cfg?.truncated)content.append(note('仅核对前 20 份快照。'));
        content.append(btn('让助手复盘事件',()=>suggest('复盘 '+(e.interface_id||e.device_id)+' 事件 #'+e.event_id+'，北京时间 '+time(query.from)+' 至 '+time(query.to)+'，结合曲线和配置变化区分事实与可能原因。')));
        if(d.source==='live'&&!eventId)content.append(btn('定位到事件前后 30 分钟',()=>openEvent({...e,data_source:d.source})));
      }catch{content.append(note('未能读取事件前后数据，可重新选择。'));}
    }
    choices.onchange=showEvent;showEvent();
  }
  const signalLabels={snmp_uptime_reset:'代理运行时间回退',snmp_unreachable:'SNMP 持续失联',service_closed:'关键服务中断',
    address_conflict:'地址冲突',route_change:'路由变化',sustained_latency:'持续高延迟',sustained_jitter:'持续抖动'};
  const stages={risk_created:'独立风险',risk_resolved:'风险解除',risk_acknowledged:'风险知悉',loss:'首次异常',event:'记录事件',confirmed:'核实失联',ack:'确认知悉',recovery:'观测恢复',
    config:'配置快照变化',gap:'采样心跳恢复',collector:'采集线程处置',exercise:'R1 → R6 测速演练'};
  const states={starting:'建立接收端',baseline:'初测成功',retrying:'再次传输',gap:'未建立传输',restoring:'重建接收端',
    restored:'重建后复测通过',detected:'发现异常',preview:'预览',applying:'执行中',verifying:'复测中',succeeded:'复测通过',
    cancelled:'已取消',expired:'已过期',superseded:'对象已变化',inconclusive:'证据不足',interrupted:'中断',failed:'失败',
    rolling_back:'回滚中',rolled_back:'已回滚',rollback_failed:'回滚失败'};
  function describeMark(m){
    return (m.kind==='exercise'?'':(m.device||'')+' ')+(stages[m.kind]||'记录')+
      (m.number?' #'+m.number:'')+(m.kind==='gap'?' · 间隔 '+m.status+' 秒':(states[m.status]||signalLabels[m.status])?' · '+(states[m.status]||signalLabels[m.status]):'');
  }
  function openExercise(job){
    const a=Date.parse(job.history[0].at),b=Date.parse(job.history.at(-1).at);
    if(!Number.isFinite(a+b))return;
    next={query:{from:utc(local(a-300000)),to:utc(local(b+300000)),source:'live'},exercise:true};
    if(location.hash==='#fault/replay')navigate();else location.hash='#fault/replay';
  }
  function openRate(interfaceId,source){
    const sample=source==='sample';
    const to=sample?Date.parse('2026-10-13T09:00:45Z'):now();
    next={metric:'rate',targets:[interfaceId],query:{source:sample?'sample':'live',
      from:utc(local(to-(sample?60000:day))),to:utc(local(to))}};
    if(location.hash==='#performance/history')navigate();else location.hash='#performance/history';
  }
  function openEvent(event){
    const start=Date.parse(event.first_seen),sample=event.data_source==='sample';
    if(!Number.isFinite(start))return;
    const radius=sample?30000:1800000;
    next={query:{from:utc(local(start-radius)),to:utc(local(start+radius)),source:sample?'sample':'live'},event:event.event_id};
    if(location.hash==='#fault/replay')navigate();else location.hash='#fault/replay';
  }
  function playback(box,d,start,id){
    const track=d.replay;
    if(!track){box.append(note('此版本没有分段拓扑证据，请检查服务端版本。'));return;}
    if(!track.nodes.length){box.append(note('所选来源没有登记对象，构造样例可在本机 demo 模式查看。'));return;}
    const root=div('an-replay'),bar=div('an-tools rewind-tools'),map=div('machine-diagram'),label=el('strong');
    map.id=id;
    const slider=input('range','0'),speed=select([[1600,'0.5 ×'],[800,'1 ×'],[400,'2 ×'],[200,'4 ×']],800);
    slider.min=0;slider.max=d.slots-1;slider.value=start;slider.setAttribute('aria-label','历史时间分段');
    speed.setAttribute('aria-label','播放速度');
    const summary=div('rewind-summary'),caption=div('rewind-caption'),rail=div('rewind-rail'),ticks=div('rewind-ticks');
    const play=btn('播放',()=>timer?stop():begin(),'an-primary');
    const back=btn('上一段',()=>seek(+slider.value-1)),forward=btn('下一段',()=>seek(+slider.value+1));
    const marks=track.markers;
    const jump=select([['','定位关键时刻'],...marks.map((m,k)=>[String(k),time(m.at).slice(5)+' · '+describeMark(m)])]);
    jump.setAttribute('aria-label','定位关键时刻');jump.disabled=!marks.length;
    jump.onchange=()=>{if(jump.value!=='')seek(marks[+jump.value].slot);};
    let timer;
    function stop(){clearInterval(timer);timer=null;play.textContent='播放';}
    function seek(index){stop();slider.value=Math.min(Math.max(index,0),d.slots-1);draw();}
    function begin(){
      stop();
      if(+slider.value===d.slots-1)slider.value=0;
      draw();play.textContent='暂停';
      timer=setInterval(()=>{
        if(!root.isConnected||root.closest('[hidden]')||document.hidden||+slider.value===d.slots-1){stop();return;}
        slider.value=+slider.value+1;draw();
      },+speed.value);
    }
    speed.onchange=()=>{if(timer)begin();};
    const cells=track.frames.map((f,i)=>{
      const m=marks.filter(x=>x.slot===i);
      const type=m.some(v=>v.kind==='recovery'||v.status==='restored')?'recovery':m.length?'mark':f.lost.length?'loss':'';
      const tick=el('span','',type);ticks.append(tick);return tick;
    });
    function draw(){
      const i=+slider.value,frame=track.frames[i],current=marks.filter(m=>m.slot===i);
      label.textContent=time(at(d,i))+' 至 '+time(frame.stop).slice(time(at(d,i)).slice(0,10)===time(frame.stop).slice(0,10)?11:0)+' · '+(i+1)+' / '+d.slots;
      slider.setAttribute('aria-valuetext',label.textContent);
      back.disabled=!i;forward.disabled=i===d.slots-1;
      cells.forEach((cell,n)=>cell.classList.toggle('now',n===i));
      if(marks[+jump.value]?.slot!==i||jump.value==='')jump.value=current.length?String(marks.indexOf(current[0])):'';
      const valid=d.pings.filter(p=>p.points[i].good).length;
      const loss=frame.lost.join('、'),candidates=frame.diagnosis?.candidates||[];
      const missing=frame.missing.length;
      summary.replaceChildren(el('b',valid+' / '+d.pings.length+' 个登记对象有有效 Ping'),
        el('span',d.source==='sample'?'构造样例 · 示意连接':missing?missing+' 台缺少完整地址表':'分段末地址表齐全'));
      if(loss)summary.append(el('strong',loss+' 本段全丢包','rewind-loss'));
      for(const c of candidates)summary.append(el('span',c.node+' 是 '+c.affected.join('、')+' 的共同路径候选，需核对实际路由。'));
      for(const c of frame.diagnosis?.conflicts||[])summary.append(el('span',c.responding.join('、')+' 仍响应，削弱 '+c.node+' 整体中断的推断。'));
      if(frame.diagnosis?.kind==='observer')summary.append(el('span','先检查观测端及其出口。'));
      if(missing)summary.title='缺少地址表 · '+frame.missing.join('、');else summary.title='';
      caption.replaceChildren();
      const batches=new Map();
      for(const m of current){
        const key=m.at+' '+m.kind+' '+m.status;
        if(!batches.has(key))batches.set(key,[]);
        batches.get(key).push(m);
      }
      for(const batch of batches.values()){
        const m=batch[0],label=batch.length===1?describeMark(m):stages[m.kind]+' · '+batch.map(x=>'#'+x.number).join('、');
        const tag=el('span',time(m.at).slice(11)+'  '+label,m.kind);
        tag.title=batch.map(describeMark).join(' / ');caption.append(tag);
      }
      if(!current.length)caption.append(el('span','本段无关键记录'));
      if(!window.NmsTopology.replay(id,d,i))map.replaceChildren(note('拓扑证据不可用。'));
    }
    slider.oninput=()=>seek(+slider.value);
    bar.append(play,back,forward,speed,jump);
    if(id==='history-map')bar.append(btn('关闭回放',()=>{stop();root.remove();}));
    const header=div('rewind-heading');
    header.append(el('h3','拓扑回放 · 每段 '+d.step+' 秒'),label);
    rail.append(ticks,slider);
    root.append(header,bar,rail,caption,summary,map);
    root.append(note('绿色节点表示测得无丢包，橙色表示测得丢包，灰色表示缺测或证据不全。绿线有接口速率，灰线缺少速率。'+
      (d.source==='sample'?'样例只展示教学关系。':'按每段结束前 180 秒内最新完整地址表连线，DEV 使用登记子网。线条变化也可能源于缺测。')+
      ' 回放不改变告警状态。'));
    if(track.truncated)root.append(note('部分时间点已截断，请缩短时段。'));
    const review=btn('让助手复盘这一段',()=>{
      stop();
      const i=+slider.value;
      const prompt='复盘'+(d.source==='sample'?'构造样例':'全网')+'所选分段，北京时间 '+time(at(d,i))+' 至 '+time(track.frames[i].stop)+'，结合故障、配置变化和处置记录说明可能原因与反证。';
      suggest(prompt);
    });
    root.append(review);
    box.append(root);draw();
  }
  function report(box,d){
    const controls=div('an-tools');
    const lines=['# 第 2 组 · 网络运行报告','',period(d),'','对照期从 '+time(d.prior)+' 开始，至本期开始。','',
      '## 性能与流量','','| 对象 | 有效数 / 记录数 | RTT 有效数 | RTT 均值 | 丢包 | 接口收发 | 上期收发 | 偏离项 |','|---|---|---|---|---|---|---|---|',
      ...[...d.pings,...d.rates].map(r=>'| '+[r.id,r.now.good+' / '+r.now.n,r.device?'—':validCount(r.now,'rtt',r.points),show('rtt',r.now.rtt),show('loss',r.now.loss),
        bytes(amount(r.now)),bytes(amount(r.previous)),r.observations.length].join(' | ')+' |'),
      '','## 事件与配置','',...d.events.map(e=>'- #'+e.event_id+' '+(e.interface_id||e.device_id)+' · '+time(e.first_seen)+' · 知悉 '+time(e.acknowledged_at)+' · 恢复 '+time(e.recovered_at)),
      ...d.configs.flatMap(c=>c.diffs.map(v=>'- '+c.device+' · '+time(v.at)+' · 快照 #'+v.before+' → #'+v.after+' · '+JSON.stringify(v.counts))),
      '',d.truncated||d.configs.some(c=>c.truncated)?'部分记录因数量限制截断。':'',
      '“—”表示无可用数据或不适用。偏离仅作观察，历史事件不代表当前故障。接口收发可能重复计量，无法推算全网业务总量。'];
    controls.append(btn('导出 Markdown 报告',()=>save('网管报告-'+d.source+'-'+time(d.start).slice(0,10)+'.md',lines.join('\n'))),
      ...(!box.classList.contains('an-inline')?[btn('打印 / 另存 PDF',()=>window.print())]:[]));
    box.append(controls);
  }
  function historyPage(hash,root,initial){
    const billing=hash==='#accounting/analysis',replay=hash==='#fault/replay';
    const control=div('an-tools'),out=div('an-body'),start=input('datetime-local',''),end=input('datetime-local','');
    start.step=end.step=1;
    const quick=select([['24','近 24 小时'],['168','近 7 天'],['720','近 30 天'],['today','今天'],['week','本周'],['month','本月'],['1','近 1 小时'],['custom','自选时段'],['sample','构造样例']]);
    const source=select([['live','实网'],['sample','构造样例']]);
    let selected=initial;
    const run=btn('分析',load,'an-primary');
    const title=billing?'流量排行与模拟计费':replay?'故障回放 · 拓扑与事件':'历史分析';
    root.replaceChildren(el('h3',title),control,out);
    control.append(field('时间范围',quick),field('来源',source),field('开始 · 北京时间',start),field('结束 · 北京时间',end),run);
    let generation=0;
    function preset(){
      const t=now(),today=Math.floor((t+offset)/day)*day-offset;
      let a=t-Number(quick.value)*3600000,b=t;
      if(quick.value==='custom')return;
      if(quick.value==='today')a=today;
      if(quick.value==='week')a=today-((new Date(today+offset).getUTCDay()+6)%7)*day;
      if(quick.value==='month')a=Date.parse(local(t).slice(0,7)+'-01T00:00:00+08:00');
      if(quick.value==='sample'){a=Date.parse('2026-10-13T08:59:45Z');b=a+60000;}
      source.value=quick.value==='sample'?'sample':'live';start.value=local(a);end.value=local(b);load();
    }
    async function load(){
      const token=++generation;
      ranges.delete(hash);
      if(!start.value||!end.value||start.value>=end.value){out.replaceChildren(note('开始时间须早于结束时间。'));return;}
      const query={from:utc(start.value),to:utc(end.value),source:source.value};
      out.replaceChildren(note('正在读取本期与上期记录…'));run.disabled=true;
      try{
        const d=await read('analysis',replay?{...query,replay:true}:query);if(token!==generation||!out.isConnected)return;
        ranges.set(hash,query);
        out.replaceChildren(note(period(d)+' · 每段 '+d.step+' 秒 · 对照期从 '+time(d.prior)+' 开始'));
        if(d.truncated)out.append(note('数据较多，部分对象或事件已截断。'));
        if(billing)ranking(out,d);
        else if(replay){timeline(out,d,selected?.event,selected?.exercise);selected=null;}
        else{
          const valid=d.pings.filter(r=>r.now.good).length;
          out.append(stats([['有 Ping 数据',valid+' / '+d.pings.length],['有接口速率',d.rates.filter(r=>r.now.good).length+' / '+d.rates.length],
            ['关联事件',d.events.length],['配置变化',d.configs.reduce((n,c)=>n+c.diffs.length,0)]]));
          chart(out,d,initial||{});observations(out,d,initial?.targets);
        }
        report(out,d);
      }catch(e){if(token===generation)out.replaceChildren(note(e.message));}
      finally{if(token===generation)run.disabled=false;}
    }
    quick.onchange=preset;
    start.oninput=end.oninput=source.onchange=()=>{quick.value='custom';};
    if(initial){quick.value='custom';source.value=initial.query.source;start.value=local(initial.query.from);end.value=local(initial.query.to);load();}
    else {if(replay)quick.value='1';preset();}
  }
  function usage(data,reply){
    if(!data?.usage)return;
    const u=data.usage,id=data.model;
    const m=meters.get(id)||{calls:0,input:0,output:0,missing:0,cached:0};
    for(const k of Object.keys(m))m[k]+=u[k];
    meters.set(id,m);
    if(reply)reply.append(note('本轮 '+u.calls+' 次调用 · '+(u.missing===u.calls?'未返回用量':
      '已知输入 '+u.input+'（缓存 '+u.cached+'）· 输出 '+u.output+' tokens'+(u.missing?' · 部分缺失':''))));
    if(location.hash==='#operations/health'&&$('an-costs'))costs($('an-costs'));
  }
  function costs(box){
    box.replaceChildren(el('h3','模型用量与费用'),note('仅本页打开后的成功请求，包含连接测试和规划。单价按每百万 tokens 填写，单位为美元。缺失用量不作零费用处理，刷新后清空，以供应商账单为准。'));
    if(!meters.size){box.append(note('本页尚无模型调用记录。'));return;}
    const rows=[];
    for(const [model,m] of meters){
      const price=prices.get(model)||['','',''];prices.set(model,price);
      const c=el('strong');
      function update(){
        const [a,b,f]=price.map(Number);
        c.textContent=price.every(x=>x!==''&&Number.isFinite(+x)&&+x>=0)&&m.missing<m.calls?
          '$'+(((m.input-m.cached)*a+m.cached*b+m.output*f)/1e6).toFixed(6)+(m.missing?'（部分）':''):'未估算';
      }
      const fields=price.map((v,i)=>{
        const p=input('number',v);p.step='any';p.min=0;p.placeholder='单价';p.setAttribute('aria-label',model+['输入单价','缓存输入单价','输出单价'][i]);
        p.oninput=()=>{price[i]=p.value;update();};return p;
      });
      update();rows.push([model,m.calls,m.missing,m.input,m.cached,m.output,...fields,c]);
    }
    box.append(table(['模型','调用','未报用量','输入','其中缓存','输出','输入单价','缓存单价','输出单价','估算'],rows));
  }
  async function health(root){
    const content=div('an-body'),meter=div('an-body');meter.id='an-costs';
    root.replaceChildren(el('h3','系统健康'),btn('刷新状态',()=>health(root)),content,meter);
    costs(meter);content.append(note('读取运行状态…'));
    const t=performance.now();
    const [base,monitor,sensors]=await Promise.allSettled([read('health').then(data=>({...data,ms:Math.round(performance.now()-t)})),read('monitoring'),read('security/scan-status')]);
    const h=base.value,m=monitor.value;
    content.replaceChildren(stats([['服务版本',h?h.version+' · '+(h.live_enabled?'实网':'离线'):'不可用'],
      ['健康接口往返',num(h?.ms,' ms')],['数据库逻辑大小',bytes(m?.database_bytes)],
      ['被动监听心跳',sensors.value?.items?.map(i=>i.stale?'已过期':i.effective_state).join('、')||(sensors.value?'未接入':'读取失败')]]));
    if(!m){content.append(note('采集统计读取失败。'));return;}
    if(m.storage){
      const s=m.storage;
      const title={low:'备份空间偏低',ok:'备份空间充足',unknown:'存储信息不完整'}[s.state]||'空间待核对';
      content.append(stats([['所在分区可用',bytes(s.free_bytes)],['预写日志 WAL',bytes(s.wal_bytes)],
        ['库内可复用',bytes(s.reusable_bytes)],['建议预留',bytes(s.reserve_bytes)]]));
      const info=note(title+'。按一份升级备份、一份回退副本及当前 WAL 估算。'+
        (s.state==='low'?'升级前请先核对空间，归档并验证旧备份。':'')+'保留采集历史，系统不会自动清理。');
      if(s.state==='low')info.classList.add('pulse-tip','caution');
      content.append(info);
    }
    const replied=m.devices.filter(r=>r.status==='有响应').length;
    content.append(stats([['完成轮次成功率',m.runs?num(100*m.successes/m.runs,'%'):'—'],['平均耗时',num(m.mean_seconds,' 秒')],
      ['近期有响应',replied+' / '+m.devices.length],['最近完成',time(m.last_finished)]]),
      note('最近 '+m.runs+' 个已结束轮次，成功 '+m.successes+'，部分完成 '+(m.states.partial||0)+'，失败 '+(m.states.failed||0)+'。覆盖按管理登记计，未响应不等于机器损坏。'),
      table(['登记对象','最新 Ping · 北京时间','观测状态'],m.devices.map(r=>[r.device,time(r.last),r.status])));
  }
  let next=null;
  async function inline(reply,options){
    if(!Object.hasOwn(charts,options.href))return;
    const box=div('analytics an-inline');box.append(note('正在载入分段…'));reply.append(box);
    try{
      const d=await read('analysis',options.query);
      box.replaceChildren(note(period(d)));chart(box,d,options);
      report(box,d);
      const actions=div('an-tools');
      actions.append(btn('带时段打开详情',()=>{
        $('assistant-dialog').close();next=options;
        if(location.hash===options.href)navigate();else location.hash=options.href;
      }));
      if(options.diagnose)actions.append(btn('准备受控测速',()=>suggest('帮我发起一次主动流量查询')));
      box.append(actions);
    }catch{box.replaceChildren(note('图表暂时不可用，请在历史分析页重试。'));}
  }
  function navigate(){
    const hash=location.hash;if(!Object.hasOwn(charts,hash))return;
    const root=$(charts[hash]);
    if(hash==='#operations/health')health(root);
    else if(!root.children.length||next)historyPage(hash,root,next);
    next=null;
  }
  window.NmsAnalytics={range,usage,inline,suggest,openEvent,openRate,openExercise,signalLabels,ui:{
    btn,field,select,input,el,div,stats,table,note,csv,save,local,time,utc,now,bytes,day,offset
  }};
  window.addEventListener('hashchange',navigate);
  $('fault-device').addEventListener('change',()=>{
    if(location.hash==='#fault/replay')$('fault-tab-replay').querySelector('button.an-primary')?.click();
  });
  const playbackBox=$('map-playback'),loadMap=$('map-rewind');
  loadMap.addEventListener('click',async()=>{
    if(playbackBox.children.length){playbackBox.replaceChildren();return;}
    loadMap.disabled=true;const t=now();
    playbackBox.append(note('正在读取历史分段…'));
    try{
      const d=await read('analysis',{from:utc(local(t-3600000)),to:utc(local(t)),replay:true});
      playbackBox.replaceChildren();playback(playbackBox,d,d.slots-1,'history-map');
    }catch{playbackBox.replaceChildren(note('回放数据暂不可用。'),btn('关闭',()=>playbackBox.replaceChildren()));}
    finally{loadMap.disabled=false;}
  });
  navigate();
})();
