/* Machine-level status graph; SVG uses DOM text nodes, never interpolated HTML. */
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const COLORS = {healthy:'#15803d', warning:'#b77905', critical:'#dc2626', unknown:'#64748b'};
  const LABELS = {healthy:'正常', warning:'告警', critical:'故障', unknown:'未知'};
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
    const box=$('network-pulse');if(!box)return;box.replaceChildren();
    const reachable=graph.nodes.filter(n=>reachability(n).state==='healthy').length;
    const down=graph.nodes.filter(n=>reachability(n).state==='critical').length;
    const unknown=graph.nodes.length-reachable-down;
    const risks=graph.nodes.filter(n=>n.health.risks?.length).length;
    const healthyLinks=graph.edges.filter(e=>e.health.state==='healthy').length;
    for(const [value,title,note,cls] of [
      [reachable,'机器有响应',`${down} 台持续不可达 · ${unknown} 台待确认`,'healthy'],
      [risks,'机器有安全提醒','包含已确认但尚未解除的风险','warning'],
      [`${healthyLinks} / ${graph.edges.length}`,'子网关系观测正常','按对应接口状态判断，不代表流量','neutral']]) {
      const card=el('div','',`pulse-card ${cls}`);card.append(el('strong',String(value)),el('span',title),el('small',note));box.append(card);
    }
    $('network-next-step').textContent=down?`建议先查看 ${down} 台持续不可达机器，点选红色节点核对探测和故障证据。`:unknown?`有 ${unknown} 台机器可达性待确认。先看采样时间；若多台同时缺数据，请到“运行”检查采集。`:`当前 ${reachable} 台机器都有近期响应。`+(graph.counts.warning?'黄色表示仍有待核对事项，请点选机器查看具体接口或安全证据。':'可进入性能页继续查看延迟、丢包和速率。');
  }
  function list() {
    const box=$('machine-list');if(!box)return;box.replaceChildren();
    const priority={critical:0,unknown:1,warning:2,healthy:3};
    const nodes=graph.nodes.filter(n=>matches(n)&&(!$('topology-alerts-only')?.checked||n.health.state!=='healthy'));
    nodes.sort((a,b)=>priority[a.health.state]-priority[b.health.state]||a.label.localeCompare(b.label,undefined,{numeric:true}));
    if(!nodes.length)box.append(el('p','没有匹配的机器。请清除搜索或取消“突出异常与未知”。','empty'));
    for(const node of nodes){
      const h=node.health,r=reachability(node),button=el('button','',`machine-tile ${h.state}`);
      button.type='button';button.setAttribute('data-node-id',node.node_id);button.setAttribute('aria-pressed',String(selected?.type==='node'&&selected.id===node.node_id));
      button.append(el('strong',`${node.label} · ${SYMBOLS[h.state]} ${h.label}`),el('span',node.address),el('span',r.label,'tile-reachability'),el('small',`未恢复事件 ${h.events?.length||0} · 未解除风险 ${h.risks?.length||0}`));
      button.addEventListener('click',()=>choose('node',node.node_id,'machine-list'));box.append(button);
    }
  }
  function activate(element, fn, name) {
    element.setAttribute('tabindex','0');element.setAttribute('role','button');element.setAttribute('aria-label',name);
    element.addEventListener('click',fn);
    element.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();fn();}});
  }
  function row(parent,title,value) {const line=el('p');line.append(el('strong',title+'：'),el('span',String(value??'未知')));parent.append(line);}
  function detail(target) {
    const box=$(target);if(!box)return;box.replaceChildren();
    const item=selected?.type==='node' ? graph.nodes.find(n=>n.node_id===selected.id) : graph.edges.find(e=>e.edge_id===selected?.id);
    if(!item){box.append(el('h3','选择机器，查看下一步'),el('p','点击圆点、连线或机器卡片，这里会显示具体原因与证据。'),el('p','先看是否有响应，再核对接口和安全提醒；黄色并不等于整机掉线。'),el('p','键盘也可操作：Tab 选择，回车打开。'));return;}
    const health=item.health;
    box.append(el('h3',selected.type==='node'?`${item.label} · ${health.label}`:`${item.network} · ${health.label}`));
    for(const reason of health.reasons)box.append(el('p',reason,'topology-reason'));
    if(selected.type==='node'){
      const reach=reachability(item);row(box,'可达性',reach.label);row(box,'判断依据',reach.reason);
      const next=el('div','', 'detail-next-step');next.append(el('strong','建议下一步'));
      next.append(el('p',health.state==='critical'?'先检查管理地址能否访问，再核对下方故障记录。':health.state==='unknown'?'先检查采集是否运行，以及最近样本是否过期。':health.events?.length?'核对异常接口的用途。虚拟网桥未使用时，接口告警不一定影响实验通信。':health.risks?.length?'查看安全风险的观测范围和时间，确认是否仍持续出现。':'可继续到性能页查看延迟、丢包和速率。'));
      const action=el('a',health.state==='unknown'?'检查采集状态 →':health.events?.length?'查看故障与诊断 →':health.risks?.length?'查看安全监测 →':'查看性能趋势 →');
      action.href=health.state==='unknown'?'#operations':health.events?.length?'#fault':health.risks?.length?'#security':'#performance';next.append(action);box.append(next);
      row(box,'管理地址',item.address);
      const technical=el('details');technical.append(el('summary','身份与采样明细'));box.append(technical);
      row(technical,'登记标识',item.member_ids.join('、'));
      row(technical,'测试角色',item.test_roles.length?item.test_roles.join('、'):'无');
      row(technical,'最近 ping',clock(health.ping?.sampled_at)+(fresh(health.ping)?' · 近期真实观测':' · 缺少近期有效观测'));
      row(technical,'丢包 / RTT',health.ping?.query_status==='ok'?`${health.ping.loss_pct}% / ${health.ping.rtt_ms??'未知'} ms`:'未知');
      row(technical,'最近地址观测',clock(health.discovery?.sampled_at)+(fresh(health.discovery)?' · 近期真实观测':' · 缺少近期完整观测'));
      row(technical,'身份依据',item.identity_basis);
      const addresses=health.discovery?.query_status==='ok'?'当前接口地址见配置页':item.addresses.map(a=>a.address).join('、');
      row(technical,'接口地址',addresses);
      const config=el('a','查看接口与地址明细');config.href='#config/addresses';box.append(config);
      for(const event of health.events||[]){const link=el('a',`故障 #${event.event_id} · ${event.type==='interface_oper_down'?'接口运行异常':'连通性异常'}`,'topology-evidence');link.href=`/events/${event.event_id}`;box.append(link);}
      for(const risk of health.risks||[]){const link=el('a',`风险 #${risk.risk_id} · ${typeof window.named==='function'?window.named(risk.rule_id):risk.rule_id.startsWith('tcp_port_scan_')?'入站扫描线索':risk.rule_id==='snmp_common_default_read_access'?'默认 SNMP 凭据可读':risk.rule_id}`,'topology-evidence');link.href=`/risks/${risk.risk_id}`;box.append(link);}
    }else{
      row(box,'怎么看这条线','两端（或共享子网这一支）的接口状态决定颜色。绿线不代表此刻有流量，也不保证端到端通信正常。');
      row(box,'关系性质','同一子网的接口关系，未确认物理直连');
      for(const end of item.endpoints){
        box.append(el('h4',`${end.node_id} · ${end.health.label}`));
        row(box,'接口',end.interface_id);row(box,'地址 / 掩码',`${end.address} / ${end.mask}`);
        row(box,'管理 / 运行',`${({up:'已开启',down:'已关闭'})[end.interface?.admin_status]||'未知'} / ${({up:'运行正常',down:'未运行'})[end.interface?.oper_status]||'未知'}`);
        row(box,'采样时间',clock(end.sampled_at));row(box,'来源',end.data_source==='live'?'真实采集':end.data_source==='sample'?'演示样例':'历史身份清单');
        for(const event of end.health.events||[]){const link=el('a',`查看接口故障 #${event.event_id}`,'topology-evidence');link.href=`/events/${event.event_id}`;box.append(link);}
      }
    }
  }
  function paint(container, detailId) {
    const root=$(container);if(!root)return;root.replaceChildren();
    const coords={DEV:[620,55],R1:[170,325],R2:[380,325],R3:[170,600],R4:[380,600],R5:[700,325],R6:[605,600],R7:[800,600],R8:[1050,325],R9:[955,600],R10:[1150,600]};
    let extra=0;for(const node of graph.nodes)if(!coords[node.node_id])coords[node.node_id]=[120+(extra%5)*240,795+Math.floor(extra++/5)*180];
    const height=extra?905+Math.floor((extra-1)/5)*180:740;
    const drawing=svg('svg',{viewBox:`0 0 1280 ${height}`,role:'group','aria-label':'机器与接口子网状态图'});
    drawing.style.width=`${zoom*100}%`;if(fitted)drawing.style.minWidth='0';
    const captions=svg('g',{'pointer-events':'none'});
    const bands=[[50,245,425,'子网 1 · R1—R4'],[530,245,345,'子网 2 · R5—R7'],[900,245,340,'子网 3 · R8—R10']];
    for(const [x,y,w,title] of bands){drawing.append(svg('rect',{x,y,width:w,height:460,rx:20,fill:'#f8fafc',stroke:'#e2e8f0'}));captions.append(svg('text',{x:x+20,y:y+32,class:'topology-zone'},title));}
    const buses={};
    for(const [i,bus] of graph.buses.entries()){
      const isMain=bus.label==='192.168.0.0/24', isThird=bus.label==='192.168.3.0/29';
      const b=isMain?{x:170,y:180,w:880}:isThird?{x:955,y:460,w:195}:{x:70,y:710+i*25,w:1140};buses[bus.bus_id]=b;
      drawing.append(svg('rect',{x:b.x,y:b.y-5,width:b.w,height:10,rx:5,fill:'#e2e8f0',stroke:'#94a3b8'}));captions.append(svg('text',{x:b.x+b.w/2,y:b.y-18,'text-anchor':'middle',class:'topology-network'},`${bus.label} · 共享子网`));
    }
    const matchIds=new Set(graph.nodes.filter(matches).map(n=>n.node_id));
    const alertOnly=$('topology-alerts-only')?.checked;
    for(const edge of graph.edges){
      const a=coords[edge.source],bus=buses[edge.target],b=coords[edge.target]||(bus?[Math.max(bus.x,Math.min(a?.[0]||bus.x,bus.x+bus.w)),bus.y]:null);
      if(!a||!b)continue;
      const g=svg('g',{'data-edge-id':edge.edge_id,'data-state':edge.health.state,class:'topology-link'});
      const faded=(!matchIds.has(edge.source)&&!matchIds.has(edge.target))||(alertOnly&&edge.health.state==='healthy');g.setAttribute('opacity',faded?.15:1);
      const chosen=selected?.type==='edge'&&selected.id===edge.edge_id;
      g.append(svg('line',{x1:a[0],y1:a[1],x2:b[0],y2:b[1],stroke:COLORS[edge.health.state],'stroke-width':chosen?7:4,'stroke-dasharray':edge.health.state==='unknown'?'8 6':'none'}));
      g.append(svg('line',{x1:a[0],y1:a[1],x2:b[0],y2:b[1],stroke:'transparent','stroke-width':22}));
      g.append(svg('title',{},`${edge.source} → ${edge.target} · ${edge.health.label} · ${edge.network}`));
      if(!bus){const x=(a[0]+b[0])/2,y=(a[1]+b[1])/2;g.append(svg('text',{x,y:y-13,'text-anchor':'middle',class:'topology-edge-label'},edge.network.replace('192.168.','')));}
      activate(g,()=>choose('edge',edge.edge_id,container),`${edge.network} ${edge.health.label}，查看接口依据`);drawing.append(g);
    }
    drawing.append(captions);
    for(const [index,node] of graph.nodes.entries()){
      const [x,y]=coords[node.node_id],h=node.health;
      const g=svg('g',{'data-node-id':node.node_id,'data-state':h.state,class:'topology-machine'});
      g.setAttribute('opacity',!matches(node)||(alertOnly&&h.state==='healthy')?.2:1);
      if(selected?.type==='node'&&selected.id===node.node_id)g.append(svg('circle',{cx:x,cy:y,r:43,fill:'none',stroke:'#0f172a','stroke-width':2}));
      g.append(svg('circle',{cx:x,cy:y,r:34,fill:COLORS[h.state],stroke:'#fff','stroke-width':4}));
      const compact=/^[A-Za-z0-9]{1,3}$/.test(node.label);
      if(!compact){
        const label=node.label.length>13?node.label.slice(0,12)+'…':node.label;
        g.append(svg('text',{x,y:y-51,'text-anchor':'middle',class:'topology-node-name'},label));
      }
      g.append(svg('text',{x,y:y+6,'text-anchor':'middle',fill:'#fff','font-size':18,'font-weight':700},compact?node.label:'N'+(index+1)));
      g.append(svg('circle',{cx:x+28,cy:y-27,r:12,fill:'#fff',stroke:COLORS[h.state],'stroke-width':2}),svg('text',{x:x+28,y:y-22,'text-anchor':'middle',fill:COLORS[h.state],'font-size':17,'font-weight':700},SYMBOLS[h.state]));
      g.append(svg('text',{x,y:y+58,'text-anchor':'middle',class:'topology-address'},node.address),svg('text',{x,y:y+80,'text-anchor':'middle',class:'topology-node-status'},h.label+(node.test_roles.length?' · 测试角色':'')));
      g.append(svg('title',{},`${node.label} ${node.address} ${h.label}：${h.reasons.join('；')}`));
      activate(g,()=>choose('node',node.node_id,container),`${node.label} ${node.address} ${h.label}，查看详情`);drawing.append(g);
    }
    root.append(drawing);detail(detailId);
  }
  function renderAll(){if(!graph)return;
    const focus=document.activeElement,focusNode=focus?.getAttribute?.('data-node-id'),focusEdge=focus?.getAttribute?.('data-edge-id');
    const focusOwner=['machine-topology','topology-diagram','machine-list'].find(id=>$(id)?.contains?.(focus));
    paint('machine-topology','machine-detail');paint('topology-diagram','topology-detail');pulse();list();
    $('machine-topology').hidden=view==='list';$('machine-list').hidden=view!=='list';$('topology-map-tools').hidden=view==='list';
    $('topology-view-map')?.setAttribute('aria-pressed',String(view==='map'));$('topology-view-list')?.setAttribute('aria-pressed',String(view==='list'));
    const count=graph.counts;$('machine-summary').textContent=`${graph.machine_count} 个机器节点 · ${graph.registered_address_count} 条管理地址登记 · 正常 ${count.healthy} / 告警 ${count.warning} / 故障 ${count.critical} / 未知 ${count.unknown}`;
    const found=($('topology-search')?.value||'').trim();
    const countMatches=graph.nodes.filter(n=>matches(n)&&(!$('topology-alerts-only')?.checked||n.health.state!=='healthy')).length;
    if($('topology-search-note'))$('topology-search-note').textContent=found||$('topology-alerts-only')?.checked?`匹配 ${countMatches} / ${graph.nodes.length} 台机器。`+(countMatches?'网络图高亮匹配项，机器列表只展示匹配项。':'请修改搜索词或清除筛选。'):'点选机器或连线查看依据。机器列表更适合小屏幕；适应全图可一次看全拓扑。';
    if(focusOwner&&(focusNode||focusEdge)){const attr=focusNode?'data-node-id':'data-edge-id';Array.from($(focusOwner).querySelectorAll(`[${attr}]`)).find(e=>e.getAttribute(attr)===(focusNode||focusEdge))?.focus({preventScroll:true});}
  }
  window.NmsTopology={render(data){graph=data;renderAll();},clear(){graph=null;for(const id of ['machine-topology','topology-diagram','machine-detail','topology-detail','machine-list','network-pulse'])$(id)?.replaceChildren();if($('network-next-step'))$('network-next-step').textContent='暂时无法读取状态，请刷新重试或检查采集服务。';if($('machine-summary'))$('machine-summary').textContent='拓扑读取失败，状态未知，请刷新重试。';if($('topology-search-note'))$('topology-search-note').textContent='';},getSelection(){return selected;}};
  document.addEventListener('DOMContentLoaded',()=>{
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
