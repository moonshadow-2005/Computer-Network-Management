/* Machine-level status graph; SVG uses DOM text nodes, never interpolated HTML. */
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const COLORS = {healthy:'#0aa57d', warning:'#d58914', critical:'#dc4755', unknown:'#8493a9'};
  const LABELS = {healthy:'正常', warning:'接口异常', critical:'故障', unknown:'未知'};
  const SYMBOLS = {healthy:'✓', warning:'!', critical:'×', unknown:'?'};
  let graph = null, selected = null, zoom = 1, fitted = false;
  let view = window.matchMedia?.('(max-width:700px)').matches ? 'list' : 'map';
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
      hero.append(avatar,label);box.append(hero);
      const stats=el('div','','inspector-stats');
      for(const [name,value,unit] of [['往返时延',ping?.rtt_ms,'ms'],['丢包率',ping?.loss_pct,'%']]){
        const b=el('div'), valid=timely&&Number.isFinite(value);
        b.append(el('span',name),el('strong',valid?String(Number(value.toFixed(2))):'—'),el('small',valid?' '+unit:''));
        stats.append(b);
      }
      box.append(stats);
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
        if(end.flow)row(box,'接口入 / 出',rate(end.flow.in_rate_bps)+' / '+rate(end.flow.out_rate_bps));
        row(box,'接口',end.interface_id);row(box,'地址',end.address);row(box,'掩码',end.mask);
        row(box,'采样时间',clock(end.sampled_at));
        for(const r of end.health.reasons||[])box.append(el('p',r,'topology-reason'));
        for(const event of end.health.events||[]){
          const a=el('a',(event.alarm_state==='confirmed'?'接口故障':'观察记录')+' #'+event.event_id+' ↗','evidence-link');
          a.href='/events/'+event.event_id;box.append(a);
        }
      }
      box.append(el('p','子网关系来自地址和掩码。线色反映接口观测，不表示物理直连或实时流量。','topology-reason'));
    }
  }
  function deviceIcon(x,y,server,state,scale=1){
    const g=svg('g',{transform:'translate('+x+' '+y+') scale('+scale+')'});
    g.append(svg('circle',{r:17,fill:COLORS[state]}));
    const path=server?'M-8 -8h16v6H-8z M-8 2h16v6H-8z M-4 -5h1 M-4 5h1':
      'M-9 -4h17 M4 -8l4 4-4 4 M9 4H-8 M-4 0l-4 4 4 4';
    g.append(svg('path',{d:path,fill:'none',stroke:'#fff','stroke-width':1.85,'stroke-linejoin':'round','stroke-linecap':'round'}));
    return g;
  }
  // The three groups are course subnets. All connecting paths and status
  // colours come from the API. No decorative or inferred links are added.
  const rate = n => Number.isFinite(n) ? typeof formatRate==='function' ? formatRate(n) : n+' bit/s' : '—';
  const duration = n => Number.isFinite(n) ? Math.floor(n/86400)+' 天 '+Math.floor(n/3600%24)+' 小时 '+Math.floor(n/60%60)+' 分' : '—';
  const flowText = e => e.interface_id+' · 入 '+rate(e.flow?.in_rate_bps)+' · 出 '+rate(e.flow?.out_rate_bps);
  function paint(container, detailId, snapshot=null) {
    const history=!!snapshot;
    const layout=snapshot||graph;
    const root=$(container);if(!root)return;
    const left=root.scrollLeft, top=root.scrollTop;
    const coords={DEV:[535,42],R1:[100,222],R2:[278,222],R3:[100,380],R4:[278,380],
      R5:[535,222],R6:[452,380],R7:[618,380],R8:[874,222],R9:[791,380],R10:[957,380]};
    const extras=layout.nodes.filter(n=>!Object.hasOwn(coords,n.node_id));
    extras.forEach((n,i)=>{coords[n.node_id]=[135+i%4*260,510+Math.floor(i/4)*125];});
    const W=1060,H=450+Math.ceil(extras.length/4)*125;
    const drawing=svg('svg',{viewBox:'0 0 '+W+' '+H,role:'group','aria-label':'机器与接口子网状态图'});
    drawing.style.width=(zoom*100)+'%';if(fitted)drawing.style.minWidth='0';
    for(const [x,w,key,start,end] of [[12,352,1,1,4],[377,316,2,5,7],[706,342,3,8,10]]){
      const color=['','#605ad4','#217ea0','#8b57c2'][key];
      drawing.append(svg('rect',{x,y:141,width:w,height:293,rx:20,fill:color,'fill-opacity':.036,stroke:color,'stroke-opacity':.23,'stroke-dasharray':'5 5','stroke-width':1.2}));
      drawing.append(svg('text',{x:x+16,y:168,fill:color,class:'topology-zone'},'子网 '+key));
      drawing.append(svg('text',{x:x+w-16,y:168,fill:'#737e94','text-anchor':'end',class:'zone-range'},'R'+start+' – R'+end));
    }
    const buses=new Map(), labels=svg('g',{'pointer-events':'none'});
    for(const [i,bus] of layout.buses.entries()){
      const main=bus.label==='192.168.0.0/24', third=bus.label==='192.168.3.0/29';
      const b=main?{x:100,y:105,w:774}:third?{x:791,y:300,w:166}:{x:68,y:89+i*24,w:924};
      buses.set(bus.bus_id,b);
      drawing.append(svg('path',{d:'M'+b.x+' '+b.y+'h'+b.w,stroke:'#889bb8','stroke-width':3.5,'stroke-linecap':'round'}));
      const cx=main?405:b.x+b.w/2,width=main?196:139;
      labels.append(svg('rect',{x:cx-width/2,y:b.y-13,width,height:26,rx:13,fill:'#edf1f9',stroke:'#cbd6e7'}));
      labels.append(svg('text',{x:cx,y:b.y+5,'text-anchor':'middle',class:'topology-network'},(main?'共享子网  ':'')+bus.label));
    }
    const matchIds=new Set(layout.nodes.filter(matches).map(n=>n.node_id));
    const only=$('topology-alerts-only')?.checked;
    for(const edge of layout.edges){
      const a=coords[edge.source],bus=buses.get(edge.target);
      const b=bus?[Math.max(bus.x,Math.min(a?.[0]||bus.x,bus.x+bus.w)),bus.y]:coords[edge.target];
      if(!a||!b)continue;
      const chosen=!history&&selected?.type==='edge'&&selected.id===edge.edge_id;
      const attached=!history&&selected?.type==='node'&&(selected.id===edge.source||selected.id===edge.target);
      const color=COLORS[edge.health.state];
      const g=svg('g',{'data-edge-id':edge.edge_id,'data-state':edge.health.state,class:'topology-link','aria-pressed':chosen});
      const faded=!history&&(!matchIds.has(edge.source)&&!matchIds.has(edge.target))||(!history&&only&&edge.health.state==='healthy');
      g.setAttribute('opacity',faded?.16:1);
      const path='M'+a.join(' ')+'L'+b.join(' ');
      const measured=(edge.endpoints||[]).filter(e=>e.flow);
      const peak=Math.max(0,...measured.flatMap(e=>[e.flow.in_rate_bps||0,e.flow.out_rate_bps||0]));
      const thickness=peak?Math.min(7,2.5+Math.log10(1+peak/1000)):2.7;
      g.append(svg('path',{d:path,stroke:color,'stroke-width':Math.max(thickness,chosen?6:attached?3.6:0),
        'stroke-opacity':chosen||attached?1:.75,'stroke-dasharray':edge.health.state==='unknown'?'6 5':'none'}));
      // Stay on the measured half of the link. Never imply a measured peer conversation.
      for(const end of measured){
        const start=end.node_id===edge.source?a:b, far=start===a?b:a;
        for(const [outgoing,speed] of [[true,end.flow.out_rate_bps],[false,end.flow.in_rate_bps]]){
          if(!(speed>0))continue;
          const dx=far[0]-start[0],dy=far[1]-start[1],len=Math.hypot(dx,dy)||1;
          const at=t=>[start[0]+dx*t-dy*2/len*(outgoing?1:-1),start[1]+dy*t+dx*2/len*(outgoing?1:-1)].join(' ');
          const segment='M'+at(outgoing?.12:bus?.94:.5)+'L'+at(outgoing?(bus?.94:.5):.12);
          const dot=svg('circle',{r:2.6,fill:outgoing?'#113982':'#fff',stroke:color,'stroke-width':1,class:'flow-dot'});
          dot.append(svg('animateMotion',{path:segment,dur:Math.max(.8,3-Math.log10(1+speed/1000)*.4)+'s',repeatCount:'indefinite'}));
          g.append(dot);
        }
      }
      g.append(svg('path',{d:path,stroke:'transparent','stroke-width':19}));
      if(bus)g.append(svg('circle',{cx:b[0],cy:b[1],r:5,fill:color,stroke:'white','stroke-width':2}));
      g.append(svg('title',{},edge.source+' → '+edge.network+' · '+edge.health.label+'\n'+measured.map(flowText).join('\n')));
      if(!history)activate(g,()=>choose('edge',edge.edge_id,container),edge.network+' '+edge.health.label+'，查看接口依据');
      drawing.append(g);
    }
    drawing.append(labels);
    for(const [index,node] of layout.nodes.entries()){
      const [x,y]=coords[node.node_id],h=node.health;
      const chosen=!history&&selected?.type==='node'&&selected.id===node.node_id;
      const g=svg('g',{'data-node-id':node.node_id,'data-state':h.state,class:'topology-machine','aria-pressed':chosen});
      g.setAttribute('opacity',!history&&(!matches(node)||(only&&h.state==='healthy'))?.2:1);
      const w=node.node_id==='DEV'?164:140;
      const start=x-w/2;
      if(chosen)g.append(svg('rect',{x:start-5,y:y-34,width:w+10,height:68,rx:19,fill:'#655df5','fill-opacity':.13}));
      g.append(svg('rect',{x:start,y:y-29,width:w,height:58,rx:14,fill:'#fff',stroke:chosen?'#6059db':'#d6deeb','stroke-width':chosen?2:1.3,class:'node-shell'}));
      const compact=/^[A-Za-z0-9]{1,3}$/.test(node.label);
      if(!compact)g.append(svg('text',{x,y:y-40,'text-anchor':'middle',class:'topology-node-name'},node.label.length>13?node.label.slice(0,12)+'…':node.label));
      g.append(deviceIcon(start+26,y,node.node_id==='DEV',h.state));
      g.append(svg('text',{x:start+51,y:y-2,class:'node-name'},compact?node.label:'N'+(index+1)));
      if(node.node_id==='DEV')g.append(svg('text',{x:start+95,y:y-3,class:'dev-label'},'管理端'));
      if(h.state!=='healthy')g.append(svg('text',{x:start+w-18,y:y-2,fill:COLORS[h.state],class:'node-mark'},SYMBOLS[h.state]));
      g.append(svg('text',{x:start+51,y:y+16,class:'topology-address'},node.address));
      const p=h.ping, valid=history||fresh(p);
      const traffic=layout.edges.flatMap(e=>e.endpoints||[]).filter(e=>e.node_id===node.node_id&&e.flow);
      const stats=(valid?'RTT '+(p?.rtt_ms?.toFixed(2)??'—')+' ms · 丢包 '+(p?.loss_pct?.toFixed(2)??'—')+'%':'缺少有效 Ping')+
        (history?'':' · 管理代理运行 '+duration(node.agent_uptime_s))+'\n'+traffic.map(flowText).join('\n');
      g.append(svg('title',{},node.label+' '+node.address+' · '+(history?'历史观测':LABELS[h.state])+' · '+h.reasons.join(' ')+'\n'+stats));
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
    render(data){graph=data;renderAll();},
    highlight(id){
      const match=graph?.nodes.find(n=>n.member_ids.includes(id)||n.node_id===id);
      if(!match)return;
      $('topology-search').value=match.label;
      $('topology-alerts-only').checked=false;
      selected={type:'node',id:match.node_id};view='map';renderAll();
    },
    replay(container,data,i){
      if(!graph)return false;
      const nodes=graph.nodes.map(n=>{
        const point=data.pings.find(s=>s.id===n.device_id)?.points[i];
        const state=!point?.good?'unknown':point.loss===0?'healthy':'warning';
        return {...n,health:{state,ping:{rtt_ms:point?.rtt,loss_pct:point?.loss},
          reasons:[point?.good?'该段有 '+point.good+' 次有效测量':'该段缺少测量']}};
      });
      const edges=graph.edges.map(e=>{
        const endpoints=e.endpoints.map(end=>{
          const series=data.rates.find(s=>s.id===end.interface_id&&s.networks.length===1&&s.networks[0]===e.network);
          const p=series?.points[i];
          return {...end,flow:p?.good?{in_rate_bps:p.rx,out_rate_bps:p.tx}:null};
        });
        const known=endpoints.some(end=>end.flow);
        return {...e,endpoints,health:{state:known?'healthy':'unknown',label:known?'该段有接口速率':'缺少速率'}};
      });
      paint(container,null,{...graph,nodes,edges});return true;
    },
    clear(){
      graph=null;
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
