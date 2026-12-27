/* Machine-level status graph; SVG uses DOM text nodes, never interpolated HTML. */
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const COLORS = {healthy:'#0aa57d', warning:'#d58914', critical:'#dc4755', unknown:'#8493a9'};
  const LABELS = {healthy:'正常', warning:'接口异常', critical:'不可达', unknown:'未知'};
  const SYMBOLS = {healthy:'✓', warning:'!', critical:'×', unknown:'?'};
  let graph = null, selected = null, zoom = 1, fitted = false;
  let view = 'map';
  const $ = id => document.getElementById(id);
  const svg = (tag, attrs={}, content='') => {
    const el=document.createElementNS(NS,tag);
    for (const [key,value] of Object.entries(attrs)) el.setAttribute(key,value);
    el.textContent=content; return el;
  };
  const el = (tag, text='', cls='') => { const e=document.createElement(tag);e.textContent=text;if(cls)e.className=cls;return e; };
  const clock = v => v ? new Date(v).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}) : '暂无';
  function matches(node) {
    const query=($('topology-search')?.value||'').trim().toLowerCase();
    return !query || `${node.label} ${node.address} ${node.member_ids.join(' ')} ${node.test_roles.join(' ')} ${node.addresses.map(a=>a.address).join(' ')}`.toLowerCase().includes(query);
  }
  function fresh(sample) {
    const age=Date.parse(graph.generated_at)-Date.parse(sample?.sampled_at);
    return sample?.data_source==='live' && sample.query_status==='ok' && age>=0 && age<=1000*(graph.freshness_seconds||180);
  }
  function reachability(node) {
    const h=node.health, ping=h.ping;
    if(fresh(ping) && typeof ping.loss_pct==='number' && ping.loss_pct>=0 && ping.loss_pct<100)
      return {state:'healthy',label:ping.loss_pct>0?'有响应，存在丢包':'有响应',reason:`最近 ping 丢包 ${ping.loss_pct}%`};
    if(fresh(h.discovery))return {state:'healthy',label:'地址采集有响应',reason:'最近地址表可读；ping 是否正常需单独核对'};
    if(h.state==='critical')return {state:'critical',label:'持续不可达',reason:'连续探测失败，请核对设备和接入路径'};
    return {state:'unknown',label:'可达性待确认',reason:'缺少近期成功响应；请查看采样时间与采集状态'};
  }
  function choose(type,id,origin) {
    selected={type,id};renderAll();
    // Replaced SVG/list elements must retain keyboard focus after activation.
    const attr=type==='node'?'data-node-id':'data-edge-id';
    const target=Array.from($(origin)?.querySelectorAll?.(`[${attr}]`)||[]).find(e=>e.getAttribute(attr)===id);
    target?.focus?.({preventScroll:true});
    if(origin==='machine-list')$('machine-detail')?.scrollIntoView?.({block:'nearest'});
  }
  function pulse() {
    const reachable=graph.nodes.filter(n=>reachability(n).state==='healthy').length;
    const unknown=graph.nodes.filter(n=>reachability(n).state==='unknown').length;
    const down=graph.nodes.length-reachable-unknown;
    const healthyLinks=graph.edges.filter(e=>e.health.state==='healthy').length;
    $('online-count').textContent=String(reachable);
    $('link-count').textContent=String(healthyLinks);
    $('link-total').textContent=String(graph.edges.length);
    $('node-note').textContent=unknown ? unknown+' 台待确认' : down ? down+' 台持续不可达' : '全部节点有响应';
    for(const [id,items] of [['node-meter',graph.nodes],['link-meter',graph.edges]]){
      const meter=$(id);meter.replaceChildren();
      for(const item of items){
        const state=id==='node-meter'?reachability(item).state:item.health.state;
        const tick=el('span','',state);tick.title=(item.label||item.network)+' · '+LABELS[state];meter.append(tick);
      }
    }
    const note=$('network-next-step');
    note.textContent=down ? down+' 台机器从 DEV 持续不可达，请在故障页核对。'
      : unknown ? unknown+' 台机器可达性待确认。请核对采集时间和数据来源。' : '';
    note.hidden=!note.textContent;
  }
  function list() {
    const box=$('machine-list');box.replaceChildren();
    const priority={critical:0,warning:1,unknown:2,healthy:3};
    const nodes=graph.nodes.filter(n=>matches(n)&&(!$('topology-alerts-only').checked||n.health.state!=='healthy'));
    nodes.sort((a,b)=>priority[a.health.state]-priority[b.health.state]||a.label.localeCompare(b.label,'zh-CN',{numeric:true}));
    if(!nodes.length)box.append(el('p','没有匹配的机器。请清除搜索或关闭筛选。','empty'));
    for(const n of nodes){
      const h=n.health, button=el('button','', 'machine-tile '+h.state);
      button.type='button';button.setAttribute('data-node-id',n.node_id);
      button.setAttribute('aria-pressed',String(selected?.type==='node'&&selected.id===n.node_id));
      button.append(el('span',SYMBOLS[h.state],'tile-dot'),el('strong',n.label),el('span',n.address,'tile-address'),
        el('span',LABELS[h.state],'tile-status'));
      button.addEventListener('click',()=>choose('node',n.node_id,'machine-list'));box.append(button);
    }
  }
  function activate(element, fn, name) {
    element.setAttribute('tabindex','0');element.setAttribute('role','button');element.setAttribute('aria-label',name);
    element.addEventListener('click',fn);
    element.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();fn();}});
  }
  function row(parent,title,value) {
    const line=el('div','','inspector-row');
    line.append(el('span',title),el('b',String(value??'未知')));parent.append(line);
  }
  function detail(target) {
    const box=$(target);if(!box)return;
    const open=box.querySelector?.('details')?.open && box.getAttribute?.('data-selected')===selected?.id;
    box.replaceChildren();
    const isNode=selected?.type==='node';
    const item=isNode ? graph.nodes.find(n=>n.node_id===selected.id) : graph.edges.find(e=>e.edge_id===selected?.id);
    if(!item){box.append(el('h3','查看详情'),el('p','请选择节点或连线。'));return;}
    box.setAttribute('data-selected',selected.id);
    const h=item.health, title=el('div','','inspector-title');
    title.append(el('span',isNode?'节点详情':'连接详情'),el('span',LABELS[h.state],'status-pill '+h.state));
    box.append(title);
    if(isNode){
      const ping=h.ping, timely=fresh(ping);
      const reach=reachability(item);
      const hero=el('div','','inspector-hero');
      const avatar=svg('svg',{viewBox:'0 0 40 40','aria-hidden':true});
      avatar.append(deviceIcon(20,20,item.node_id==='DEV',h.state,1.1));
      const label=el('div');
      label.append(el('h3',item.label),el('span',item.address));
      if(item.node_id==='DEV')avatar.setAttribute('class','server-icon');
      hero.append(avatar,label);box.append(hero);
      const stats=el('div','','inspector-stats');
      for(const [name,value,unit] of [['往返时延',ping?.rtt_ms,'ms'],['丢包率',ping?.loss_pct,'%']]){
        const b=el('div'), valid=timely&&Number.isFinite(value);
        b.append(el('span',name),el('strong',valid?String(Number(value.toFixed(2))):'—'),el('small',valid?' '+unit:''));
        stats.append(b);
      }
      box.append(stats);
      const ports=new Map();
      for(const edge of graph.edges)for(const end of edge.endpoints||[]){
        if(end.node_id===item.node_id&&end.interface_id)ports.set(end.interface_id,{edge,end});
      }
      if(ports.size&&item.node_id!=='DEV'){
        const rates=el('div','','port-readings');
        rates.append(el('strong','接口速率'),el('small','接收 / 发送'));
        for(const [id,{edge,end}] of ports){
          const f=reading(end),port=el('button','','port-rate');port.type='button';
          port.append(el('span',id),el('b',f?rate(f.in_rate_bps)+' / '+rate(f.out_rate_bps):'暂无有效值'));
          if(f)port.append(el('small',(f.delayed?'上次有效 · ':'')+localTime(f.sampled_at)));
          port.addEventListener('click',()=>choose('edge',edge.edge_id,target==='machine-detail'?'machine-topology':'topology-diagram'));
          rates.append(port);
        }
        box.append(rates);
      }
      row(box,'节点角色',item.node_id==='DEV'?'管理主机':item.test_roles.length?'路由器 · 测试主机':/^R\d+$/.test(item.label)?'路由器':'其他节点');
      row(box,'可达性',reach.label);
      row(box,'管理代理运行',duration(item.agent_uptime_s));
      row(box,'关联连接',graph.edges.filter(e=>e.source===item.node_id||e.target===item.node_id).length+' 条');
      row(box,'最近观测',clock([ping?.sampled_at,h.discovery?.sampled_at].filter(Boolean).sort().pop()));
      const info=el('details','','inspector-info');info.open=!!open;
      info.append(el('summary','身份与采样明细'));
      row(info,'登记标识',item.member_ids.join('、'));
      row(info,'测试角色',item.test_roles.join('、')||'无');
      row(info,'管理地址',item.address);
      row(info,'最近 ping',clock(ping?.sampled_at));row(info,'地址观测',clock(h.discovery?.sampled_at));
      info.append(el('p',reach.reason));
      for(const reason of h.reasons)info.append(el('p',reason));
      const config=el('a','查看接口与地址明细 →');config.href='#config/addresses';info.append(config);
      box.append(info);
      if(h.state!=='healthy')box.append(el('p',h.reasons[0]||reach.reason,'topology-reason'));
      if(h.state==='critical'){
        const group=el('a','核对共同路径和第二观测点 →','evidence-link');
        group.href='#fault/reliability';box.append(group);
      }
      for(const event of h.events||[]){
        const isAlarm=event.alarm_state==='confirmed';
        const link=el('a',(isAlarm?'故障告警':'观察记录')+' · '+(event.interface_id||'连通性')+' ↗','evidence-link'+(isAlarm?' alarm':''));
        link.href='/events/'+event.event_id;link.title=event.alarm_reason||'';box.append(link);
      }
      for(const r of h.risks||[]){
        const name=typeof window.named==='function'?window.named(r.rule_id):r.rule_id.startsWith('tcp_port_scan_')?'入站探测记录':r.rule_id==='snmp_common_default_read_access'?'默认 SNMP 凭据可读':r.rule_id;
        const link=el('a','安全 · '+name+' ↗','evidence-link');
        link.href='/risks/'+r.risk_id;box.append(link);
      }
    }else{
      const dest=item.kind==='subnet_attachment'?'共享子网':item.target;
      box.append(el('h3',item.source+' → '+dest),el('p',item.network,'link-network'));
      for(const end of item.endpoints){
        box.append(el('h4',end.node_id+' · '+end.health.label));
        const f=reading(end);
        if(f){
          row(box,f.delayed?'上次接收 / 发送':'接收 / 发送',rate(f.in_rate_bps)+' / '+rate(f.out_rate_bps));
          row(box,'速率采样',clock(f.sampled_at));
          if(f.delayed)box.append(el('p','采样暂缺，淡色箭头沿用上次有效值。','topology-reason'));
        }else row(box,'接口速率',end.node_id==='DEV'?'管理端未采集速率':'暂无有效值');
        row(box,'接口',end.interface_id);row(box,'地址',end.address);row(box,'掩码',end.mask);
        row(box,'地址采样',clock(end.sampled_at));
        for(const r of end.health.reasons||[])box.append(el('p',r,'topology-reason'));
        for(const event of end.health.events||[]){
          const a=el('a',(event.alarm_state==='confirmed'?'接口故障':'观察记录')+' #'+event.event_id+' ↗','evidence-link');
          a.href='/events/'+event.event_id;box.append(a);
        }
      }
      box.append(el('p','子网关系来自地址和掩码。线色反映接口观测，不表示物理直连或实时流量。','topology-reason'));
    }
  }
  // Draw the router and the management server as different, isometric devices.
  function deviceIcon(x,y,server,state,scale=1){
    const g=svg('g',{transform:'translate('+x+' '+y+') scale('+scale+')','aria-hidden':'true'});
    const path=(d,fill)=>svg('path',{d,fill});
    if(server){
      for(const dy of [8,-1,-10]){
        const unit=svg('g',{transform:'translate(0 '+dy+')'});
        unit.append(path('M-17 0L0 -7 17 0V7L0 14 -17 7Z','#818ffa'),
          path('M-17 0L0 -7 17 0 0 7Z','#f7faff'),path('M0 7L17 0V7L0 14Z','#b8caff'),
          svg('path',{d:'M-13 4l6 2.5',stroke:'#e6fbff','stroke-width':1.6,'stroke-linecap':'round'}),
          svg('circle',{cx:12,cy:5.5,r:1.25,fill:'#116d90'}));
        g.append(unit);
      }
    }else{
      g.append(path('M-18 -5v10a18 9 0 0 0 36 0v-10Z','#364b99'),
        path('M-18 -5v10q0 5 12 8V2Z','#536fd0'),
        svg('ellipse',{cy:-5,rx:18,ry:9,fill:'#617fef',stroke:'#8fa8ff','stroke-width':1}),
        svg('path',{d:'M-12 -8l7 3m-1-3 1 3-5 .1M12 -2L5 -5l5-.1M5 -5l1 3M-2 -3l-8 3 1-3m-1 3 5 .2M2 -7l8-3-1 3m1-3-5-.2',fill:'none',stroke:'white','stroke-width':1.45,'stroke-linejoin':'round','stroke-linecap':'round'}));
      for(let k=0;k<3;k++)g.append(svg('circle',{cx:4+3*k,cy:9.8-.45*k,r:.88,fill:k?'#a8baff':'#7dffdc'}));
    }
    return g;
  }
  const rate = n => Number.isFinite(n) ? typeof formatRate==='function' ? formatRate(n) : n+' bit/s' : '—';
  const duration = n => Number.isFinite(n) ? Math.floor(n/86400)+' 天 '+Math.floor(n/3600%24)+' 小时 '+Math.floor(n/60%60)+' 分' : '—';
  let receivedAt=0, expiryTimer, animate=true;
  const compactScreen=window.matchMedia?.('(max-width:640px)');
  const elapsed=()=>Math.max(0,Date.now()-receivedAt);
  const ageOf=f=>(Date.parse(graph.generated_at)-Date.parse(f?.sampled_at)+elapsed())/1000;
  function reading(end,history=false){
    if(history)return end.flow?{...end.flow,history:true}:null;
    const f=end.flow||end.last_flow;
    if(!f)return null;
    const age=ageOf(f);
    if(!Number.isFinite(age)||age<0||age>=(graph.rate_expire_s||150))return null;
    return {...f,delayed:!end.flow||age>(graph.rate_fresh_s||60)};
  }
  const localTime=t=>clock(t).split(' ').pop();
  function flowText(end,history=false){
    const f=reading(end,history);
    if(!f)return (end.interface_id||end.node_id)+' · 暂无有效速率';
    return end.interface_id+' · 收 '+rate(f.in_rate_bps)+' · 发 '+rate(f.out_rate_bps)+
      (history?'':(f.delayed?' · 上次有效 ':' · ')+localTime(f.sampled_at));
  }
  function flowStatus(){
    const ends=graph.edges.flatMap(e=>e.endpoints||[]).filter(e=>e.interface_id);
    const unique=[...new Map(ends.map(e=>[e.interface_id,e])).values()];
    const available=unique.map(e=>reading(e)).filter(Boolean);
    const recent=available.filter(f=>!f.delayed),old=available.length-recent.length;
    const latest=available.map(f=>f.sampled_at).sort().pop();
    let text=latest?'速率更新 '+localTime(latest):'暂无有效速率';
    if(old)text+=' · '+old+' 个接口沿用上次值';
    if(!recent.length&&old)text='等待新采样 · 上次有效 '+localTime(latest);
    for(const id of ['flow-status','config-flow-status']){
      const label=$(id);
      if(!label)continue;
      label.textContent=text;
      label.setAttribute('data-quality',old?'delayed':recent.length?'live':'missing');
      label.title='有近期速率 '+recent.length+'，淡色显示上次值 '+old+'，暂无速率 '+(unique.length-available.length)+'。仅统计图中有编号的接口。';
    }
    // Expire the hints even when automatic network refresh is disabled.
    if(typeof window.setTimeout==='function'){
      window.clearTimeout(expiryTimer);
      const delays=available.map(f=>((f.delayed?graph.rate_expire_s||150:graph.rate_fresh_s||60)-ageOf(f))*1000);
      if(delays.length)expiryTimer=window.setTimeout(renderAll,Math.max(50,Math.min(...delays)+30));
    }
  }
  // Each connection is one cubic. The visible stroke, hit area and arrows all use
  // the same control points. A subnet chip represents a shared medium, not a host.
  const pathOf=([a,c,d,b])=>'M'+a.join(' ')+' C'+[...c,...d,...b].join(' ');
  const mix=(a,b,t)=>[a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t];
  function split([a,b,c,d],t){
    const ab=mix(a,b,t),bc=mix(b,c,t),cd=mix(c,d,t);
    const left=mix(ab,bc,t),right=mix(bc,cd,t),mid=mix(left,right,t);
    return [[a,ab,left,mid],[mid,right,cd,d]];
  }
  // Use the same local axes in each subnet. On phones the trunk runs
  // vertically and branches open to the right.
  const axes=portrait=>point=>portrait?[point[1],point[0]]:point;
  function branchCurve(edge,source,bus,portrait){
    const orient=axes(portrait),[x,y]=orient(source),[cx,cy]=orient([bus.cx,bus.cy]);
    const side=portrait?(edge.source==='DEV'?95:62):35;
    if(bus.main){
      if(portrait&&edge.source==='DEV')return [[x,y-side],[x,cy+32],[x+12,cy],[bus.start,cy]].map(orient);
      const sign=Math.sign(y-cy),a=y-sign*side;
      const stop=x===cx?cy+sign*15:cy;
      const anchor=Math.min(bus.end,Math.max(bus.start,x));
      return [[x,a],[x,a+(stop-a)*.76],[x,stop],[anchor,stop]].map(orient);
    }
    if(x===cx){
      const sign=Math.sign(y-cy);
      return [[x,y-sign*side],[x,(cy+y)/2],[x,cy+sign*20],[x,cy+sign*15]].map(orient);
    }
    const a=y-side,b=cy+15,anchor=cx+Math.sign(x-cx)*(portrait?34:40);
    return [[x,a],[x,a+(b-a)*.68],[anchor,b+(a-b)*.68],[anchor,b]].map(orient);
  }
  function peerCurve(edge,source,target,portrait){
    const orient=axes(portrait);
    const [x,y]=orient(source),[u,v]=orient(target);
    const dx=u-x,dy=v-y,sx=Math.sign(dx)||1,sy=Math.sign(dy)||1;
    const fork=edge.source==='R5'||edge.target==='R5';
    // Keep the short rungs quiet. Use matching curves on the two outer sides.
    if(!fork&&Math.abs(dx)>Math.abs(dy)){
      const a=x+sx*(portrait?35:62),b=u-sx*(portrait?35:62);
      return [[a,y],[a+(b-a)/3,y],[b-(b-a)/3,v],[b,v]].map(orient);
    }
    const a=y+sy*(portrait?62:35),b=v-sy*(portrait?62:35);
    const ax=x+(edge.source==='R5'?sx*22:0),bx=u-(edge.target==='R5'?sx*22:0);
    const bend=fork?0:(x<(portrait?258:194)?-10:10),h=(b-a)*(fork?.58:.36);
    return [[ax,a],[ax+bend,a+h],[bx+bend,b-h],[bx,b]].map(orient);
  }
  function drawFlows(group,edge,curve,bus,history,emphasis){
    const path=pathOf(curve);
    const measured=(edge.endpoints||[]).map(e=>[e,reading(e,history)]).filter(pair=>pair[1]);
    const peak=Math.max(0,...measured.flatMap(([,f])=>[f.in_rate_bps||0,f.out_rate_bps||0]));
    const thick=(emphasis?3.6:2.3)+Math.min(2.2,Math.log10(1+peak/4000));
    const color=COLORS[edge.health.state];
    const delayed=measured.length&&measured.every(([,f])=>f.delayed);
    const wire={d:path,fill:'none','stroke-linecap':'round'};
    group.append(svg('path',{...wire,stroke:emphasis?'#a7c5ff':'#fff','stroke-width':thick+5,'stroke-opacity':emphasis?.54:.9}),
      svg('path',{...wire,stroke:color,'stroke-width':thick,
        'stroke-opacity':delayed?.36:emphasis?.96:.71,'stroke-dasharray':edge.health.state==='unknown'?'5 6':'none'}));
    // Stop short of the midpoint on two-ended links. Offset along the moving
    // tangent's normal so opposing directions remain parallel through bends.
    if(animate)for(const [e,f] of measured){
      const local=e.node_id===edge.source?curve:[...curve].reverse();
      const end=split(local,bus?.96:.46)[0],segment=split(end,.055)[1];
      const length=segment.slice(1).reduce((n,p,i)=>n+Math.hypot(p[0]-segment[i][0],p[1]-segment[i][1]),0);
      if(length<12)continue;
      for(const [outgoing,speed] of [[true,f.out_rate_bps],[false,f.in_rate_bps]]){
        if(!(speed>0))continue;
        const seconds=Math.max(1.35,Math.min(5.2,length/(27+Math.log10(1+speed/1000)*15)));
        const tint=outgoing?'#2462ed':'#eb7915';
        const dot=svg('g',{class:'flow-dot '+(outgoing?'flow-send':'flow-receive')+(f.delayed?' flow-delayed':''),
          opacity:f.delayed?.4:1,'pointer-events':'none'});
        dot.append(svg('path',{d:'M-4.4 -6.5L4.4 -2.9 -4.4 .7 -2.5 -2.9Z',fill:tint,stroke:'#fff','stroke-width':1.15,'stroke-linejoin':'round'}),
          svg('animateMotion',{path:pathOf(outgoing?segment:[...segment].reverse()),rotate:'auto',
            begin:'-'+(seconds*(outgoing?.28:.58))+'s',dur:seconds+'s',repeatCount:'indefinite'}));
        group.append(dot);
      }
    }
    group.append(svg('path',{...wire,stroke:'transparent','stroke-width':20}));
  }
  function paint(container, detailId, snapshot=null) {
    const history=!!snapshot,layout=snapshot||graph,root=$(container);
    if(!root)return;
    const portrait=compactScreen?.matches&&(history||zoom<=1);
    const left=root.scrollLeft, top=root.scrollTop;
    const coords=portrait?{DEV:[247,50],R1:[160,205],R2:[160,341],R3:[366,205],R4:[366,341],
      R5:[160,571],R6:[366,503],R7:[366,639],R8:[160,878],R9:[376,810],R10:[376,946]}:
      {DEV:[564,51],R1:[96,285],R2:[292,285],R3:[96,470],R4:[292,470],R5:[564,285],
       R6:[466,470],R7:[662,470],R8:[934,285],R9:[836,470],R10:[1032,470]};
    if(layout.sample)Object.assign(coords,{'sample-router':[portrait?236:564,60],
      'sample-host-1':[portrait?120:292,340],'sample-host-2':[portrait?352:836,340]});
    const extras=layout.nodes.filter(n=>!Object.hasOwn(coords,n.node_id));
    const cols=portrait?2:4,base=layout.sample?420:portrait?1038:557,W=portrait?472:1128;
    extras.forEach((n,i)=>{coords[n.node_id]=[(i%cols+.5)*W/cols,base+66+Math.floor(i/cols)*118];});
    const drawing=svg('svg',{viewBox:'0 0 '+W+' '+(base+Math.ceil(extras.length/cols)*118),
      role:'group','aria-label':history?'历史分段观测图':'机器与接口子网状态图',class:'network-art'});
    drawing.style.width=(history?100:zoom*100)+'%';if(fitted||portrait)drawing.style.minWidth='0';
    const gradient=svg('linearGradient',{id:container+'-server',x1:0,y1:0,x2:1,y2:1});
    gradient.append(svg('stop',{offset:0,'stop-color':'#495be0'}),svg('stop',{offset:1,'stop-color':'#303c9e'}));
    const defs=svg('defs');defs.append(gradient);drawing.append(defs);
    if(!layout.sample)for(const [i,color] of ['#4e68d2','#037e85','#8056c6'].entries()){
      const x=portrait?62:11+i*370,y=portrait?109+i*307:192,width=portrait?400:366,h=portrait?298:350;
      drawing.append(svg('rect',{x,y,width,height:h,rx:22,fill:color,'fill-opacity':.042,stroke:color,'stroke-opacity':.2,'stroke-width':1.1}));
      const cx=portrait?x+22:x+18;
      drawing.append(svg('rect',{x:cx,y:y+17,width:4,height:15,rx:2,fill:color}),
        svg('text',{x:cx+10,y:y+30,fill:color,class:'topology-zone'},'子网 '+(i+1)),
        svg('text',{x:x+width-18,y:y+30,fill:color,'text-anchor':'end',class:'zone-range'},['R1 – R4','R5 – R7','R8 – R10'][i]));
    }
    const buses=new Map(), labels=svg('g',{'pointer-events':'none'});
    for(const [i,bus] of layout.buses.entries()){
      const main=bus.label==='192.168.0.0/24', third=bus.label==='192.168.3.0/29';
      const cx=layout.sample?(portrait?236:564):portrait?(main?32:third?268:252+i*6):(main?564:third?934:170+i*174);
      const cy=layout.sample?192:portrait?(main?456:third?878:517+i*38):(main?147:third?378:125);
      const start=portrait?110:140,end=portrait?834:890;
      buses.set(bus.bus_id,{cx,cy,main,start,end});
      if(main){
        const rail=portrait?{x1:cx,x2:cx,y1:start,y2:end}:{x1:start,x2:end,y1:cy,y2:cy};
        drawing.append(svg('line',{...rail,stroke:'#a7b9d9','stroke-width':3.5,'stroke-linecap':'round'}));
      }
      const width=main?207:portrait?123:139;
      const badge=svg('g',{class:'subnet-junction',transform:'translate('+cx+' '+cy+') rotate('+(portrait?-90:0)+')'});
      badge.append(svg('rect',{x:-width/2,y:-15,width,height:30,rx:15,fill:'#fff',stroke:'#bccbe8'}),
        svg('text',{x:0,y:5,'text-anchor':'middle',class:'topology-network'},(main?'管理子网  ':'')+bus.label));
      labels.append(badge);
    }
    const matchIds=new Set(layout.nodes.filter(n=>history||matches(n)).map(n=>n.node_id));
    const only=$('topology-alerts-only')?.checked;
    for(const edge of layout.edges){
      const a=coords[edge.source],bus=buses.get(edge.target);
      if(!a)continue;
      if(!bus&&!Object.hasOwn(coords,edge.target))continue;
      const curve=bus?branchCurve(edge,a,bus,portrait):peerCurve(edge,a,coords[edge.target],portrait);
      const chosen=!history&&selected?.type==='edge'&&selected.id===edge.edge_id;
      const attached=!history&&selected?.type==='node'&&(selected.id===edge.source||selected.id===edge.target);
      const g=svg('g',{'data-edge-id':edge.edge_id,'data-state':edge.health.state,class:'topology-link','aria-pressed':chosen});
      const faded=!history&&((!matchIds.has(edge.source)&&!matchIds.has(edge.target))||(only&&edge.health.state==='healthy'));
      g.setAttribute('opacity',faded?.16:1);
      g.append(svg('title',{},edge.source+' · '+edge.network+' · '+edge.health.label+'\n'+
        edge.endpoints.map(e=>flowText(e,history)).join('\n')));
      drawFlows(g,edge,curve,bus,history,chosen||attached);
      if(bus?.main){
        const [cx,cy]=curve[3];
        if(portrait?cx===bus.cx:cy===bus.cy)
          g.append(svg('circle',{cx,cy,r:4.5,fill:'#fff',stroke:'#829abd','stroke-width':2}));
      }
      if(!history)activate(g,()=>choose('edge',edge.edge_id,container),edge.network+' '+edge.health.label+'，查看接口依据');
      drawing.append(g);
    }
    drawing.append(labels);
    for(const [index,node] of layout.nodes.entries()){
      const [x,y]=coords[node.node_id],h=node.health,server=node.node_id==='DEV';
      const chosen=!history&&selected?.type==='node'&&selected.id===node.node_id;
      const g=svg('g',{'data-node-id':node.node_id,'data-state':h.state,class:'topology-machine','aria-pressed':chosen});
      g.setAttribute('opacity',!history&&(!matches(node)||(only&&h.state==='healthy'))?.2:1);
      const w=server?190:124,start=x-w/2;
      const p=h.ping, valid=history||fresh(p);
      const traffic=layout.edges.flatMap(e=>e.endpoints||[]).filter(e=>e.node_id===node.node_id);
      const stats=(valid?'RTT '+(p?.rtt_ms?.toFixed(2)??'—')+' ms · 丢包 '+(p?.loss_pct?.toFixed(2)??'—')+'%':'缺少有效 Ping')+
        (history?'':' · 管理代理运行 '+duration(node.agent_uptime_s))+'\n'+traffic.map(e=>flowText(e,history)).join('\n');
      g.append(svg('title',{},node.label+' '+node.address+' · '+(history?'历史观测':LABELS[h.state])+' · '+h.reasons.join(' ')+'\n'+stats));
      if(history&&layout.focus.includes(node.node_id))g.append(svg('rect',{x:start-6,y:y-42,width:w+12,height:84,rx:20,
        fill:'#f6ae3940',stroke:'#b96609','stroke-width':2,'stroke-dasharray':'6 3'}));
      if(chosen)g.append(svg('rect',{x:start-5,y:y-40,width:w+10,height:80,rx:21,fill:'#5266ed','fill-opacity':.13,stroke:'#98a7f6'}));
      g.append(svg('rect',{x:start,y:y-35,width:w,height:70,rx:16,fill:server?'url(#'+container+'-server)':'white',
        stroke:chosen?'#5261dc':h.state==='critical'||h.state==='warning'?COLORS[h.state]:server?'#3c49af':'#d2def1',
        'stroke-width':chosen?2:1.25,class:'node-shell'}));
      const compact=/^[A-Za-z0-9]{1,3}$/.test(node.label);
      if(!compact&&!layout.sample)g.append(svg('text',{x,y:y-44,'text-anchor':'middle',class:'topology-node-name'},node.label.length>13?node.label.slice(0,12)+'…':node.label));
      g.append(deviceIcon(start+(server?31:29),y-(server?1:10),server,h.state,server?1.12:.92));
      g.append(svg('text',{x:start+(server?59:53),y:y-(server?2:3),class:'node-name'},(compact||layout.sample)?node.label:'N'+(index+1)));
      if(server)g.append(svg('text',{x:start+107,y:y-4,class:'dev-label'},'管理端'));
      g.append(svg('text',{x:server?start+59:x,y:y+20,'text-anchor':server?'start':'middle',class:'topology-address'},node.address));
      const sx=x+w/2-16,sy=y-18;
      g.append(svg('circle',{cx:sx,cy:sy,r:8,fill:COLORS[h.state],'fill-opacity':server?.34:.13}),
        svg('circle',{cx:sx,cy:sy,r:5,fill:COLORS[h.state],stroke:'#fff','stroke-width':1.35}));
      if(h.state!=='healthy')g.append(svg('text',{x:sx,y:sy+3.4,'text-anchor':'middle',fill:'white',class:'node-mark'},SYMBOLS[h.state]));
      if(!history)activate(g,()=>choose('node',node.node_id,container),node.label+' '+node.address+' '+LABELS[h.state]+'，查看详情');
      drawing.append(g);
    }
    root.replaceChildren(drawing);root.scrollLeft=left;root.scrollTop=top;if(!history)detail(detailId);
  }
  function renderAll(){if(!graph)return;
    const focus=document.activeElement,focusNode=focus?.getAttribute?.('data-node-id'),focusEdge=focus?.getAttribute?.('data-edge-id');
    const focusOwner=['machine-topology','topology-diagram','machine-list'].find(id=>$(id)?.contains?.(focus));
    const hasSearch=$('topology-search').value.trim();
    if(!selected || !(selected.type==='node'?graph.nodes.some(n=>n.node_id===selected.id):graph.edges.some(e=>e.edge_id===selected.id))){
      const pick=graph.nodes.find(n=>n.health.state==='critical')||graph.nodes.find(n=>n.health.state==='warning')
           ||graph.nodes.find(n=>n.node_id==='DEV')||graph.nodes[0];
      selected=pick?{type:'node',id:pick.node_id}:null;
    }
    $('topology-search-clear').hidden=!hasSearch;
    $('topology-fit').textContent=Math.round(zoom*100)+'%';
    $('topology-zoom-in').disabled=zoom>=2.5;
    $('topology-zoom-out').disabled=zoom<=.75;
    flowStatus();
    paint('machine-topology','machine-detail');paint('topology-diagram','topology-detail');pulse();list();
    $('machine-topology').hidden=view==='list';$('machine-list').hidden=view!=='list';$('topology-map-tools').hidden=view==='list';
    $('topology-view-map')?.setAttribute('aria-pressed',String(view==='map'));$('topology-view-list')?.setAttribute('aria-pressed',String(view==='list'));
    const count=graph.counts;$('machine-summary').textContent=`${graph.machine_count} 个机器节点 · ${graph.registered_address_count} 条管理地址登记 · 正常 ${count.healthy} / 告警 ${count.warning} / 故障 ${count.critical} / 未知 ${count.unknown}`;
    const found=($('topology-search')?.value||'').trim();
    const countMatches=graph.nodes.filter(n=>matches(n)&&(!$('topology-alerts-only')?.checked||n.health.state!=='healthy')).length;
    $('topology-search-note').hidden=!found&&!$('topology-alerts-only').checked;
    if($('topology-search-note'))$('topology-search-note').textContent=found||$('topology-alerts-only')?.checked?`匹配 ${countMatches} / ${graph.nodes.length} 台机器。`+(countMatches?'网络图高亮匹配项，机器列表只展示匹配项。':'请修改搜索词或清除筛选。'):'点选机器或连线查看依据。机器列表更适合小屏幕；适应全图可一次看全拓扑。';
    if(focusOwner&&(focusNode||focusEdge)){const attr=focusNode?'data-node-id':'data-edge-id';Array.from($(focusOwner).querySelectorAll(`[${attr}]`)).find(e=>e.getAttribute(attr)===(focusNode||focusEdge))?.focus({preventScroll:true});}
  }
  window.NmsTopology={
    render(data){graph=data;receivedAt=Date.now();renderAll();},
    highlight(id){
      const match=graph?.nodes.find(n=>n.member_ids.includes(id)||n.node_id===id);
      if(!match)return;
      $('topology-search').value=match.label;
      $('topology-alerts-only').checked=false;
      selected={type:'node',id:match.node_id};view='map';renderAll();
    },
    replay(container,data,i){
      const history=data.replay, frame=history?.frames[i];
      if(!frame)return false;
      const nodes=history.nodes.map(n=>{
        const point=data.pings.find(s=>s.id===n.device)?.points[i];
        const partial=point?.good&&point.good<point.n;
        const state=!point?.good?'unknown':point.loss>0?'warning':partial?'unknown':'healthy';
        const reasons=[point?.good?'有效测量 '+point.good+' / '+point.n:'该段缺少有效测量'];
        if(frame.observed[n.node])reasons.push('地址表 '+clock(frame.observed[n.node]));
        return {node_id:n.node,device_id:n.device,label:n.label,member_ids:[n.device],test_roles:[],addresses:[],
          address:!point?.good?'缺测':partial?'部分缺测':point.loss?'丢包 '+Number(point.loss.toFixed(1))+'%':'有响应',
          health:{state,ping:{rtt_ms:point?.rtt,loss_pct:point?.loss},reasons}};
      });
      const networks=new Map(),edges=[],buses=[],links=history.layouts[frame.layout];
      for(const l of links){
        if(!networks.has(l.network))networks.set(l.network,[]);
        const p=l.interface&&links.filter(a=>a.interface===l.interface).length===1
          ?data.rates.find(s=>s.id===l.interface)?.points[i]:null;
        networks.get(l.network).push({node_id:l.node,interface_id:l.interface,
          flow:p?.good?{in_rate_bps:p.rx,out_rate_bps:p.tx}:null});
      }
      for(const [network,ends] of networks){
        const members=[...new Set(ends.map(e=>e.node_id))].sort();
        const branch=(source,target,endpoints)=>{
          const known=endpoints.some(e=>e.flow);
          edges.push({edge_id:network+':'+source,source,target,endpoints,network,
            health:{state:known?'healthy':'unknown',label:known?'该段有接口速率':'缺少速率'}});
        };
        if(members.length<2)continue;
        if(members.length===2)branch(...members,ends);
        else{
          const bus_id='subnet:'+network;
          buses.push({bus_id,label:network,members});
          members.forEach(m=>branch(m,bus_id,ends.filter(e=>e.node_id===m)));
        }
      }
      paint(container,null,{nodes,edges,buses,sample:data.source==='sample',focus:frame.diagnosis?.candidates.map(c=>c.node)||[]});
      return true;
    },
    clear(){
      graph=null;
      window.clearTimeout?.(expiryTimer);
      for(const id of ['flow-status','config-flow-status'])if($(id)){
        $(id).textContent='速率不可用';$(id).setAttribute('data-quality','missing');
      }
      for(const id of ['machine-topology','topology-diagram','machine-detail','topology-detail','machine-list','node-meter','link-meter'])$(id)?.replaceChildren();
      for(const id of ['online-count','link-count','link-total','node-note'])$(id).textContent='—';
      $('network-next-step').hidden=false;
      $('network-next-step').textContent='拓扑读取失败，状态未知。请检查采集服务后刷新。';
      $('machine-summary').textContent=$('network-next-step').textContent;
      $('topology-search-note').hidden=true;
    },
    getSelection(){return selected;}
  };
  document.addEventListener('DOMContentLoaded',()=>{
    compactScreen?.addEventListener?.('change',renderAll);
    $('flow-switch')?.addEventListener('click',()=>{
      animate=!animate;
      $('flow-switch').setAttribute('aria-pressed',String(animate));
      $('flow-switch').textContent=animate?'动效开':'动效关';
      renderAll();
    });
    const expand=$('topology-expand');
    function setExpanded(on){
      document.querySelector('.machine-map').classList.toggle('expanded',on);
      document.body.classList.toggle('map-open',on);
      expand.setAttribute('aria-pressed',String(on));
      expand.setAttribute('aria-label',on?'退出展开':'展开状态图');
      expand.title=on?'退出展开 (Esc)':'展开状态图';
      if(on){view='map';zoom=1;fitted=true;renderAll();}
    }
    expand?.addEventListener('click',()=>setExpanded(expand.getAttribute('aria-pressed')!=='true'));
    document.addEventListener('keydown',event=>{if(event.key==='Escape'&&expand?.getAttribute('aria-pressed')==='true')setExpanded(false);});
    window.addEventListener?.('hashchange',()=>{if(expand?.getAttribute('aria-pressed')==='true')setExpanded(false);});
    $('topology-search')?.addEventListener('input',renderAll);$('topology-alerts-only')?.addEventListener('change',renderAll);
    $('topology-search-clear')?.addEventListener('click',()=>{$('topology-search').value='';renderAll();$('topology-search').focus?.();});
    $('topology-view-map')?.addEventListener('click',()=>{view='map';renderAll();});
    $('topology-view-list')?.addEventListener('click',()=>{view='list';renderAll();});
    $('topology-fit')?.addEventListener('click',()=>{view='map';zoom=1;fitted=true;renderAll();});
    $('topology-zoom-in')?.addEventListener('click',()=>{view='map';fitted=false;zoom=Math.min(2.5,zoom+.25);renderAll();});
    $('topology-zoom-out')?.addEventListener('click',()=>{view='map';zoom=Math.max(.75,zoom-.25);renderAll();});
    $('topology-reset')?.addEventListener('click',()=>{zoom=1;fitted=false;selected=null;$('topology-search').value='';$('topology-alerts-only').checked=false;renderAll();});
  });
})();
