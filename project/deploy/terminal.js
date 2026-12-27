(() => {
  'use strict';
  const $=id=>document.getElementById(id);
  const screen=$('screen'), input=$('cmd'), state=$('state');
  const messages=[];
  const states={active:'运行中',failed:'失败',inactive:'已停止',activating:'启动中',deactivating:'停止中',
    reloading:'重载中',succeeded:'成功',running:'采集中',partial:'部分成功'};
  const clock=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,hour:'2-digit',minute:'2-digit',second:'2-digit'});
  const format=t=>t?clock.format(new Date(t)):'—';
  const size=n=>n==null?'缺少文件':(n/1073741824).toFixed(2)+' GiB';
  const help='status 综合状态   services 服务   disk 磁盘   runs 采集   clear 清屏\n本页仅支持预设检查。手动登录请使用上方 SSH 按钮。';
  let busy=false;
  function append(s){
    messages.push(s);
    if(messages.length>40)messages.shift();
    screen.textContent=messages.join('\n\n');
    screen.scrollTop=screen.scrollHeight;
  }
  function describe(action,r){
    const parts=['DEV › '+action+'    '+format(r.at*1000)+' 北京时间'];
    if(action==='services'||action==='status'){
      parts.push('网管应用　'+(states[r.app]||'未知')+'　　安全监听　'+(states[r.sensor]||'未知'),
        '系统已启动 '+Math.floor(r.uptime/86400)+' 天 '+Math.floor(r.uptime%86400/3600)+' 小时');
      if(r.app!=='active')parts.push('主应用未确认运行。可在独立 SSH 窗口继续排查。');
    }
    if(action==='disk'||action==='status')parts.push('数据盘可用 '+size(r.free)+' / '+size(r.total)+'　　数据库主文件 '+size(r.db_bytes));
    if(action==='runs'||action==='status'){
      parts.push('','最近采集　·　开始 → 结束');
      if(r.runs===null)parts.push('暂时无法读取采集库，请核对磁盘和数据库状态。');
      else if(!r.runs.length)parts.push('暂无采集记录。');
      else for(const [id,status,start,end] of r.runs){
        parts.push('#'+id+'   '+format(start)+' → '+format(end)+'   '+(states[status]||'未知'));
      }
    }
    return parts.join('\n');
  }
  async function request(path){
    const response=await fetch('/local/terminal/'+path,{method:'POST',headers:{'X-NMS-Local-Auth':'1'},
      cache:'no-store',redirect:'error',signal:AbortSignal.timeout(path==='check'?22000:90000)});
    if(!response.ok)throw Error();
    return response.json();
  }
  async function run(action){
    if(busy)return;
    if(action==='clear'){messages.length=0;screen.textContent='';return;}
    if(action==='help'){append(help);return;}
    if(!['status','services','disk','runs'].includes(action)){
      append('指令未识别。输入 help 查看列表。');return;
    }
    busy=true;state.textContent='通过 SSH 读取中…';
    try{
      const {state:result,report}=await request('check');
      if(result==='busy'){state.textContent='请稍后重试';return;}
      if(result!=='ok')throw Error();
      append(describe(action,report));
      state.textContent='SSH 已核验 · '+format(report.at*1000);
    }catch{
      state.textContent='连接待检查';
      append('未取得 DEV 状态。请检查本机入口、SSH 连接和课程网络。无法据此判断设备是否宕机。');
    }finally{busy=false;}
  }
  document.querySelector('form').onsubmit=e=>{
    e.preventDefault();const value=input.value.trim().toLowerCase();input.value='';run(value);
  };
  document.querySelectorAll('[data-action]').forEach(btn=>btn.onclick=()=>run(btn.dataset.action));
  $('open').onclick=async()=>{
    if(busy)return;
    const note=$('message');note.hidden=false;
    note.textContent='请在 Windows 确认是否打开独立 SSH 窗口。只在该窗口输入登录口令。';
    busy=true;$('open').disabled=true;
    try{
      const {state:result}=await request('open');
      note.textContent=({opened:'已请求 Windows 打开 SSH。登录结果请查看本机窗口。',
        cancelled:'已取消，没有打开 SSH。',busy:'请确认是否已打开窗口，稍后再试。'})[result]||'本机 OpenSSH 或固定主机密钥不可用。';
    }catch{note.textContent='未收到本机确认结果，请检查 Windows 窗口。';}
    finally{busy=false;$('open').disabled=false;}
  };
  const logins={
    1:'ssh -F none -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/var/lib/nms-team2/.ssh/known_hosts -o UpdateHostKeys=no -o PubkeyAuthentication=no test-user@192.168.1.1',
    2:'ssh -F none -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/var/lib/nms-team2/.ssh/known_hosts -o UpdateHostKeys=no -o PubkeyAuthentication=no test-user@192.168.2.1'
  };
  document.querySelectorAll('[data-host]').forEach(btn=>btn.onclick=async()=>{
    const command=logins[btn.dataset.host];
    if(typeof command!=='string')return;
    try{
      await navigator.clipboard.writeText(command);
      $('copy-note').textContent='已复制，请在已登录的 DEV 终端执行。'+command;
    }catch{$('copy-note').textContent=command;}
  });
  run('status');
})();
