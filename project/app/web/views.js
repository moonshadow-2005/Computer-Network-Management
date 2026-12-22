// Hash navigation retains unsaved forms and manual authorization in this document.
(() => {
  const titles = new Map([
    ['overview','概览'], ['fault','故障管理'], ['config','配置管理'], ['performance','性能管理'],
    ['accounting','计费管理'], ['security','安全管理'], ['operations','运行与采集']
  ]);
  const primary = document.querySelectorAll('.app-bar nav a');
  const secondary = [...document.querySelectorAll('.subnav a')];
  function indicate(link, selected) {
    if (selected) link.setAttribute('aria-current','page');
    else link.removeAttribute('aria-current');
  }
  function navigate() {
    const requested = location.hash.slice(1).split('/')[0];
    const view = titles.has(requested) ? requested : 'overview';
    // Only links declared in this page can select a panel. The first link in
    // each menu is both the default and the fallback for an unknown subpage.
    const menu = secondary.filter(link => link.hash.startsWith('#' + view + '/'));
    const selected = menu.find(link => link.hash === location.hash) || menu[0];
    for (const id of titles.keys()) $('view-' + id).hidden = id !== view;
    for (const link of primary) indicate(link, link.hash === '#' + view);
    for (const link of secondary) {
      indicate(link, link === selected);
      $(link.getAttribute('aria-controls')).hidden = link !== selected;
    }
    if (view === 'accounting') {
      const pairs = selected.hash === '#accounting/pairs';
      for (const field of ['traffic-interface', 'traffic-direction']) {
        $(field + '-field').hidden = pairs;
        $(field).disabled = pairs;
      }
    }
    if (view === 'operations') $('admin-access').hidden = ['#operations/runs','#operations/health'].includes(selected.hash);
    const title = titles.get(view);
    $('page-title').textContent = view === 'overview' ? '网络概览' : title;
    document.title = [selected?.textContent.trim(), title, '第 2 组网络管理'].filter(Boolean).join(' · ');
    window.scrollTo(0,0);
  }
  window.addEventListener('hashchange', navigate);
  navigate();
  function quickWindow(minutes) {
    const end = Date.now();
    const beijing = value => new Date(value + 8 * 3600000).toISOString().slice(0,19);
    $('traffic-from').value = beijing(end - minutes * 60000);
    $('traffic-to').value = beijing(end);
  }
  quickWindow(15);
  $('traffic-15m').addEventListener('click', () => quickWindow(15));
  $('traffic-1h').addEventListener('click', () => quickWindow(60));
  // Do not interrupt typing, selection, manual requests, hidden tabs or history reading.
  setInterval(() => {
    if (!$('auto-refresh').checked || document.hidden || $('refresh').disabled) return;
    if (['INPUT','SELECT','TEXTAREA'].includes(document.activeElement?.tagName)) return;
    refresh(true);
  }, 30000);

  let historyOffset = 0, historyTotal = 0, historyRequest = 0;
  async function loadHistory() {
    const requestId = ++historyRequest;
    $('address-prev').disabled = $('address-next').disabled = true;
    $('address-position').textContent = '正在查询历史…';
    const params = new URLSearchParams({limit:'10',offset:String(historyOffset)});
    if ($('address-history-device').value) params.set('device_id', $('address-history-device').value);
    try {
      const data = await api('/interface-addresses?' + params);
      if (requestId !== historyRequest) return;
      historyTotal = data.total;
      tablePages.set('address-history',0);
      table('address-history',['发现编号','接口','IP','掩码','采样时间','来源'],data.items.map(x => [
        x.discovery_id,x.interface_id,x.address,x.mask,localTime(x.sampled_at),badge(x.data_source)]));
      $('address-position').textContent = data.total ? `${historyOffset+1}–${Math.min(historyOffset+10,data.total)} / ${data.total} 条历史记录` : '无历史记录';
      $('address-prev').disabled = historyOffset === 0;
      $('address-next').disabled = historyOffset + 10 >= historyTotal;
    } catch (error) {
      if (requestId !== historyRequest) return;
      failed('address-history',error); $('address-position').textContent = '查询失败，请重试';
    }
  }
  $('address-history-panel').addEventListener('toggle', async () => {
    if (!$('address-history-panel').open) return;
    if (!$('address-history-device').options.length) {
      try {
        const data = await api('/devices?limit=500');
        setOptions($('address-history-device'),[{value:'',label:'所有设备'},...data.items.map(x => ({value:x.device_id,label:`${x.device_id} · ${x.address}`}))], '', x=>x.label);
      } catch (error) { failed('address-history',error); return; }
    }
    loadHistory();
  });
  $('address-history-refresh').addEventListener('click', () => { historyOffset=0; loadHistory(); });
  $('address-history-device').addEventListener('change', () => { historyOffset=0; loadHistory(); });
  $('address-prev').addEventListener('click', () => { historyOffset=Math.max(0,historyOffset-10); loadHistory(); });
  $('address-next').addEventListener('click', () => { if (historyOffset+10<historyTotal) { historyOffset+=10; loadHistory(); } });
})();
