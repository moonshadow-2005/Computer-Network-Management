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
  const client=byId('iperf-client'), server=byId('iperf-server');
  const isTest=()=>!!client && mode===client;
  let next=client, inventoryGraph, observationGraph;
  const latest = new Map();
  const small = matchMedia('(max-width:640px)');
  let graph, ports, devices, panel, title, subtitle, board, list, mode, selectedLink;
  let capacityLabel;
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
  const portsFor = node => (ports||[]).filter(p => node.member_ids.includes(p.device_id));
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
  function draw(board, graph, picker) {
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
    const art = svg('svg',{viewBox:'0 0 '+width+' '+height,role:'group','aria-label':picker?.label || (isRate()?'选择接口或连接':'选择时延监测对象')});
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
      const available=picker ? picker.edge?.(edge) : isRate()?ends(edge).length:graph.nodes.some(n=>[edge.source,edge.target].includes(n.node_id)&&pingIds(n).length);
      const g=svg('g',{class:'pm-edge','data-edge-id':edge.edge_id});
      const caption=edge.source+' — '+(bus?edge.network:edge.target+' · '+edge.network);
      interactive(g,caption+(available?'，选择观测点':'，没有可选样本'),!!available,()=>picker ? picker.selectEdge(edge) : onEdge(edge));
      g.append(svg('path',{d:path,class:'pm-wire'}),svg('path',{d:path,class:'pm-hit'}));
      if ((picker || isRate()) && available) {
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
      const [x,y]=pos.get(node.node_id),enabled=picker ? picker.node(node) : isRate()?portsFor(node).length:pingIds(node).length;
      const g=svg('g',{class:'pm-node','data-node-id':node.node_id,transform:'translate('+x+' '+y+')'});
      const address=picker?.address?.(node)||node.address;
      interactive(g,node.label+' · '+address+(enabled?'':' · '+(picker?.reason?.(node)||'不可选')),!!enabled,()=>picker ? picker.selectNode(node) : onNode(node));
      const w=mobile?78:104;
      g.append(svg('rect',{x:-w/2,y:-21,width:w,height:42,rx:10}),
        svg('text',{x:0,y:-3,class:'pm-name'},node.label),
        svg('text',{x:0,y:12,class:'pm-ip'},address));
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
  function portOption(port, name, edge) {
    const b = option(port.interface_id, name, edge);
    if (capacityLabel) {
      const row = ports.find(item => item.interface_id === port.interface_id);
      if (row) {
        const known = row.effective_reference_bps > 0;
        b.append(el('small', capacityLabel(row), known ? 'pm-speed' : 'pm-speed-missing'));
      }
    }
    return b;
  }
  function loading(prefix) {
    const target=prefix==='ping'?ping:speed;
    latest.delete(target);
    if(mode===target)showReading();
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
        for (const end of endpoints) group.append(portOption(end,end.node_id+' · '+end.interface_id,edge));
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
          for(const item of choices)group.append(portOption(item,item.interface_id+' · '+(item.description||'—')));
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
  // Only the form submission can start a transfer. A selected peer can
  // become the sender in one click without leaving a same-host pair.
  const testHost = n => n.test_roles?.find(id=>has(client,id) && has(server,id));
  const allowed = (select,id) => !!id && Array.from(select.options).some(o=>o.value===id && !o.disabled);
  const testPicker = {
    label:'选择测速发送端和接收端',
    reason:n=>!testHost(n)?'未配置测速主机':client.disabled?'无法确认测速授权':'未获测速授权',
    node:n=>allowed(next,testHost(n)),
    address:n=>devices.find(d=>d.device_id===testHost(n))?.address,
    selectNode(n) {
      const id=testHost(n);
      if(!allowed(next,id))return;
      const other=next===client?server:client;
      if(other.value===id)other.value=next.value;
      next.value=id;
      next=other;
      update();
    }
  };
  function testInfo() {
    const focus=panel.contains(document.activeElement)?document.activeElement.dataset.slot:null;
    for(const g of board.querySelectorAll('[data-node-id]')) {
      const n=graph.nodes.find(n=>n.node_id===g.dataset.nodeId), id=testHost(n);
      const role=id && id===client.value?'client':id && id===server.value?'server':'';
      g.dataset.role=role;
      g.setAttribute('aria-pressed',String(!!role));
      g.querySelector('.pm-name').textContent=n.label+(role==='client'?' · 发':role==='server'?' · 收':'');
    }
    panel.replaceChildren();
    const heading=el('strong',next===client?'点选发送端':'点选接收端','pm-label');
    panel.append(heading);
    function slot(field,role) {
      const id=field.value;
      const b=el('button',null,'pm-slot');
      b.type='button';b.dataset.slot=role;b.setAttribute('aria-pressed',String(field===next));
      b.append(el('strong',role+' · '+(owner(id)?.label||'未选择')),
        el('span',devices.find(d=>d.device_id===id)?.address||id||'—'));
      b.onclick=()=>{next=field;testInfo();};
      return b;
    }
    const swap=el('button','⇅ 交换方向','pm-swap');
    swap.type='button';swap.dataset.slot='swap';
    swap.disabled=!allowed(client,server.value)||!allowed(server,client.value);
    swap.onclick=()=>{
      if(swap.disabled)return;
      [client.value,server.value]=[server.value,client.value];
      update();
    };
    panel.append(slot(client,'发送端'),swap,slot(server,'接收端'));
    const blocked=graph.nodes.filter(n=>testHost(n)&&!allowed(client,testHost(n))).map(n=>n.label);
    if(client.disabled)panel.append(el('span','无法确认测速授权，请刷新数据。','pm-caption'));
    else if(blocked.length)panel.append(el('span',blocked.join('、')+' 未获测速授权','pm-caption'));
    if(graph.nodes.some(n=>!testHost(n)))panel.append(el('span','其余灰色节点未配置测速主机。','pm-caption'));
    if(focus)Array.from(panel.querySelectorAll('button')).find(b=>b.dataset.slot===focus)?.focus({preventScroll:true});
  }
  function update() {
    if(!mode || !graph) return;
    if(isTest())return testInfo();
    const id=current()?.node_id, edge=linked();
    for (const g of board.querySelectorAll('[data-node-id]')) {
      const n=graph.nodes.find(entry=>entry.node_id===g.dataset.nodeId);
      const address=!isRate() && n.node_id===id ? devices.find(d=>d.device_id===ping.value)?.address : null;
      const ip=g.querySelector('.pm-ip');
      if(ip.textContent!==(address||n.address)){
        ip.textContent=address||n.address;
        const label=n.label+' · '+ip.textContent;
        g.setAttribute('aria-label',label);
        g.querySelector('title').textContent=label;
      }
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
    const test=location.hash==='#performance/iperf' && client && server;
    mode=test?client:location.hash==='#performance/rates'?speed:ping;
    graph=test?inventoryGraph:observationGraph;
    root.classList.toggle('pm-test',!!test);
    root.hidden=!test && !['#performance','#performance/latency','#performance/rates'].includes(location.hash);
    if(root.hidden)return;
    if(test) {
      title.textContent='选择测速方向';
      const hosts=graph.nodes.filter(testPicker.node).map(n=>n.label);
      subtitle.textContent=hosts.length===2
        ? '仅 '+hosts.join(' 和 ')+' 获准测速，可交换方向。灰色节点不可选。'
        : client.disabled?'暂时无法确认授权，测速不可用。'
        : hosts.length<2?'可用测速主机不足两台。':'点选已授权的测速主机，点击开始测试后才会传输。';
      draw(board,graph,testPicker);
      list.parentElement.hidden=true;
      testInfo();
      return;
    }
    title.textContent=isRate()?'选择链路与接口':'选择监测设备';
    subtitle.textContent=(graph.sample?'构造样例 · ':'')+(isRate()?'点击连线查看速率，点击节点切换接口':'点击节点查看该地址的时延与丢包');
    const open = panel.querySelector('details')?.open;
    draw(board,graph); update();
    if(open && panel.querySelector('details')) panel.querySelector('details').open=true;
    // Keep unmapped registrations reachable without assuming a link.
    list.replaceChildren();
    const extra=Array.from(mode.options).filter(o=>o.value&&!(isRate()?owner(ports.find(p=>p.interface_id===o.value)?.device_id):owner(o.value)));
    for(const o of extra) list.append(option(o.value,o.textContent));
    list.parentElement.hidden=!extra.length;
  }
  function clear() {
    graph=null;mode=null;root.hidden=true;
    inventoryGraph=observationGraph=null;
    if(sender){sender.value=receiver.value='';drawPairs?.();}
    if(client && server)client.parentElement.hidden=server.parentElement.hidden=false;
    refreshFilters();
    ping.parentElement.hidden=false;speed.parentElement.hidden=false;
  }
  function render(data, interfaces, inventory, formatCapacity) {
    if(!data?.nodes?.length)return clear();
    capacityLabel = formatCapacity;
    inventoryGraph=graph=data; ports=interfaces; devices=inventory;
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
    observationGraph=graph;
    setupPairs();
    if(client && server)client.parentElement.hidden=server.parentElement.hidden=true;
    ping.parentElement.hidden=true;speed.parentElement.hidden=true;
    refreshFilters();
    redraw();
  }
  for (const select of [ping,speed]) select.addEventListener('change',()=>{if(select===mode)update();});
  window.addEventListener('hashchange',redraw);
  small.addEventListener?.('change',redraw);
  // Accounting pickers use their own result set and never change a trend or test.
  const bindings=new Map();
  function refreshFilters() {
    for(const [host,b] of bindings) {
      if(host.isConnected)b.render();
      else {b.observer.disconnect();bindings.delete(host);}
    }
  }
  function bindFilters(host,first,peer) {
    if(!host || !first || bindings.has(host))return;
    const inputs=[first,peer].filter(Boolean);
    const container=s=>s.parentElement?.tagName==='LABEL'?s.parentElement:s;
    const route=host.id==='pair-picker';
    const field=host.id==='traffic-picker';
    const change=(s,value)=>{
      s.value=value;
      s.dispatchEvent(new Event('change',{bubbles:true}));
    };
    function renderFilter() {
      const data=observationGraph;
      const keys=new Set(Array.from(first.options,o=>o.value).filter(Boolean));
      const byPort=ports?.some(p=>keys.has(p.interface_id));
      const choices=n=>byPort?portsFor(n).map(p=>p.interface_id).filter(id=>keys.has(id)):
        [n.node_id,...n.member_ids].filter(id=>keys.has(id));
      const usable=data?.nodes.some(n=>choices(n).length);
      for(const input of inputs)container(input).classList.toggle('pm-replaced',!!usable);
      host.hidden=!usable;
      if(!usable){host.replaceChildren();return;}
      const selected=first.value;
      const node=data.nodes.find(n=>choices(n).includes(selected));
      const second=peer?.value;
      const map=el('div',null,'pm-board'), info=el('div',null,'pm-info');
      const layout=el('div',null,'pm-body');
      const control=(name,fn,pressed=false)=>{
        const button=el('button',name,'pm-choice');
        button.type='button';button.onclick=fn;
        button.setAttribute('aria-pressed',String(pressed));return button;
      };
      const pick=id=>{
        if(peer && selected && id!==selected && has(peer,id))change(peer,second===id?'':id);
        else change(first,id===selected&&!field?'':id);
      };
      const optionsFor=e=>e.endpoints.map(p=>p.interface_id).filter(id=>keys.has(id));
      const picker={
        label:byPort?'选择计费接口':peer?'选择计费网元对':'选择计费设备',
        node:n=>choices(n).length,
        address:n=>route?devices.find(d=>d.device_id===choices(n)[0])?.address:null,
        edge:e=>byPort && optionsFor(e).length,
        selectEdge(e){
          const ids=optionsFor(e);
          change(first,ids[(ids.indexOf(selected)+1)%ids.length]);
        },
        selectNode(n){
          const ids=choices(n);
          if(byPort) {
            const end=data.edges.flatMap(e=>e.endpoints).find(p=>ids.includes(p.interface_id));
            change(first,end?.interface_id||ids[0]);
          } else pick(ids[0]);
        }
      };
      draw(map,data,picker);
      for(const g of map.querySelectorAll('[data-node-id]')) {
        const n=data.nodes.find(n=>n.node_id===g.dataset.nodeId);
        g.setAttribute('aria-pressed',String(n===node));
        g.classList.toggle('pm-peer',!!second && choices(n).includes(second));
        if(route && (node===n || (second && choices(n).includes(second))))
          g.querySelector('.pm-name').textContent=n.label+(node===n?' · 发':' · 收');
      }
      for(const g of map.querySelectorAll('[data-edge-id]')) {
        const edge=data.edges.find(e=>e.edge_id===g.dataset.edgeId);
        const pair=peer && second && [edge.source,edge.target].includes(node?.node_id) &&
          [edge.source,edge.target].some(id=>choices(data.nodes.find(n=>n.node_id===id)||{member_ids:[]}).includes(second));
        g.setAttribute('aria-pressed',String(!!(byPort?optionsFor(edge).includes(selected):pair)));
      }
      info.append(el('span',byPort?'点击连线选择接口':route?'点击发送端，再选接收端':peer?'点击节点，再选对端':'点击节点筛选计费对象','pm-caption'),
        el('strong',selected?(selected+(second?(route?' → ':' ↔ ')+second:'')):'全部对象','pm-selected'));
      if(selected && byPort) {
        const edge=data.edges.find(e=>optionsFor(e).includes(selected));
        const port=ports.find(p=>p.interface_id===selected);
        info.append(el('span',[port?.description,edge?.network].filter(Boolean).join(' · '),'pm-caption'));
        if(edge) {
          const buttons=el('div',null,'pm-options');
          for(const id of optionsFor(edge))buttons.append(control(id,()=>change(first,id),id===selected));
          info.append(buttons);
        }
      }
      if(route && second)info.append(control('⇄ 交换方向',()=>{
        first.value=second;change(peer,selected);
      }));
      if(!field && selected)info.append(control('显示全部',()=>change(first,'')));
      const options=Array.from(first.options).filter(o=>o.value);
      const mapped=new Set(data.nodes.flatMap(choices));
      function extraOptions(title,items) {
        if(!items.length)return;
        const more=el('details'),group=el('div',null,'pm-options');
        more.append(el('summary',title),group);
        for(const o of items)group.append(control(o.textContent,()=>pick(o.value),o.value===selected));
        info.append(more);
      }
      if(byPort && node)extraOptions('本机接口',options.filter(o=>choices(node).includes(o.value)));
      extraOptions(byPort?'其他接口':'其他对象',options.filter(o=>!mapped.has(o.value)));
      layout.append(map,info);
      const previous=host.contains(document.activeElement)?document.activeElement.dataset:null;
      host.replaceChildren(layout);
      if(previous && (previous.nodeId || previous.edgeId)) {
        const key=previous.nodeId?'nodeId':'edgeId';
        Array.from(map.querySelectorAll('[role="button"]')).find(g=>g.dataset[key]===previous[key])?.focus({preventScroll:true});
      }
    }
    const observer=new MutationObserver(renderFilter);
    for(const select of inputs) {
      observer.observe(select,{childList:true});
      select.addEventListener('change',renderFilter);
    }
    bindings.set(host,{render:renderFilter,observer});renderFilter();
  }
  // Pair accounting filters retained tests, independently of today's live test permissions.
  const pairHost=byId('pair-picker');
  let sender,receiver,drawPairs;
  function setupPairs(){
    if(!pairHost || !observationGraph)return;
    if(!sender){
      sender=el('select');receiver=el('select');
      sender.onchange=()=>{receiver.value='';drawPairs?.();};
      receiver.onchange=()=>drawPairs?.();
    }
    const ids=observationGraph.sample?devices.filter(d=>d.device_id.startsWith('sample-host-')).map(d=>d.device_id):
      observationGraph.nodes.flatMap(n=>n.test_roles||[]);
    const from=sender.value,to=receiver.value;
    for(const field of [sender,receiver]){
      const value=field.value;
      field.replaceChildren(new Option('全部',''),...ids.map(id=>new Option(id,id)));
      if(ids.includes(value))field.value=value;
    }
    if(!sender.value)receiver.value='';
    if(from!==sender.value || to!==receiver.value)drawPairs?.();
    bindFilters(pairHost,sender,receiver);
  }
  function pairs(items,paint){
    drawPairs=items && (()=>{
      const filtered=items.filter(r=>(!sender?.value || sender.value===r.client_device_id) &&
        (!receiver?.value || receiver.value===r.server_device_id));
      paint(filtered);
    });
    drawPairs?.();
  }
  small.addEventListener?.('change',refreshFilters);
  const traffic=byId('traffic-interface');
  if(traffic)bindFilters(byId('traffic-picker'),traffic);

  window.NmsPerfMap={render,clear,readings,loading,bindFilters,pairs,
    permissionsChanged(){if(isTest())redraw();}};
})();
