// Directional traffic reports and local, exact-decimal tariff estimates.
(() => {
  'use strict';
  const GB=1000000000n, SCALE=10000n;
  const collate=new Intl.Collator('zh-CN',{numeric:true});
  const sum=(rows,field)=>rows.reduce((n,r)=>n+BigInt(r[field]),0n);
  const descending=(a,b)=>a.bytes===b.bytes?0:a.bytes>b.bytes?-1:1;
  function fixed(value, digits){
    const match=/^(\d{1,12})(?:\.(\d+))?$/.exec(String(value));
    if(!match||match[2]?.length>digits)throw Error('请使用非负数，整数最多 12 位，小数最多 '+digits+' 位。');
    return BigInt(match[1]+(match[2]||'').padEnd(digits,'0'));
  }
  const money=n=>'¥'+(n/SCALE)+'.'+String(n%SCALE).padStart(4,'0');
  function tariff({price,free,limit,extra,budget}){
    const base=fixed(price,4), allowance=fixed(free||0,9);
    const threshold=limit?fixed(limit,9):null;
    if((threshold!==null)!==Boolean(extra))throw Error('请同时填写第一档用量和第二档单价，或将两项都留空。');
    if(threshold===0n)throw Error('第一档用量需大于 0 GB。');
    const premium=extra?fixed(extra,4):0n, cap=budget?fixed(budget,4):null;
    return bytes=>{
      const used=bytes>allowance?bytes-allowance:0n;
      const second=threshold!==null&&used>threshold?used-threshold:0n;
      const first=used-second;
      const charge=(first*base+second*premium+GB/2n)/GB;
      return {first,second,free:bytes-used,charge,over:cap!==null&&charge>cap};
    };
  }
  function estimate(bytes,price){
    if(!price)return '未计价';
    try{return money(tariff({price})(bytes).charge);}catch{return '单价无效';}
  }
  function period(key,t){
    const day=86400000,offset=8*3600000;
    const today=Math.floor((t+offset)/day)*day-offset, d=new Date(today+offset);
    const month=n=>Date.UTC(d.getUTCFullYear(),d.getUTCMonth()+n,1)-offset;
    const week=today-((d.getUTCDay()+6)%7)*day;
    switch(key){
      case 'today': return [today,t];
      case 'yesterday': return [today-day,today];
      case 'week': return [week,t];
      case 'lastWeek': return [week-7*day,week];
      case 'month': return [month(0),t];
      case 'lastMonth': return [month(-1),month(0)];
      case 'sample': return [Date.parse('2026-10-13T08:59:45Z'),Date.parse('2026-10-13T09:00:45Z')];
      default:return [t-Number(key)*3600000,t];
    }
  }
  // Keep fractional seconds as decimal digits, matching the server. Date.parse
  // alone drops sub-millisecond precision and rolls 30 February into March.
  function flowTime(s){
    function parts(seconds,digits=''){
      let n=digits.length;
      while(n&&digits[n-1]==='0')n--;
      return [seconds,digits.slice(0,n)];
    }
    if(/^\d{13}$/.test(s))return parts(Number(s.slice(0,10)),s.slice(10));
    const m=/^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)(?::(\d\d)(?:\.(\d+))?)?(?:Z|([+-](?:[01]\d|2[0-3]))(?::?([0-5]\d))?)$/.exec(s);
    if(!m||m[1].startsWith('0000'))return null;
    const wall=m[1]+'T'+m[2]+':'+(m[3]||'00'), check=Date.parse(wall+'Z');
    if(!Number.isFinite(check)||new Date(check).toISOString().slice(0,19)!==wall)return null;
    const zone=(m[5]||'+00')+':'+(m[6]||'00');
    return parts(Date.parse(wall+zone)/1000,m[4]);
  }
  const compareTime=(a,b)=>a[0]-b[0]||(a[1]===b[1]?0:a[1]<b[1]?-1:1);
  // These controls submit via a button, so the browser does not enforce
  // step=1. Never truncate either boundary before applying the time filter.
  function billingWindow(start,end){
    const a=flowTime(start+'+08:00'),b=flowTime(end+'+08:00');
    if(!a||!b||a[1]||b[1])throw Error('请填写有效的北京时间，精确到整秒。');
    if(a[0]>=b[0])throw Error('结束时间应晚于开始时间。');
    if(b[0]-a[0]>31*86400)throw Error('请选择不超过 31 天的时段。');
    const iso=t=>new Date(1000*t[0]).toISOString().slice(0,19)+'Z';
    const from=iso(a),to=iso(b);
    if(from.startsWith('0000'))throw Error('请选择有效年份。');
    return {from,to};
  }
  function localFlows(text,from,to){
    const lines=text.trim().split(/\r?\n/);
    const fields=lines.shift().split(',').map(s=>s.trim().toLowerCase());
    const keys=[['start','flowstartmilliseconds'],['end','flowendmilliseconds'],
      ['src','sourceipv4address','sourceipv6address'],['dst','destinationipv4address','destinationipv6address'],['bytes','octetdeltacount']];
    const indices=keys.map(opts=>fields.findIndex(k=>opts.includes(k)));
    if(keys.some(opts=>fields.filter(k=>opts.includes(k)).length!==1)||fields.filter(k=>k==='flow_id').length>1)
      throw Error('请检查 CSV 表头，需要 start,end,src,dst,bytes 五列，可附 flow_id。');
    const id=fields.indexOf('flow_id'),seen=new Map(),pairs=new Map(),low=flowTime(from),high=flowTime(to);
    if(!low||!high||compareTime(low,high)>=0)throw Error('请填写有效时间，结束应晚于开始。');
    const counts={invalid:0,duplicate:0,outside:0,internal:0,used:0};
    for(const line of lines){
      const values=line.split(',').map(s=>s.trim());
      const [start,end,src,dst,n]=indices.map(i=>values[i]||'');
      const a=flowTime(start),b=flowTime(end),uid=values[id];
      if(values.length!==fields.length||!a||!b||compareTime(a,b)>0||!/^\d{1,24}$/.test(n)||
          ![src,dst].every(v=>/^[a-z0-9_:.-]{1,80}$/i.test(v))||(id>=0&&(!uid||uid.length>128))){counts.invalid++;continue;}
      const duplicate=id>=0&&seen.has(uid);
      if(id>=0){
        const row=[start,end,src,dst,n].join(',');
        if(duplicate&&seen.get(uid)!==row)throw Error('同一个 flow_id 对应不同内容，已停止统计。请检查导出记录。');
        seen.set(uid,row);
      }
      if(compareTime(a,low)<0||compareTime(a,high)>=0||compareTime(b,high)>0){counts.outside++;continue;}
      if(duplicate){counts.duplicate++;continue;}
      if(src===dst){counts.internal++;continue;}
      const key=src+','+dst;
      const r=pairs.get(key)||{src,dst,bytes:0n,samples:0};
      r.bytes+=BigInt(n);r.samples++;pairs.set(key,r);counts.used++;
    }
    return {from,to,kind:'file',source:'local',items:[...pairs.values()],counts,has_ids:id>=0,
      note:'仅在本页按源和目的标识统计，不上传文件。请确认导出已去重并做过必要的采样修正。'};
  }
  function directions(items){
    const pairs=new Map();
    for(const row of items){
      if(row.bytes==null)continue;
      const key=JSON.stringify([row.src,row.dst]);
      const item=pairs.get(key)||{src:row.src,dst:row.dst,bytes:0n,records:[]};
      item.bytes+=BigInt(row.bytes);item.records.push(row);pairs.set(key,item);
    }
    return [...pairs.values()].sort(descending);
  }
  function matchPair(rows,first,second){
    return rows.filter(r=>(!first||r.src===first||r.dst===first)&&(!second||r.src===second||r.dst===second));
  }
  function billGroups(d,group,way){
    const interfaces=d.kind==='interfaces',byDevice=interfaces&&group==='device',by=new Map();
    for(const r of d.items){
      const name=interfaces?(group==='port'?r.interface:r.device):r.src;
      if(!by.has(name)){
        const indices=byDevice&&d.course_indices?.[name];
        const mapped=Array.isArray(indices)&&indices.length?new Map(indices.map(i=>[i,0])):null;
        by.set(name,{name,mapped,bytes:0n,n:0,good:0,covered:0,allCovered:0,eligible:0,virtual:0,down:0});
      }
      const g=by.get(name), seconds=r.covered||0;
      g.n++;g.allCovered+=seconds;
      if(g.mapped){
        // The same ifIndex can appear under multiple registered aliases.
        // Keep the longest individual observation, never add their durations.
        if(g.mapped.has(r.if_index))g.mapped.set(r.if_index,Math.max(g.mapped.get(r.if_index),seconds));
      }else{
        const reason=byDevice&&!BigInt(r.inbound??0)&&!BigInt(r.outbound??0)?r.device_coverage_exclusion:null;
        if(reason==='idle_virtual')g.virtual++;
        else if(reason==='admin_down')g.down++;
        else {g.eligible++;g.covered+=seconds;}
      }
      if(interfaces? r.outbound==null||r.inbound==null : r.bytes==null)continue;
      g.bytes+=interfaces?((way==='in'?0n:BigInt(r.outbound))+(way==='out'?0n:BigInt(r.inbound))):BigInt(r.bytes);
      g.good++;
    }
    for(const g of by.values())if(g.mapped){
      g.eligible=g.mapped.size;
      for(const seconds of g.mapped.values())g.covered+=seconds;
    }
    return [...by.values()].sort(descending);
  }
  function averageCoverage(row,duration,all=false){
    const n=all?row.n:row.eligible,covered=all?row.allCovered:row.covered;
    return n?(100*covered/(n*duration)).toFixed(2)+'%':'无适用接口';
  }
  function deviceCoverageNote(rows){
    const notes=[];
    if(rows.some(r=>r.mapped))notes.push('课程口按 2026-11-17 核对的接口编号平均，缺测按零秒计，同编号多条记录取最长覆盖。');
    if(rows.some(r=>!r.mapped))notes.push('无课程口映射时，从平均值中排除未观测到收发流量的回环或虚拟口（'+
      sum(rows,'virtual')+' 个）和期内状态记录均为管理、运行关闭的接口（'+sum(rows,'down')+' 个）。其他缺测接口按零秒计。');
    return notes.join('')+'全口覆盖和观测用量均保留全部接口。';
  }
  function comparison(row){
    if(row.comparison==='aligned'&&row.difference_bytes!=null)
      return '两端时段一致，发送减接收为 '+row.difference_bytes+' B。计数差不能直接换算丢包率。';
    if(row.comparison==='missing')return '对端缺测，暂时无法对账。';
    return '两端时段错开或有缺口，暂不计算差额。';
  }
  function archiveLines(archive){
    const batch=archive.latest;
    const when=archive.in_memory?'本次回放':'最近一次导入';
    const parts=[when+'共 '+batch.packets+' 份报文，新增 '+batch.added+' 条，重复 '+batch.duplicates+
      ' 条，未获准或未知端点 '+batch.unknown+' 条，同节点 '+batch.internal+' 条。'];
    parts.push('本期导出格式　'+archive.formats.map(r=>r.name+' × '+r.samples).join('　'));
    return parts;
  }
  if(typeof module!=='undefined'&&module.exports){
    module.exports={tariff,money,estimate,period,billingWindow,localFlows,directions,archiveLines,matchPair,comparison,
      billGroups,averageCoverage,deviceCoverageNote};return;
  }
  const {btn,field,select,input,el,div,stats,table,note,csv,save,local,time,now,bytes}=window.NmsAnalytics.ui;
  const stamp=t=>time(t).slice(0,19);
  const labels={links:'相邻链路',inventory:'网管通信 · SNMP',flows:'授权流记录',replay:'协议回放 · 演示',tests:'测速传输',file:'本地流记录',interfaces:'接口计数器'};
  const sourceName=d=>d.source==='sample'?'构造样例':d.source==='local'?'本地文件':'实网';
  const caption=d=>[sourceName(d),labels[d.kind],stamp(d.from)+' 至 '+stamp(d.to)+'（北京时间）'].join(' · ');
  const amount=n=>{const value=el('span',bytes(n));if(n!=null)value.title=n+' B';return value;};
  const label=r=>r.src+' → '+r.dst;
  const percent=(a,b)=>b?Number(a*10000n/b)/100+'%':'—';
  function svg(tag,attrs,text){
    const n=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);
    if(text!=null)n.textContent=text;return n;
  }
  const palette=['#4f56c7','#148586','#2c7cb3','#a56826','#8a58b3','#187454','#b24f71','#4f7096'];
  // Separate columns represent sending and receiving. Width scales linearly in bytes.
  function sankey(rows,choose){
    const links=rows.filter(r=>r.bytes>0n).slice(0,20);
    if(!links.length)return note('有效观测均为 0 B，暂无可绘制的流带。');
    const total=Number(sum(links,'bytes')),height=310,gap=12;
    const columns=['src','dst'].map(field=>{
      const nodes=new Map();
      for(const row of links)nodes.set(row[field],(nodes.get(row[field])||0)+Number(row.bytes));
      return new Map([...nodes].sort((a,b)=>collate.compare(a[0],b[0])));
    });
    // Place receivers near their main senders. Keep the same order for
    // the outgoing bands at each node to avoid crossing inside a bundle.
    const sendIndex=new Map([...columns[0].keys()].map((id,i)=>[id,i]));
    const center=dst=>links.filter(r=>r.dst===dst).reduce(
      (s,r)=>s+sendIndex.get(r.src)*Number(r.bytes),0)/columns[1].get(dst);
    columns[1]=new Map([...columns[1]].sort((a,b)=>center(a[0])-center(b[0])));
    const recvIndex=new Map([...columns[1].keys()].map((id,i)=>[id,i]));
    const small=window.matchMedia('(max-width:640px)').matches;
    const width=small?380:840,margin=small?95:158, x1=margin+10,x2=width-margin-10;
    const h=height+Math.max(...columns.map(c=>c.size))*(gap+24)+34;
    const root=svg('svg',{viewBox:'0 0 '+width+' '+h,class:'ac-sankey',role:'group','aria-label':'发送端与接收端，流带宽度按字节计算'});
    const curves=svg('g',{});root.append(curves);
    columns.forEach((nodes,i)=>{
      let y=36;
      const space=(h-36-height)/nodes.size;
      const x=i?x2:margin;
      root.append(svg('text',{x:i?x2+17:margin-7,y:18,'text-anchor':i?'start':'end',class:'ac-axis'},i?'接收侧':'发送侧'));
      let index=0;
      for(const [id,value] of nodes){
        const size=height*value/total, mid=y+(space+size)/2;
        const color=i?'#587593':palette[index++%palette.length];
        const block=svg('rect',{x,y:mid-Math.max(size,3)/2,width:10,height:Math.max(size,3),rx:2,fill:color});
        block.append(svg('title',{},id+' · '+bytes(value)));
        root.append(block);
        const title=svg('text',{x:i?x2+17:margin-7,y:mid-1,'text-anchor':i?'start':'end'},id.length>(small?8:16)?id.slice(0,small?7:14)+'…':id);
        title.append(svg('title',{},id));root.append(title);
        root.append(svg('text',{x:i?x2+17:margin-7,y:mid+14,'text-anchor':i?'start':'end',class:'ac-axis'},bytes(value)));
        nodes.set(id,{y:mid-size/2,color});y+=space+size;
      }
    });
    for(const r of [...links].sort((a,b)=>recvIndex.get(a.dst)-recvIndex.get(b.dst)||sendIndex.get(a.src)-sendIndex.get(b.src))){
      const src=columns[0].get(r.src),dst=columns[1].get(r.dst),size=height*Number(r.bytes)/total;
      const y1=src.y,y2=dst.y, left=width*.48,right=width*.52;
      const shape=['M',x1,y1,'C',left,y1,right,y2,x2,y2,'L',x2,y2+size,
        'C',right,y2+size,left,y1+size,x1,y1+size,'Z'].join(' ');
      const path=svg('path',{d:shape,stroke:src.color,'stroke-width':size<1?1:0,fill:src.color,
        tabindex:0,role:'button','aria-label':label(r)+' '+bytes(r.bytes)});
      path.append(svg('title',{},label(r)+' · '+r.bytes+' B'));
      function pick(){
        for(const line of curves.children)line.setAttribute('aria-pressed',String(line===path));
        choose(r);
      }
      path.addEventListener('click',pick);
      path.addEventListener('keydown',e=>{if(['Enter',' '].includes(e.key)){e.preventDefault();pick();}});
      curves.append(path);src.y+=size;dst.y+=size;
    }
    const holder=div('ac-scroll');holder.append(root);return holder;
  }
  function grid(rows,choose){
    const ids=[...new Set(rows.slice(0,60).flatMap(r=>[r.src,r.dst]))].slice(0,14).sort(collate.compare);
    const lookup=new Map(rows.map(r=>[JSON.stringify([r.src,r.dst]),r]));
    const maximum=rows[0].bytes;
    const matrix=table(['发送 ↓ / 接收 →',...ids],ids.map(src=>[src,...ids.map(dst=>{
      const r=lookup.get(JSON.stringify([src,dst]));
      if(!r)return src===dst?'·':'—';
      const level=r.bytes>0n?Math.ceil(5*Math.sqrt(Number(r.bytes)/Number(maximum))):0;
      const b=btn(bytes(r.bytes),()=>choose(r),'ac-heat ac-h'+level);
      b.title=label(r)+' · '+r.bytes+' B';b.setAttribute('aria-label',b.title);
      return b;
    })]));
    matrix.classList.add('ac-matrix');
    return matrix;
  }
  function flowStatus(d){
    const panel=div('ac-archive');
    if(d.configured===false){
      panel.append(el('span','实网 NetFlow / IPFIX · 未接入','badge partial'),
        note('本期缺少授权的业务流记录，无法计算端到端业务用量。接口计数器和 SNMP 盘点各自独立统计。'));
      const steps=el('details');
      steps.append(el('summary','如何接入授权导出'));
      const list=el('ol');
      list.append(el('li','先确认导出授权、唯一观测边界、节点名单及未采样条件。'),
        el('li','由管理员用 tools.import_flows 离线导入 NetFlow v5、v9 或 IPFIX 报文，将 NMS_FLOW_ARCHIVE 指向独立归档的绝对路径。'),
        el('li','也可通过 NMS_FLOW_CSV 指定规范化导出。归档优先，两者不叠加。重启服务后选择导出时段，核对来源和有效记录数。'));
      steps.append(list);panel.append(steps);
    }else if(d.configured===true){
      panel.append(el('span',(d.archive?'实网流归档':'实网流记录 CSV')+
        (d.items.length?' · 本期有记录':' · 本期无可用记录'),'badge '+(d.items.length?'ok':'partial')),
        note('统计范围取决于授权导出和文件更新时间。服务只读取已导入的数据，不持续监听流报文。'));
    }else{
      panel.append(el('span','实网流记录 · 状态未知','badge partial'),
        note('本次未能确认导出状态。请先核对查询时段、服务连接和授权导出文件。'));
    }
    return panel;
  }
  function archiveInfo(d){
    const a=d.archive, panel=div('ac-archive'+(d.kind==='replay'?' ac-replay':''));
    const [batch,formats]=archiveLines(a);
    const title=d.kind==='replay'?'合成流量回放':'已授权业务流量';
    panel.append(el('strong',title),note(batch));
    if(a.latest.at)panel.append(note('归档更新时间 '+stamp(a.latest.at)+'（北京时间），上方导入计数独立于当前账期。'));
    if(a.transports.length){
      const group=div('ac-transports'),total=sum(a.transports,'bytes');
      for(const r of a.transports){
        const row=div('ac-transport'),gauge=el('meter');
        gauge.min=0;gauge.max=100;
        gauge.value=total?Number(BigInt(r.bytes)*10000n/total)/100:0;
        gauge.setAttribute('aria-label',r.name+' 字节占比');
        row.append(el('b',r.name),gauge,amount(r.bytes),el('span',percent(BigInt(r.bytes),total)));
        group.append(row);
      }
      panel.append(group,note(formats));
    }
    return panel;
  }
  function traffic(box,d){
    const rows=directions(d.items);
    const empty=rows.length===0;
    const notes=div('ac-info');
    if(d.archive)notes.append(archiveInfo(d));
    if(d.inventory){
      const {requests,replies,observations}=d.inventory;
      const card=div('ac-archive');
      card.append(el('strong','DEV 与登记设备之间的盘点通信'),
        note(observations+' 次设备盘点　已发 '+requests+' 个请求　已核验 '+replies+' 个应答'),
        note('超时、协议错误或校验失败都可能产生差额。空白方向表示没有可用记录。'));
      notes.append(card);
    }
    notes.append(note(d.note));
    if(d.shared_networks?.length)notes.append(note('共享网段 '+d.shared_networks.join('、')+' 已排除，无法唯一确定接收方。'));
    if(d.counts){
      const c=d.counts;
      if(d.archive)notes.append(note('本期纳入 '+c.used+' 条，跨越边界 '+c.outside+' 条，当前登记无法归属 '+c.unknown+' 条。'));
      else notes.append(note('纳入 '+c.used+' 条，跨界或窗口外 '+c.outside+' 条，格式无效 '+c.invalid+' 条，同一节点 '+c.internal+
        ' 条，未知端点 '+(c.unknown||0)+' 条。'+(d.has_ids?'按编号排除重复 '+c.duplicate+' 条。':'无 flow_id，需在导出时去重。')));
    }
    if(d.exported_at)notes.append(note('服务端文件更新时间 '+stamp(d.exported_at)));
    if(d.items.some(r=>r.bytes==null))notes.append(note('有 '+d.items.filter(r=>r.bytes==null).length+' 个方向缺少有效发送样本，已跳过。'));
    if(empty){
      box.append(notes,note('这个时段没有可统计的方向，不能据此判断流量为零。'));
      const a=el('a',d.kind==='tests'?'查看测速记录':'查看接口统计');
      a.href=d.kind==='tests'?'#performance/iperf':'#accounting/interfaces';box.append(a);return;
    }
    const total=sum(rows,'bytes');
    const tools=div('ac-toolbar'),visual=div('ac-visual'),detail=div('ac-detail');
    detail.setAttribute('aria-live','polite');
    function choose(row){
      const opposite=rows.find(r=>r.src===row.dst&&r.dst===row.src);
      const text=el('strong',label(row)+'　'+bytes(row.bytes));
      const more=el('span','占已统计方向 '+percent(row.bytes,total)+'　反向 '+bytes(opposite?.bytes));
      detail.replaceChildren(text,more);
      if(opposite)detail.append(btn('查看反向',()=>choose(opposite),'an-link'));
      for(const r of row.records.slice(0,10)){
        if(d.inventory){
          detail.append(note(r.samples+' 个'+(r.src==='DEV'?'请求':'已核验应答')+' · '+r.bytes+' B · '+
            r.rounds+' 次盘点 · '+stamp(r.first_at)+' 至 '+stamp(r.last_at)));
          continue;
        }
        detail.append(note(r.network?r.interface+' → '+r.peer_interface+' · '+r.network+
          '　发送 '+r.bytes+' B，覆盖 '+r.coverage_pct+'%　对端接收 '+(r.peer_bytes==null?'未知':r.peer_bytes+' B')+
          '　对端覆盖 '+(100*r.peer_covered/((Date.parse(d.to)-Date.parse(d.from))/1000)).toFixed(2)+'%'
          :r.samples+' 条记录 · '+r.bytes+' B'));
        if(r.network)detail.append(note(comparison(r)));
      }
    }
    const filter=select([['','全部节点'],...[...new Set(rows.flatMap(r=>[r.src,r.dst]))].sort(collate.compare).slice(0,500).map(id=>[id,id])]);
    filter.setAttribute('aria-label','筛选节点');
    const peer=select([['','全部对端']]);
    peer.setAttribute('aria-label','筛选对端');
    peer.disabled=true;
    const ledger=div('ac-ledger');
    const graphs=[['流向图',sankey],['方向矩阵',grid]];
    const tabs=div('ac-switch');
    let view=0;
    function draw(index){
      view=index;
      const visible=matchPair(rows,filter.value,peer.value);
      choose(visible[0]);
      const subTotal=sum(visible,'bytes');
      ledger.replaceChildren(el('h3','方向排行'+(visible.length>100?' · 前 100 项':'')),
        table(['方向','统计字节','筛选内占比','记录数'],visible.slice(0,100).map(r=>[
          btn(label(r),()=>choose(r),'an-link'),amount(r.bytes),percent(r.bytes,subTotal),r.records.reduce((n,s)=>n+s.samples,0)])));
      if(d.inventory){
        const recent=d.inventory.recent.filter(r=>visible.some(x=>x.src===r.node||x.dst===r.node));
        ledger.append(el('h3','盘点明细'),note('从全表最近 24 次设备盘点中筛选。时间为北京时间。'),
          table(['轮次','设备','开始','结束','请求 / 应答','DEV 已发','DEV 已收 · 已核验'],recent.map(r=>
            ['#'+r.run_id,r.node,stamp(r.started_at),stamp(r.finished_at),r.requests+' / '+r.replies,
             amount(r.sent),r.replies?amount(r.received):'—'])));
      }
      [...tabs.children].forEach((b,i)=>b.setAttribute('aria-pressed',String(i===index)));
      visual.replaceChildren(graphs[index][1](visible,choose),
        note(index?'行表示发送，列表示接收。颜色越深，流量越大。横线表示没有对应数据。最多展示流量靠前的 14 个节点。'
        :'从左到右读取，流带越宽代表字节越多。点选流带查看明细。展示前 20 个非零方向。'));
    }
    graphs.forEach(([title],i)=>tabs.append(btn(title,()=>draw(i),'ac-tab')));
    const exportRows=d.items.map(r=>[sourceName(d),labels[d.kind],d.from,d.to,r.src,r.dst,r.bytes,r.samples,
      r.network,r.interface,r.peer_interface,r.coverage_pct,r.peer_bytes,r.peer_covered,
      r.comparison,r.difference_bytes,r.rounds,r.first_at,r.last_at]);
    filter.onchange=()=>{
      const ids=new Set(filter.value?matchPair(rows,filter.value).map(r=>r.src===filter.value?r.dst:r.src):[]);
      const options=select([['','全部对端'],...[...ids].sort(collate.compare).slice(0,500).map(id=>[id,id])]);
      peer.replaceChildren(...Array.from(options.children));peer.value='';peer.disabled=!filter.value;
      draw(view);
    };
    peer.onchange=()=>draw(view);
    tools.append(tabs,filter,peer,btn('导出全部明细 CSV',()=>csv('流量矩阵-'+d.from.slice(0,10),
      [['来源','口径','起始 UTC','结束 UTC','发送','接收','统计字节','样本数','网段','发送接口','接收接口','发送覆盖率 %','对端接收字节','对端覆盖秒','对账状态','发送减接收 B','盘点次数','首条开始 UTC','末条结束 UTC'],...exportRows])));
    const count=new Set(rows.flatMap(row=>[row.src,row.dst])).size;
    const panel=div('ac-chart'),map=div('ac-filter-map');
    panel.append(tools,map,visual,detail);
    box.append(stats([['涉及节点',count],['有效方向',rows.length],
      [d.kind==='links'?'方向合计 · 未跨链路去重':'方向合计 · 本期',bytes(total)],['流量最大',label(rows[0])]]),notes,panel,
      ledger);
    draw(0);
    // File and replay identifiers are independent of the registered topology.
    if(!['file','replay'].includes(d.kind))globalThis.NmsPerfMap?.bindFilters?.(map,filter,peer);
  }

  // Tier allowance and warning threshold are per selected billing object.
  const rates=globalThis.NmsPricing?.tariffPreset?.() ?? {price:'',free:'0',limit:'',extra:'',budget:''};
  function bills(box,d){
    const archived=d.kind==='flows'||d.kind==='replay';
    const interfaces=d.kind==='interfaces', grouped=select(interfaces?[['device','每台设备'],['port','每个接口']]:[['device','每个发送端']]);
    const way=select(interfaces?[['out','仅发送'],['in','仅接收'],['both','收发合计']]:[['out','按发送端统计']]);
    const filter=select([['','全部对象']]);
    const bar=div('an-tools'),form=div('ac-prices'),out=div('an-body');
    const fields={};
    bar.append(field('计费对象',grouped),field('方向',way),field('范围',filter));
    const hints=[
      ['price','基础单价 · 元/GB','必填'],['free','免费额度 · GB','0'],['limit','第一档用量 · GB','不限'],
      ['extra','第二档单价 · 元/GB','可选'],['budget','预算预警 · 元','不限']];
    for(const [key,name,hint] of hints){
      const n=input('text',rates[key]);n.inputMode='decimal';n.placeholder=hint;n.maxLength=22;
      n.id='ac-'+key;fields[key]=n;form.append(field(name,n));
      n.oninput=()=>{rates[key]=n.value.trim();draw();};
    }
    const info=note(d.note+' 每个对象独立享受免费额度，扣除后才计算第一档用量。1 GB = 10⁹ B。费用按对象四舍五入至 0.0001 元。');
    box.append(info);
    if(d.archive){
      box.append(archiveInfo(d),note('本期纳入 '+d.counts.used+' 条，跨界 '+d.counts.outside+' 条，未归属 '+d.counts.unknown+' 条。'));
    }else if(d.counts)box.append(note('已纳入 '+d.counts.used+' 条，未识别端点 '+d.counts.unknown+' 条，无效 '+d.counts.invalid+' 条。'+
      (d.has_ids?'已排除重复 '+d.counts.duplicate+' 条。':'未提供 flow_id，需在导出端去重。')));
    if(!d.items.length){box.append(note('没有可计费的观测，请核对来源和时段。'));return;}
    const tools=div('an-tools');
    function preset(tiered){
      Object.assign(rates,globalThis.NmsPricing.tariffPreset(tiered));
      for(const [key,n] of Object.entries(fields))n.value=rates[key];
      draw();
    }
    if(typeof globalThis.NmsPricing?.tariffPreset==='function')
      tools.append(btn('按流量示例',()=>preset(false)),btn('阶梯示例',()=>preset(true)));
    tools.append(btn('清空费率',()=>{
      for(const [key,n] of Object.entries(fields))rates[key]=n.value='';
      draw();
    }));
    const map=div('ac-filter-map');
    box.append(bar,map,form,tools,note('示例费率与月费对比一致。此处只计所选时段的实测用量，按对象应用一次额度和预算，未补估整月。'),out);
    let groups;
    function regroup(){
      groups=billGroups(d,grouped.value,way.value);
      const chosen=filter.value;
      filter.replaceChildren(new Option('全部对象',''));
      for(const g of groups)filter.add(new Option(g.name,g.name));
      filter.value=groups.some(g=>g.name===chosen)?chosen:'';
      draw();
    }
    function draw(){
      out.replaceChildren();
      let calculator;
      if(rates.price){
        try{calculator=tariff(rates);}catch(error){out.append(note(error.message));return;}
      }else out.append(note('填写基础单价或选择按流量、阶梯示例。'));
      const selected=groups.filter(g=>!filter.value||g.name===filter.value);
      const rows=selected.filter(g=>g.good).map(g=>({...g,bill:calculator?.(g.bytes)}));
      const byDevice=interfaces&&grouped.value==='device';
      const scopeNote=byDevice?deviceCoverageNote(selected):'';
      if(byDevice)out.append(note(scopeNote));
      if(!rows.length){out.append(note('没有有效的计费区间，费用未知。'));return;}
      const total=sum(rows,'bytes'),cost=rows.reduce((n,r)=>n+(r.bill?.charge||0n),0n);
      const alerts=rows.filter(r=>r.bill?.over);
      out.append(stats([['有观测的对象',rows.length+' / '+selected.length],['已观测用量',bytes(total)],
        ['模拟费用',calculator?money(cost):'未计价'],['超过预算',calculator&&rates.budget?alerts.length+' 个':'未设置']]));
      if(alerts.length)out.append(el('p','超出预算　'+alerts.slice(0,12).map(r=>r.name).join('、'),'ac-alert'));
      const duration=(Date.parse(d.to)-Date.parse(d.from))/1000;
      const coverage=r=>archived?'以导出为准':averageCoverage(r,duration);
      const coverageLabel=r=>byDevice?(r.mapped?'课程口 ':'筛选后 ')+coverage(r)+'（'+r.eligible+' 口）':coverage(r);
      const allLabel=r=>averageCoverage(r,duration,true)+'（'+r.n+' 口）';
      const missing=selected.filter(g=>!g.good).map(g=>g.name);
      if(missing.length)out.append(note('缺少有效样本，未计价的对象　'+missing.join('、')));
      if(!archived&&!byDevice)out.append(note('覆盖率按各接口或方向的有效秒数平均。低覆盖率会低估用量。'));
      out.append(table(['对象','观测用量','平均覆盖',...(byDevice?['全口覆盖']:[]),'免费用量','第一档','第二档','估算费用','预算'],
        rows.map(r=>[r.name,amount(r.bytes),coverageLabel(r),...(byDevice?[allLabel(r)]:[]),amount(r.bill?.free),amount(r.bill?.first),
          amount(r.bill?.second),r.bill?money(r.bill.charge):'未计价',r.bill&&rates.budget?(r.bill.over?'超出':'范围内'):'—'])));
      if(!calculator)return;
      const scope=grouped.selectedOptions[0].text+' · '+way.selectedOptions[0].text;
      const terms=hints.map(([key,name])=>name+' '+(rates[key]||'未设置')).join('，');
      const report=['# 流量模拟账单','',caption(d),'',scope,'',terms,'',
        '观测合计 '+total+' B，估算 '+money(cost)+'。'+d.note+' 缺测未外推，本表仅供模拟。'+scopeNote,'',
        '| 对象 | 用量 B | 平均覆盖 | 免费 B | 第一档 B | 第二档 B | 费用 | 超预算 |',
        '|---|---:|---:|---:|---:|---:|---:|---|',
        ...rows.map(r=>'| '+[r.name,r.bytes,coverageLabel(r)+(byDevice?' · 全口 '+allLabel(r):''),r.bill.free,r.bill.first,r.bill.second,money(r.bill.charge),
          rates.budget?(r.bill.over?'是':'否'):'—'].join(' | ')+' |'),'',
        missing.length?'无有效记录，未计价　'+missing.join('、'):''].join('\n');
      const actions=div('an-tools');
      const name='模拟账单-'+stamp(d.from).slice(0,10);
      actions.append(btn('下载 Markdown 账单',()=>save(name+'.md',report),'an-primary'),
        btn('导出账单 CSV',()=>csv(name,[
          ['来源','统计口径','起始 UTC','结束 UTC','分组方向','对象','用量 B','平均覆盖','免费 B','第一档 B','第二档 B','模拟费用 元','超预算',...hints.map(a=>a[1]),
            ...(byDevice?['覆盖口径','参与覆盖接口数','全口覆盖','接口总数','排除回环或虚拟口','排除管理关闭口']:[])],
          ...rows.map(r=>[sourceName(d),labels[d.kind],d.from,d.to,scope,r.name,r.bytes,coverage(r),r.bill.free,
            r.bill.first,r.bill.second,money(r.bill.charge).slice(1),rates.budget?(r.bill.over?'是':'否'):'',...hints.map(a=>rates[a[0]]),
            ...(byDevice?[r.mapped?'课程口':'筛选后',r.eligible,averageCoverage(r,duration,true),r.n,r.virtual,r.down]:[])])])),
        btn('打印账单',()=>window.print()));
      out.append(actions);
    }
    grouped.onchange=way.onchange=regroup;filter.onchange=draw;regroup();
    if(d.kind!=='replay')globalThis.NmsPerfMap?.bindFilters?.(map,filter);
  }
  const pages=new Map();
  let activeRange=null;
  function mount(page){
    const billing=page==='bills',root=document.getElementById('accounting-tab-'+page);
    const kind=select((billing?['interfaces','links','flows','replay']:['links','inventory','flows','replay','tests','file']).map(k=>[k,labels[k]]));
    const quick=select([['1','近 1 小时'],['24','近 24 小时'],['today','今天'],['yesterday','昨天'],['week','本周'],
      ['lastWeek','上周'],['month','本月'],['lastMonth','上月'],['custom','自选时段'],['sample','构造样例']],billing?'today':'1');
    const start=input('datetime-local',''),end=input('datetime-local',''),file=input('file','');
    file.accept='.csv';start.step=end.step='1';
    const bar=div('an-tools ac-controls'),out=div('an-body'),fileBox=div('ac-file');
    kind.id='ac-kind-'+page;quick.id='ac-period-'+page;
    const submit=btn(billing?'生成账单':'统计流量',load,'an-primary');
    bar.append(field('数据口径',kind),field('账期',quick),field('开始 · 北京时间',start),field('结束 · 北京时间',end),submit);
    if(!billing)fileBox.append(field('选择授权的 NetFlow / IPFIX 简化 CSV',file),
      note('文件不超过 5 MB。表头 start,end,src,dst,bytes，可附 flow_id。时间须带时区或使用 13 位毫秒时间戳。仅本机解析。'),
      btn('下载格式示例',()=>{
        const range=readRange();
        if(range)save('流记录格式示例.csv','start,end,src,dst,bytes,flow_id\r\n'+
          range.from+','+range.to+',sample-A,sample-B,2300000,example-1\r\n','text/csv;charset=utf-8');
      }));
    fileBox.hidden=true;
    out.setAttribute('aria-live','polite');
    root.append(el('h3',billing?'用量与模拟账单':'网元流量矩阵'),bar,fileBox,out);
    let generation=0,source='live',controller;
    function readRange(){
      try{return billingWindow(start.value,end.value);}
      catch(error){out.replaceChildren(note(error.message));}
    }
    function reset(){
      generation++;controller?.abort();submit.disabled=false;
      if(!billing)activeRange=null;
      out.replaceChildren();
    }
    function setPreset(){
      if(quick.value==='custom')return;
      source=quick.value==='sample'||kind.value==='replay'?'sample':'live';
      if(source==='sample'&&kind.value!=='replay')kind.value=billing?'interfaces':'tests';
      const [a,b]=period(quick.value,now());
      start.value=local(a);end.value=local(b);
    }
    async function load(){
      reset();
      const token=generation;
      setPreset();
      fileBox.hidden=kind.value!=='file';
      const range=readRange();
      if(!range)return;
      const query={kind:kind.value,source,...range};
      submit.disabled=true;
      controller=new AbortController();
      const pending=controller;
      const timer=setTimeout(()=>pending.abort(),65000);
      try{
        let d;
        if(kind.value==='file'){
          const f=file.files[0];
          if(!f){out.append(note('选择文件后将按当前时间范围统计。'));return;}
          if(f.size>5242880)throw Error('文件超过 5 MB，请缩短导出时段。');
          d=localFlows(await f.text(),query.from,query.to);
        }else{
          out.append(note('正在统计有效区间…'));
          const response=await fetch('/api/v1/traffic/matrix?'+new URLSearchParams(query),{cache:'no-store',signal:pending.signal});
          const result=await response.json();
          if(!response.ok)throw Error(result.error?.message||'统计暂不可用，请重试。');
          d=result.data;
        }
        if(token!==generation)return;
        out.replaceChildren(el('p',caption(d),'ac-caption'));
        if(d.kind==='flows'){
          const status=flowStatus(d);
          out.append(status);
          if(d.configured===false){
            const switchTo=value=>{kind.value=value;kind.onchange();};
            const tools=div('ac-switch');
            if(!billing){
              activeRange=query;
              tools.append(btn('查看网管通信 · SNMP',()=>switchTo('inventory')),btn('本机读取 CSV',()=>switchTo('file')));
            }
            tools.append(btn('查看协议回放 · 合成样例',()=>switchTo('replay')));
            status.append(tools);
            return;
          }
        }
        if(billing)bills(out,d);
        else{
          traffic(out,d);
          if(!['file','replay'].includes(d.kind))activeRange=query;
        }
      }catch(e){
        if(token===generation){
          out.replaceChildren(note(e.name==='AbortError'?'查询超时，请缩短时段后重试。':e.message));
          if(query.kind==='flows')out.append(flowStatus({}));
        }
      }finally{
        clearTimeout(timer);
        if(token===generation)submit.disabled=false;
      }
    }
    start.oninput=end.oninput=()=>{
      reset();quick.value='custom';
      out.append(note((source==='sample'?'构造样例 · ':'')+'时段已调整，请重新统计。'));
    };
    quick.onchange=()=>{
      if(quick.value==='custom'){
        reset();out.append(note((source==='sample'?'构造样例 · ':'')+'请选择起止时间后重新统计。'));return;
      }
      load();
    };
    kind.onchange=()=>{
      if(kind.value==='replay'){
        source='sample';quick.value='sample';
      }else if(source==='sample'&&['flows','file','links','inventory'].includes(kind.value)){
        source='live';quick.value='1';
      }
      load();
    };
    file.onchange=load;
    return initial=>{
      if(initial){
        quick.value='custom';kind.value=initial.kind;
        source=kind.value==='replay'?'sample':kind.value==='file'?'live':initial.source;
        start.value=local(initial.from);end.value=local(initial.to);
      }
      load();
    };
  }
  let next;
  function navigate(){
    const page=location.hash.slice('#accounting/'.length);
    if(!['#accounting/matrix','#accounting/bills'].includes(location.hash))return;
    if(!pages.has(page)){pages.set(page,mount(page));pages.get(page)(next);}
    else if(next)pages.get(page)(next);
    next=null;
  }
  window.NmsAccounting={
    estimate,
    range:()=>location.hash==='#accounting/matrix'&&activeRange?{...activeRange}:null,
    open(page,d,kind='interfaces'){
      next={from:d.start,to:d.end,source:d.source,kind};
      location.hash='#accounting/'+page;
    }
  };
  window.addEventListener('hashchange',navigate);
  navigate();
})();
