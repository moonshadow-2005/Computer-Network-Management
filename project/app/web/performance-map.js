// The normal trend controls remain the source of truth for manual ranges,
// refresh and assistant context. Map selections use the same change event.
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const root = byId('performance-map');
  const ping = byId('ping-trend-device'), speed = byId('metric-trend-interface');
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  function svg(tag, attrs, label) {
    const n = document.createElementNS('http://www.w3.org/2000/svg',tag);
    for (const [k,v] of Object.entries(attrs)) n.setAttribute(k,v);
    if (label != null) n.textContent = label;
    return n;
  }
  const has = (select, id) => id && Array.from(select.options).some(o => o.value === id);
  const latest = new Map();
  const small = matchMedia('(max-width:640px)');
  let graph, ports, devices, panel, title, subtitle, board, list, mode, selectedLink;
  const isRate = () => mode === speed;
  const activePort = () => ports.find(p => p.interface_id === speed.value);
  function owner(id) {
    return graph.nodes.find(n => n.member_ids.includes(id));
  }
  function current() {
    return owner(isRate() ? activePort()?.device_id : ping.value);
  }
  function linked() {
    if (!isRate()) return null;
    const edges = graph.edges.filter(e => e.endpoints.some(p => p.interface_id === speed.value));
    return edges.find(e => e.edge_id === selectedLink) || edges[0];
  }
  function choose(value, edge) {
    if (!has(mode,value)) return;
    const clickedMap = board.contains(document.activeElement);
    selectedLink = edge?.edge_id;
    if (mode.value !== value) {
      mode.value = value;
      mode.dispatchEvent(new Event('change', {bubbles:true}));
    } else update();
    if (clickedMap && small.matches && !document.activeElement?.matches(':focus-visible'))
      panel.scrollIntoView({block:'start'});
  }
  const pingIds = node => node.member_ids.filter(id => has(ping,id));
  const portsFor = node => ports.filter(p => node.member_ids.includes(p.device_id));
  const ends = edge => edge.endpoints.filter(p => has(speed,p.interface_id));
  function onNode(node) {
    if (!isRate()) {
      const ids = pingIds(node);
      choose(ids.includes(ping.value) ? ping.value : ids[0]);
      return;
    }
    const available = graph.edges.flatMap(ends).filter(p => p.node_id === node.node_id);
    const best = available.find(p => p.flow) || available[0];
    choose(best?.interface_id || preferredObservation(portsFor(node)));
  }
  function onEdge(edge) {
    const ids = isRate() ? ends(edge).map(p => p.interface_id) :
      graph.nodes.filter(n => [edge.source,edge.target].includes(n.node_id)).flatMap(pingIds);
    // Cycle the ends on repeated clicks. Never combine two interfaces.
    const index = selectedLink === edge.edge_id ? ids.indexOf(mode.value) : -1;
    choose(ids[(index+1)%ids.length],edge);
  }
  function interactive(g, label, enabled, action) {
    g.setAttribute('role','button');
    g.setAttribute('aria-label',label);
    g.setAttribute('aria-disabled',String(!enabled));
    g.setAttribute('tabindex',enabled ? '0' : '-1');
    g.append(svg('title',{},label));
    if (!enabled) return;
    g.addEventListener('click',action);
    g.addEventListener('keydown',e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); action(); }
    });
  }

  // The course has three subnet groups. Geometry is fixed for readability;
  // only the server's observed or inventoried relationships produce lines.
  function draw() {
    const mobile = small.matches, demo = graph.sample;
    const pos = new Map(Object.entries(demo ?
      {'sample-router':[170,48],'sample-host-1':[77,155],'sample-host-2':[263,155]} : mobile ?
      {DEV:[182,25],R1:[92,119],R2:[270,119],R3:[92,190],R4:[270,190],
       R5:[92,269],R6:[266,243],R7:[266,314],R8:[92,397],R9:[268,366],R10:[268,435]} :
      {DEV:[470,26],R1:[77,148],R2:[243,148],R3:[77,267],R4:[243,267],
       R5:[470,148],R6:[389,267],R7:[551,267],R8:[757,148],R9:[665,267],R10:[849,267]}));
    const width = demo ? 340 : mobile ? 340 : 940;
    let height = demo ? 198 : mobile ? 468 : 306;
    for (const n of graph.nodes) if (!pos.has(n.node_id)) {
      pos.set(n.node_id,[width/2,height+30]); height+=65;
    }
    const art = svg('svg',{viewBox:'0 0 '+width+' '+height,role:'group','aria-label':isRate()?'选择接口或连接':'选择时延监测对象'});
    const buses=new Map(),labels=svg('g',{'pointer-events':'none'});
    for (const [i,bus] of graph.buses.entries()) {
      const main=bus.label==='192.168.0.0/24', third=bus.label==='192.168.3.0/29';
      const [x,y]=demo?[170,100]:mobile?(main?[13,268]:third?[177,397]:[161,130+i*53]):
        (main?[470,83]:third?[757,208]:[136+i*176,87]);
      buses.set(bus.bus_id,{x,y,main});
      if(main)art.append(svg('path',{d:mobile?'M270 62H13V397':'M77 83H757',class:'pm-rail'}));
      if(third)art.append(svg('path',{d:mobile?'M177 366V435':'M665 208H849',class:'pm-rail'}));
      if(!mobile || main || demo) {
        const cx=mobile&&main?141:x,cy=mobile&&main?62:y;
        labels.append(svg('rect',{x:cx-63,y:cy-11,width:126,height:22,rx:11,class:'pm-bus'}),
          svg('text',{x:cx,y:cy+4,class:'pm-net'},bus.label));
      }
    }
    for (const edge of graph.edges) {
      if (!pos.has(edge.source)) continue;
      const [x,y]=pos.get(edge.source),bus=buses.get(edge.target);
      let path;
      if (bus) {
        if (mobile && bus.main && edge.source==='DEV') path='M'+x+' '+y+'H13V62';
        else if(mobile && bus.main && edge.source==='R2') path='M'+x+' '+y+'V62';
        else if(mobile && !demo) path='M'+x+' '+y+'H'+bus.x;
        else path='M'+x+' '+y+'V'+bus.y;
      } else {
        const end=pos.get(edge.target);
        if (!end) continue;
        path='M'+x+' '+y+'L'+end.join(' ');
      }
      const available=isRate()?ends(edge).length:graph.nodes.some(n=>[edge.source,edge.target].includes(n.node_id)&&pingIds(n).length);
      const g=svg('g',{class:'pm-edge','data-edge-id':edge.edge_id});
      const caption=edge.source+' — '+(bus?edge.network:edge.target+' · '+edge.network);
      interactive(g,caption+(available?'，选择观测点':'，没有可选样本'),!!available,()=>onEdge(edge));
      g.append(svg('path',{d:path,class:'pm-wire'}),svg('path',{d:path,class:'pm-hit'}));
      if (isRate() && available) {
        const wire = g.querySelector('.pm-wire');
        art.append(g);
        const size=wire.getTotalLength();
        const offset=bus && mobile && !demo && !['DEV','R2'].includes(edge.source) ? 19 : 0;
        const mid=wire.getPointAtLength(Math.min(size,size/2+offset));
        g.append(svg('circle',{class:'pm-joint',cx:mid.x,cy:mid.y,r:6}));
      } else art.append(g);
    }
    art.append(labels);
    for(const node of graph.nodes) {
      const [x,y]=pos.get(node.node_id),enabled=isRate()?portsFor(node).length:pingIds(node).length;
      const g=svg('g',{class:'pm-node','data-node-id':node.node_id,transform:'translate('+x+' '+y+')'});
      interactive(g,node.label+' · '+node.address+(enabled?'':' · 无对应记录'),!!enabled,()=>onNode(node));
      const w=mobile?78:104;
      g.append(svg('rect',{x:-w/2,y:-21,width:w,height:42,rx:10}),
        svg('text',{x:0,y:-3,class:'pm-name'},node.label),
        svg('text',{x:0,y:12,class:'pm-ip'},node.address));
      art.append(g);
    }
    const previous=board.contains(document.activeElement)?document.activeElement.dataset:null;
    board.replaceChildren(art);
    if (previous) {
      const key=previous.nodeId?'nodeId':'edgeId';
      Array.from(board.querySelectorAll('[role="button"]')).find(g=>g.dataset[key]===previous[key])?.focus({preventScroll:true});
    }
  }

  function option(value,label,link) {
    const b=el('button',label,'pm-choice');
    b.type='button';
    b.setAttribute('aria-pressed',String(mode.value===value));
    b.dataset.value=value;
    b.onclick=()=>choose(value,link);
    return b;
  }
  function readings(prefix, row, series) {
    const target=prefix==='ping'?ping:speed;
    const values=series.map(s=>row?trendValue(row,s):null);
    latest.set(target,{id:target.value,when:row?.sampled_at,values});
    if(mode===target) showReading();
  }
  function showReading() {
    const box=panel.querySelector('.pm-reading');
    if (!box) return;
    const record=latest.get(mode);
    box.replaceChildren();
    if(record?.id!==mode.value || !record.when) {
      box.append(el('span',record?.id===mode.value?'所选时段暂无记录':'正在读取样本…','pm-caption'));
      return;
    }
    const when=new Date(record.when);
    const stamp=Number.isFinite(+when)?chartTimestamp.format(when):'时间未知';
    const labels=isRate()?['入方向','出方向']:['往返时延','丢包率'];
    record.values.forEach((v,i)=>{
      const field=el('div');
      const value=v==null?'—':isRate()?formatRate(v):Number(v.toFixed(3))+(i?'%':' ms');
      field.append(el('span',labels[i],'pm-label'),el('b',value));
      box.append(field);
    });
    box.append(el('small','末次采样 · '+stamp));
  }
  function info() {
    const node=current(), edge=linked(), p=activePort();
    const focus=panel.contains(document.activeElement)?document.activeElement.dataset.value:null;
    panel.replaceChildren();
    panel.append(el('span',isRate()?'所选接口':'监测对象','pm-label'));
    const dev=devices.find(d=>d.device_id===ping.value);
    panel.append(el('strong',isRate()?p?.interface_id||'暂无接口':node?.label||ping.value||'暂无对象','pm-selected'));
    if(isRate() && p) {
      panel.append(el('span',[p.description,edge?.network||'未映射到子网'].filter(Boolean).join(' · '),'pm-caption'));
      if(edge) {
        const endpoints=ends(edge);
        const group=el('div',null,'pm-options');
        for (const end of endpoints) group.append(option(end.interface_id,end.node_id+' · '+end.interface_id,edge));
        panel.append(group);
        const chosen=endpoints.find(e=>e.interface_id===p.interface_id);
        panel.append(el('span',chosen?.address||'地址未知','pm-caption'));
      }
      if(node) {
        const choices=portsFor(node).filter(x=>x.interface_id!==p.interface_id);
        if(choices.length) {
          const more=el('details');
          more.append(el('summary',node.label+' 的其他接口 · '+choices.length));
          const group=el('div',null,'pm-options');
          for(const item of choices)group.append(option(item.interface_id,item.interface_id+' · '+(item.description||'—')));
          more.append(group);panel.append(more);
        }
      }
    } else if (!isRate() && dev) {
      panel.append(el('span',dev.address+' · '+dev.device_id,'pm-caption'));
      const ids=node?pingIds(node):[];
      if(ids.length>1) {
        const group=el('div',null,'pm-options');
        for(const id of ids)group.append(option(id,id));
        panel.append(group);
      }
      panel.append(el('span','时延与丢包由 DEV 向所选地址测量。','pm-caption'));
    }
    panel.append(el('div',null,'pm-reading'));
    showReading();
    if(focus)Array.from(panel.querySelectorAll('button')).find(b=>b.dataset.value===focus)?.focus({preventScroll:true});
  }
  function update() {
    if(!mode || !graph) return;
    const id=current()?.node_id, edge=linked();
    for (const g of board.querySelectorAll('[data-node-id]')) {
      const n=graph.nodes.find(entry=>entry.node_id===g.dataset.nodeId);
      const address=!isRate() && n.node_id===id ? devices.find(d=>d.device_id===ping.value)?.address : null;
      g.querySelector('.pm-ip').textContent=address||n.address;
      g.setAttribute('aria-pressed',String(g.dataset.nodeId===id));
      g.classList.toggle('pm-peer',!!edge?.endpoints.some(e=>e.node_id===g.dataset.nodeId));
    }
    for (const g of board.querySelectorAll('[data-edge-id]')) {
      const link=graph.edges.find(e=>e.edge_id===g.dataset.edgeId);
      const active=isRate()?edge===link:link.source===id || link.target===id;
      g.setAttribute('aria-pressed',String(active));
    }
    for(const b of list.querySelectorAll('button')) b.setAttribute('aria-pressed',String(b.dataset.value===mode.value));
    info();
  }
  function redraw() {
    if(!graph) return;
    mode=location.hash==='#performance/rates'?speed:ping;
    root.hidden=!['#performance','#performance/latency','#performance/rates'].includes(location.hash);
    if(root.hidden)return;
    title.textContent=isRate()?'选择链路与接口':'选择监测设备';
    subtitle.textContent=(graph.sample?'构造样例 · ':'')+(isRate()?'点击连线查看速率，点击节点切换接口':'点击节点查看该地址的时延与丢包');
    const open = panel.querySelector('details')?.open;
    draw(); update();
    if(open && panel.querySelector('details')) panel.querySelector('details').open=true;
    // Keep unmapped registrations reachable without assuming a link.
    list.replaceChildren();
    const extra=Array.from(mode.options).filter(o=>o.value&&!(isRate()?owner(ports.find(p=>p.interface_id===o.value)?.device_id):owner(o.value)));
    for(const o of extra) list.append(option(o.value,o.textContent));
    list.parentElement.hidden=!extra.length;
  }
  function clear() {
    graph=null;mode=null;root.hidden=true;
    ping.parentElement.hidden=false;speed.parentElement.hidden=false;
  }
  function render(data, interfaces, inventory) {
    if(!data?.nodes?.length)return clear();
    graph=data; ports=interfaces; devices=inventory;
    if(interfaces.length && interfaces.every(p=>p.data_source==='sample')) {
      const nodes=inventory.filter(d=>d.data_source==='sample').map(d=>({
        node_id:d.device_id,label:({'sample-router':'路由器','sample-host-1':'主机 A','sample-host-2':'主机 B'})[d.device_id]||d.device_id,
        member_ids:[d.device_id],address:d.address
      }));
      if(nodes.length)graph={sample:true,nodes,buses:[{bus_id:'demo',label:'192.0.2.0/24'}],
        edges:[{edge_id:'sample-router:1',source:'sample-router',target:'demo',network:'192.0.2.0/24',
          endpoints:[{interface_id:'sample-router:1',node_id:'sample-router',address:'192.0.2.10'}]}]};
    }
    if(!panel) {
      const head=el('div',null,'pm-head');
      title=el('strong');subtitle=el('span');
      const fold=el('button','收起拓扑','pm-fold');
      fold.type='button';fold.setAttribute('aria-expanded','true');
      fold.onclick=()=>{
        const folded=root.classList.toggle('pm-folded');
        fold.setAttribute('aria-expanded',String(!folded));fold.textContent=folded?'展开拓扑':'收起拓扑';
      };
      head.append(title,subtitle,fold);
      board=el('div',null,'pm-board');panel=el('div',null,'pm-info');
      panel.setAttribute('aria-live','polite');
      const body=el('div',null,'pm-body');body.append(board,panel);
      const more=el('details');list=el('div',null,'pm-options');
      more.append(el('summary','其他观测点'),list);
      root.append(head,body,more);
    }
    ping.parentElement.hidden=true;speed.parentElement.hidden=true;
    redraw();
  }
  for (const select of [ping,speed]) select.addEventListener('change',()=>{if(select===mode)update();});
  window.addEventListener('hashchange',redraw);
  small.addEventListener?.('change',redraw);
  window.NmsPerfMap={render,clear,readings};
})();
