const $ = (id) => document.getElementById(id);
const base = '/api/v1';
let cachedSnapshots = [];
let snapshotRequestId = 0;
let diffRequestId = 0;
let snapshotLoadError = '';
let refreshRequestId = 0;
let faultHistoryRequestId = 0;
let cachedBaselines = [];
let baselineCatalogComplete = false;
let baselineInitialized = false;
let riskFilters = {state:'', device_id:'', from:'', to:''};
const changeTypeNames = {first_observed:'首次观测', opened:'由关闭转为开放', closed:'由开放转为关闭', unavailable:'检查未能确认'};
let currentHealth = null;
let currentInterfaces = [];
let deviceNames = new Map();
function deviceName(id) {
  const node = deviceNames.get(id);
  return node && node !== id ? node + ' · ' + id : id;
}
const tablePages = new Map();
const labels = {live:'真实采集',sample:'演示样例',document:'课程文档',configured:'手动配置',mixed:'混合来源',none:'无来源',
  review:'跟进', active:'持续中',recovered:'已恢复',open:'待处理',acknowledged:'已确认',resolved:'已解除',ok:'正常',partial:'不完整',
  failed:'失败',error:'错误',timeout:'超时',unavailable:'未知',pending:'等待中',running:'执行中',succeeded:'成功',cancelled:'已取消',
  candidate:'候选身份','router-candidate':'路由器候选','test-host':'测试主机',development:'开发主机',dev:'开发主机',up:'开启',down:'关闭',testing:'测试中',warning:'警告',
  snmp_common_default_read_access:'默认 SNMP 凭据可读',possible_telnet_service_tcp_23:'TCP/23 潜在明文管理入口',
  route_change:'路由持续变化',snmp_uptime_reset:'设备或 SNMP 代理疑似重启',snmp_unreachable:'SNMP 持续失联',
  sustained_latency:'持续高时延',sustained_jitter:'持续时延抖动',
  unexpected_service_open:'预期关闭的服务开放',expected_service_closed:'预期开放的服务关闭',sustained_high_utilization:'连续高利用率',observed:'地址表观测',unknown:'未知',ambiguous:'归属不唯一',
  first_or_previous_invalid_sample:'首次或前值无效',sample_gap:'采样间隔过长',query_failed:'查询失败',source_changed:'来源改变',
  crosses_window_boundary:'跨越窗口边界', invalid_interval:'无效采样区间', invalid_delta:'无效字节增量',
  changed_or_incomplete:'地址改变或记录不全', stale:'已过期',
  non_increasing_time:'采样时间未递增',agent_restarted:'采集代理重启',counter_discontinuity:'计数器不连续',counter_reset_or_wrap:'计数器复位或回绕'};
function named(value) {
  if (String(value).startsWith('critical_service_closed_tcp_')) return '关键服务中断 · TCP/' + value.slice('critical_service_closed_tcp_'.length);
  if (String(value).startsWith('ip_address_conflict_')) return '疑似地址冲突 · ' + value.slice('ip_address_conflict_'.length);
  if (String(value).startsWith('tcp_port_scan_')) return '入站 TCP 端口扫描线索';
  if (String(value).startsWith('unexpected_open_tcp_')) return `预期关闭的 TCP/${String(value).slice(20)} 开放`;
  if (String(value).startsWith('high_utilization_')) return `接口持续高利用率：${String(value).slice(17)}`;
  return labels[value] || show(value);
}
function preferredObservation(items) {
  const score = x => (x.data_source === 'live' ? 8 : 0) + (x.oper_status === 'up' ? 4 : 0)
    - (/^(lo$|virbr|docker|veth|br-|tun|tap)/i.test(x.description || '') ? 100 : 0);
  return items.slice().sort((a,b) => score(b)-score(a))[0]?.interface_id;
}

const networkActions = {
  collect: {button:'collect', note:'collect-availability', label:'真实采集',
    help:'本地模式展示已有样例；采集新网络数据需要连接并启用实验环境。'},
  probe: {button:'probe-service', note:'probe-availability', label:'真实端口检查', flag:'service_probe_enabled',
    help:'本地模式可以保存基线；实际检查端口需要连接并启用实验环境。'},
  iperf: {button:'iperf-start', note:'iperf-availability', label:'真实 iperf3 测试', flag:'iperf3_enabled',
    help:'本地模式只展示预置样例结果；真实测试需要实验网连接和两端 SSH 配置。'},
};
const pendingNetworkActions = new Set();

function setNetworkPending(name, pending) {
  if (pending) pendingNetworkActions.add(name);
  else pendingNetworkActions.delete(name);
  const button = $(networkActions[name].button);
  button.disabled = pending || Boolean(networkActionReason(name));
  button.setAttribute('aria-busy',String(pending));
}

function networkActionReason(name) {
  const action = networkActions[name];
  if (!currentHealth) return '无法确认功能是否已启用，请刷新数据后重试。';
  if (!currentHealth.live_enabled || (action.flag && !currentHealth[action.flag])) {
    return `当前未启用${action.label}。${action.help}`;
  }
  if (name === 'iperf') {
    const hosts = currentHealth.iperf3_allowed_devices;
    if (!Array.isArray(hosts)) return '无法确认测速授权，请刷新数据后重试。';
    if (new Set(hosts).size < 2) return '至少需要两台获准测速的主机。';
  }
  return '';
}

function updateNetworkControls(health) {
  currentHealth = health;
  const known = Array.isArray(health?.iperf3_allowed_devices);
  const hosts = known ? health.iperf3_allowed_devices : [];
  let adjusted = false;
  for (const id of ['iperf-client','iperf-server']) {
    const select = $(id);
    select.disabled = !known;
    for (const option of select.children) option.disabled = !hosts.includes(option.value);
    if (!hosts.includes(select.value)) {
      adjusted = true;
      select.value = hosts[id === 'iperf-client' ? 0 : 1] || '';
    }
  }
  if (adjusted && $('iperf-client').value === $('iperf-server').value) {
    $('iperf-server').value = hosts.find(id => id !== $('iperf-client').value) || '';
  }
  globalThis.NmsPerfMap?.permissionsChanged?.();
  for (const [name, action] of Object.entries(networkActions)) {
    const reason = networkActionReason(name);
    $(action.button).disabled = Boolean(reason) || pendingNetworkActions.has(name);
    $(action.button).setAttribute('title', reason);
    $(action.note).textContent = reason || `${action.label}已启用；${globalThis.NmsAuth?.local ? '本机管理授权已就绪。' : '操作前请填写管理令牌。'}`;
  }
}

async function api(path, options = {}) {
  if (globalThis.NmsAuth) options = await globalThis.NmsAuth.prepare(options, path);
  if (['POST','PUT','DELETE'].includes(options.method?.toUpperCase()) && !options.headers?.['X-Admin-Token']?.trim()
      && options.headers?.['X-NMS-Local-Auth'] !== '1') {
    throw new Error('请先在导航“运行 → 采集管理”填写管理令牌。');
  }
  const {response, body} = await globalThis.NmsRequest(base + path, options);
  if (!response.ok || body.status !== 'ok') {
    let message = body.error?.message || `HTTP ${response.status}`;
    if (response.status === 401) {
      message = globalThis.NmsAuth?.local ? '本机保存的授权已失效，请更新本机加密凭据并重新打开连接。'
        : '管理令牌不正确，请在“运行 → 采集管理”核对个人令牌或服务的 NMS_API_TOKEN。';
    } else if (response.status === 503 && message === 'write operations require NMS_API_TOKEN') {
      message = '当前服务未启用管理写入。本地交互测试请使用 local 模式并设置管理令牌。';
    }
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return body.data;
}
function localTime(value) { return value ? new Date(value).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai'}) : '未知'; }
function show(value) { return value === null || value === undefined || value === '' ? '未知' : String(value); }
function badge(value) {
  const span = document.createElement('span'); span.className = 'badge ' + String(value || '').replace(/[^a-z]/g, '');
  span.textContent = named(value); span.setAttribute('title', show(value)); return span;
}
function alertSummary(text) {
  const span = document.createElement('span');
  span.className = 'alert-summary';
  const value = String(text || '暂无证据摘要');
  span.textContent = value.length > 90 ? value.slice(0, 89) + '…' : value;
  return span;
}
function alertLink(kind, id) {
  const link = document.createElement('a');
  link.href = `/${kind}/${encodeURIComponent(id)}`;
  link.textContent = '查看详情';
  link.setAttribute('aria-label', `查看${kind === 'events' ? '故障告警' : '安全风险'} #${id} 详情`);
  return link;
}
function riskSummary(item) {
  const evidence = item.evidence || {};
  if (evidence.summary) return evidence.summary;
  if (evidence.interface_id) return `接口 ${evidence.interface_id} 利用率达到 ${evidence.threshold_pct ?? '配置的'}% 阈值`;
  if (evidence.port) return `TCP/${evidence.port} 观测状态：${evidence.observed_state || '未知'}；依据服务基线检查`;
  return evidence.basis || '规则触发记录；完整证据见详情';
}
// Only the local inbound SYN addresses configured for live collectors are in scope.
function passiveScope(live) {
  const targets = new Set(), online = new Set();
  for (const item of live) {
    for (const address of item.config?.target_addresses || []) {
      targets.add(address);
      if (item.effective_state === 'running' && !item.stale) online.add(address);
    }
  }
  const host = live.every(item => item.device_id === 'dev') ? 'DEV' : '监听主机';
  return `仅 ${host} 入站 TCP SYN · ${targets.size ? online.size + '/' + targets.size + ' 个目标地址正常监听' : '目标地址未知'}`;
}
function renderScanStatus(data) {
  const states = {starting:'启动中',running:'监听中',degraded:'采集有丢失或中断',stale:'心跳过期',stopped:'已停止',error:'监听失败'};
  const live = data.items.filter(item => item.data_source === 'live');
  const healthy = live.filter(item => item.effective_state === 'running' && !item.stale);
  const summary = !live.length ? '尚未接入扫描监听，无法判断是否存在外部扫描。'
    : `真实监听 ${healthy.length}/${live.length} 个在线且无近期已知采集缺口。` +
      (healthy.length < live.length ? '部分或全部监听异常，无法排除外部扫描。' : '');
  $('scan-summary').textContent = summary + (data.note || '') +
    (live.length < data.items.length ? '演示样例不代表现场观测。' : '');
  if (live.length) {
    const scope = badge(passiveScope(live));
    scope.className = 'badge partial';
    scope.style.whiteSpace = 'normal';
    const note = document.createElement('span');
    note.textContent = ' 只统计表中配置的本机目标地址。其他节点、UDP、无 SYN 的探测和低于阈值的流量不在判断范围内。';
    $('scan-summary').append(scope, note);
  }
  table('scan-sensors', ['监听点 / 来源','状态','覆盖地址','内部网段','阈值','最近心跳','最近 SYN','观测 / 丢失'], data.items.map(item => {
    const c = item.config || {}, counts = item.counters || {};
    return [`${item.device_id} · ${item.sensor_id} · ${named(item.data_source)}`,
      `${states[item.effective_state] || '未知'}${item.error ? '：'+item.error : ''}`,
      (c.target_addresses || []).join('、'), (c.internal_networks || []).join('、') || '未定义；来源归属未知',
      `60 秒 ≥${c.fast_port_threshold} 端口；15 分钟 ≥${c.slow_port_threshold} 端口 / ≥${c.slow_active_minutes} 个分钟`,
      localTime(item.updated_at), localTime(item.last_packet_at),
      `SYN ${counts.syn_packets ?? '未知'}；内核丢失 ${counts.kernel_drops ?? '未知'}；容量丢失 ${counts.capacity_drops ?? '未知'}；时钟/轮询中断 ${counts.clock_gaps ?? '未知'}`];
  }));
}
function shortTime(value) {
  return value ? new Date(value).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit'}) : '未知';
}
function dashEmpty(id, text) {
  const note = document.createElement('p');
  note.className = 'dash-empty';
  note.textContent = text;
  $(id).replaceChildren(note);
}
function dashFact(term, value) {
  const row = document.createElement('div');
  const name = document.createElement('dt');
  name.textContent = term;
  const detail = document.createElement('dd');
  detail.textContent = value;
  row.append(name, detail);
  return row;
}
function dashRow(href, badgeValue, title, meta, when) {
  const link = document.createElement('a');
  link.className = 'dash-row';
  link.href = href;
  const head = document.createElement('span');
  head.className = 'dash-row-head';
  head.append(badge(badgeValue));
  const strong = document.createElement('strong');
  strong.textContent = title;
  head.append(strong);
  const time = document.createElement('span');
  time.className = 'dash-row-time';
  time.textContent = when ? shortTime(when) : '查看 →';
  const note = document.createElement('span');
  note.className = 'dash-row-meta';
  note.textContent = meta;
  link.append(head, note, time);
  return link;
}
function scanStatusLine(scan) {
  if (!scan) return '读取失败，状态未知';
  if (!scan.items.length) return '尚未接入，无法判断是否被扫描';
  const liveSensors = scan.items.filter(item => item.data_source === 'live');
  if (!liveSensors.length) return '仅有演示传感器，未接入真实监听';
  const healthy = liveSensors.filter(item => item.effective_state === 'running' && !item.stale).length;
  return `真实监听 ${healthy}/${liveSensors.length} 个在线 · ${passiveScope(liveSensors)}`;
}
function renderDashboard({health, overview, scan, devices, events, risks, unknownMachines}) {
  const status = $('dash-status');
  status.replaceChildren();
  const sources = [...new Set((devices || []).map(item => item.data_source).filter(Boolean))].map(named);
  const run = overview?.latest_collector_run;
  const mode = health ? (health.live_enabled ? '实时采集已启用' : '只读历史；实时采集未启用') : '运行状态读取失败';
  status.append(
    dashFact('采集模式', mode),
    dashFact('最近采集', run ? `第 ${run.run_id} 轮 · ${localTime(run.finished_at || run.started_at)} · ${named(run.state)}` : overview ? '尚无采集轮次' : '概览读取失败'),
    dashFact('被动监听', scanStatusLine(scan)),
    dashFact('数据来源', sources.length ? sources.join('、') : '未知'),
  );

  if (events === null) dashEmpty('dash-events', '告警读取失败，请刷新重试');
  else if (!events.length) {
    dashEmpty('dash-events', '暂无已证实的故障' + (unknownMachines ? `，${unknownMachines} 台机器仍缺少有效观测` : ''));
    const count = overview?.counts.observation_events;
    if (count) {
      const link = document.createElement('a'); link.className = 'review-link'; link.href = '#fault/observations';
      link.textContent = '查看 '+count+' 条观察记录 →'; $('dash-events').append(link);
    }
  }
  else {
    const types = {ping_unreachable:'主机连续不可达', interface_oper_down:'接口运行状态异常'};
    $('dash-events').replaceChildren(...events.slice(0, 5).map(item => dashRow(`/events/${item.event_id}`, item.state,
      (types[item.type] || item.type) + ' · ' + (item.interface_id || item.device_id),
      `#${item.event_id} · ${item.acknowledged_at ? '已确认' : '待确认'} · ${named(item.data_source)}`, item.last_seen)));
  }

  const unresolved = risks === null ? null : risks.filter(item => item.state !== 'resolved')
    .sort((a, b) => Date.parse(b.last_seen) - Date.parse(a.last_seen));
  if (unresolved === null) dashEmpty('dash-risks', '风险读取失败，请刷新重试');
  else if (!unresolved.length) dashEmpty('dash-risks', '暂无未解除风险');
  else {
    const {default_snmp_risks: defaults, scan_observations: scans} = overview?.counts || {};
    const isDefault = r => r.data_source === 'live' && r.rule_id === 'snmp_common_default_read_access';
    const isScan = r => r.data_source === 'live' && r.rule_id.startsWith('tcp_port_scan_');
    const rows = [];
    // A repeated device rule can take up the entire five-record API window.
    if (scans && !unresolved.some(isScan)) {
      rows.push(dashRow('#security/scans', 'review', '入站探测 · '+scans+' 条', '查看来源范围和监听时间'));
    }
    if (defaults > 1 || (defaults && !unresolved.some(isDefault))) {
      rows.push(dashRow('#security', 'review', '默认 SNMP 配置可读 · '+defaults+' 条', 'DEV 读取成功，其他网络的访问范围未知'));
    }
    for (const item of unresolved) {
      if (defaults > 1 && isDefault(item)) continue;
      rows.push(dashRow(`/risks/${item.risk_id}`, 'review', named(item.rule_id) + ' · ' + item.device_id,
        `#${item.risk_id} · ${named(item.state)} · ${named(item.data_source)}`, item.last_seen));
    }
    $('dash-risks').replaceChildren(...rows.slice(0, 5));
  }
}
function scrollHint(root) {
  // Tables stay full width and scroll sideways on narrow screens; a one-line
  // hint appears only when the rendered table is actually wider than its box.
  const parent = root.parentElement;
  if (!parent || typeof root.scrollWidth !== 'number' || typeof root.clientWidth !== 'number') return;
  const next = root.nextElementSibling;
  const hint = next?.classList.contains('scroll-hint') ? next : null;
  const needed = root.scrollWidth > root.clientWidth + 4;
  if (needed && !hint) {
    const note = document.createElement('p');
    note.className = 'scroll-hint';
    note.textContent = '表格较宽，可左右滑动查看完整列。';
    if (parent.insertBefore) parent.insertBefore(note, root.nextSibling);
  } else if (!needed && hint) hint.remove();
}
// A hidden subpage has zero width until the user opens it.
const tableObserver = typeof ResizeObserver === 'function'
  ? new ResizeObserver(entries => entries.forEach(entry => scrollHint(entry.target))) : null;
function table(id, headers, rows, note = '') {
  tableObserver?.observe($(id));
  const root = $(id); root.replaceChildren();
  if (!rows.length) { const p = document.createElement('p'); p.className = 'empty'; p.textContent = '暂无记录'; root.append(p); scrollHint(root); return; }
  const t = document.createElement('table'), head = document.createElement('thead'), tr = document.createElement('tr');
  for (const h of headers) { const th = document.createElement('th'); th.textContent = h; tr.append(th); } head.append(tr); t.append(head);
  const body = document.createElement('tbody');
  const size = 10;
  const page = Math.min(tablePages.get(id) || 0, Math.max(0, Math.ceil(rows.length / size) - 1));
  tablePages.set(id, page);
  for (const cells of rows.slice(page * size, (page + 1) * size)) {
    const row = document.createElement('tr');
    for (const value of cells) {
      const td = document.createElement('td');
      if (typeof value === 'number' && Number.isFinite(value)) td.className = 'num';
      td.append(value instanceof Node ? value : document.createTextNode(show(value)));
      row.append(td);
    }
    body.append(row);
  }
  t.append(body); root.append(t);
  if (rows.length > size) {
    const pager = document.createElement('div'); pager.className = 'pager';
    const prev = document.createElement('button'), next = document.createElement('button'), info = document.createElement('span');
    prev.textContent = '上一页'; next.textContent = '下一页';
    prev.disabled = page === 0; next.disabled = (page + 1) * size >= rows.length;
    info.textContent = `第 ${page * size + 1}–${Math.min((page + 1) * size, rows.length)} 条 · 共 ${rows.length} 条`;
    for (const [button, step] of [[prev,-1],[next,1]]) button.addEventListener('click', () => {
      tablePages.set(id, page + step); table(id, headers, rows, note);
    });
    pager.append(prev,info,next); root.append(pager);
  }
  if (note) {
    const hint = document.createElement('p'); hint.className = 'footer-note';
    hint.textContent = note; root.append(hint);
  }
  scrollHint(root);
}
function failed(id, error) { $(id).textContent = `读取失败：${error.message}`; }
function riskQuery() {
  const params = new URLSearchParams();
  for (const key of ['state', 'device_id', 'from', 'to']) if (riskFilters[key]) params.set(key, riskFilters[key]);
  const query = params.toString();
  return query ? `?${query}` : '';
}
function renderPolicy(data) {
  const root = $('security-policy'); root.replaceChildren();
  const scan = data.scan;
  const duration = seconds => seconds % 60 === 0 && seconds > 60 ? (seconds / 60) + ' 分钟' : seconds + ' 秒';
  const cards = [
    ['关键服务中断', '在服务基线勾选“关键服务”并保存。单次检查明确拒绝连接才提示，超时保留原状态。重新开放并复查后解除。不会额外探测。'],
    ['路由与地址', '连续两次完整路由表均出现相同变化，或两个逻辑节点的完整地址表连续两次记录同一实验地址时提醒。需排除维护变更和共享地址。'],
    ['SNMP 持续失联与重启', '连续 3 次运行时间查询超时才提示失联。运行时间异常回退提示疑似重启，恢复连续递增后解除。不能据此认定整机断电。'],
    ['持续高时延与抖动', '连续 3 轮往返时延 ≥100 ms 或连续 3 次相邻轮均值变化 ≥50 ms 时提醒。连续 2 次低于对应阈值后解除。无效回包打断计数。'],
    ['风险级别', data.risk_level_note || '所有线索固定为警告级；只表示需要核实，不代表已验证漏洞。'],
    ['被动扫描阈值', `${scan.source_note || ''}${duration(scan.fast_window_seconds)}内 ≥${scan.fast_port_threshold} 个 TCP 端口，或 ${duration(scan.slow_window_seconds)}内 ≥${scan.slow_port_threshold} 个端口且跨至少 ${scan.slow_active_minutes} 个分钟。连续正常监听且 ${duration(scan.quiet_seconds)}未再命中才解除。${scan.limitations || ''}`],
    ['主动端口检查', `协议 ${data.service_probe.protocols.join('、')}；超时 ${data.service_probe.timeout_s} 秒；先保存基线才能检查；每次检查写入 ${data.service_probe.writes_history.join('、')}。`],
    ['高利用率', `接口最近 ${data.utilization.consecutive_samples} 条连续有效实网样本采用同一参考带宽，且每条至少一个方向 ≥${data.utilization.threshold_pct}% 才提示。高负载不能证明拥塞或攻击。`],
    ['状态写入方', `actor 记录 ${data.actors.map(x => `${x}`).join('、')}：${data.actor_note}`],
  ];
  for (const [title, text] of cards) {
    const card = document.createElement('article'); card.className = 'rule-card';
    const h4 = document.createElement('h4'); h4.textContent = title;
    const p = document.createElement('p'); p.className = 'footer-note'; p.textContent = text;
    card.append(h4, p); root.append(card);
  }
}
function serviceState(value) {
  return {open:'开放', closed:'关闭（连接被拒绝）', unavailable:'未知（未能确认）'}[value] || show(value);
}
function serviceChangeLabel(change) {
  if (change.from_state === 'unavailable') {
    if (change.to_state === 'open') return '由未知转为开放';
    if (change.to_state === 'closed') return '由未知转为关闭';
  }
  return changeTypeNames[change.change_type] || show(change.change_type);
}
function renderServiceChanges(result, failures) {
  if (result.status === 'rejected') { failures.push('服务变化'); failed('service-changes', result.reason); return; }
  renderResource(result, '服务变化', 'service-changes', ['编号', '设备', '端口', '协议', '变化', '状态', '观测时间', '来源'],
    items => items.map(x => [x.change_id, x.device_id, x.port, x.protocol,
      serviceChangeLabel(x),
      `${serviceState(x.from_state)} → ${serviceState(x.to_state)}`, localTime(x.observed_at), badge(x.data_source)]), failures);
}
const requiredMarker = '[NMS:REQUIRED]';
function requiresService(item) {
  return Boolean(item?.allowed && item.note?.trim().split(/\s+/,1)[0] === requiredMarker);
}
function baselineNote(item) {
  return requiresService(item) ? item.note.trim().slice(requiredMarker.length).trim() : item?.note || '';
}
function syncBaselineForm() {
  const deviceId = $('baseline-device').value;
  const port = Number($('baseline-port').value);
  const saved = cachedBaselines.find(item => item.device_id === deviceId && item.port === port);
  $('baseline-allowed').value = saved ? String(Boolean(saved.allowed)) : 'false';
  $('baseline-note').value = baselineNote(saved);
  if ($('baseline-required')) $('baseline-required').checked = requiresService(saved);
  $('baseline-current').textContent = saved
    ? `已载入 ${deviceId}:${port} 的基线。${requiresService(saved) ? '关键服务，明确拒绝连接时提醒。' : saved.allowed ? '允许开放，关闭时不告警。' : '预期关闭。'}`
    : baselineCatalogComplete
      ? `${deviceId}:${port || '未选端口'} 尚无已保存基线；请核对预期状态后保存。`
      : '当前列表不完整，未能核对所选端口的基线。保存前请先核实已有配置。';
}
function describeRegistrations({items, total}) {
  const note = $('config-tab-devices')?.querySelector?.('.footer-note');
  if (!note) return;
  if (!items.length || items.length < total || items.some(d => !d.node_id)) {
    note.textContent = '登记标识保留每个管理地址和测试角色。概览按逻辑节点归并。';
    return;
  }
  const groups = new Map();
  for (const {node_id, device_id} of items) {
    if (!groups.has(node_id)) groups.set(node_id, []);
    groups.get(node_id).push(device_id);
  }
  const aliases = [...groups].filter(([,ids]) => ids.length > 1)
    .map(([node,ids]) => ids.join('、') + ' 归入 ' + node + '。');
  note.textContent = items.length + ' 个登记标识 · ' + groups.size + ' 个逻辑节点。' +
    aliases.join('') + '此处保留各地址与测试角色，概览按逻辑节点计数。';
}
function renderResource(result, name, id, headers, rows, failures) {
  if (result.status === 'rejected') {
    if (configFilters.has(id)) configFilters.get(id).bar.hidden = true;
    failures.push(name);
    failed(id, result.reason);
    return {items:[]};
  }
  const {items, total} = result.value;
  const note = total > items.length ? `本次载入 ${items.length} / ${total} 条；完整记录可通过分页 API 查询。` : '';
  if (['interfaces','routes','interface-addresses','network-discoveries'].includes(id))
    renderConfigTable(id, headers, rows, items, note);
  else table(id, headers, rows(items), note);
  return result.value;
}

// Scope each tab locally. Performance selectors still need the complete interface list.
const configFilters = new Map();
function renderConfigTable(id, headers, rows, items, note) {
  let filter = configFilters.get(id);
  if (!filter) {
    const bar = document.createElement('div'), label = document.createElement('label');
    const select = document.createElement('select'), count = document.createElement('span');
    bar.className = 'config-filter';
    label.textContent = '设备';
    count.setAttribute('role','status');
    label.append(select); bar.append(label, count);
    $(id).before(bar);
    filter = {bar, select, count};
    select.addEventListener('change', () => { tablePages.set(id,0); filter.render(); });
    configFilters.set(id, filter);
  }
  const devices = [...new Set(items.map(x => x.device_id).filter(Boolean))].sort();
  const previous = filter.select.value;
  setOptions(filter.select, ['',...devices].map(value => ({value})), previous, x => deviceName(x.value) || '所有设备');
  if (previous !== filter.select.value) tablePages.set(id,0);
  filter.bar.hidden = devices.length < 2;
  filter.render = () => {
    const selected = filter.select.value;
    const subset = selected ? items.filter(x => x.device_id === selected) : items;
    filter.count.textContent = `显示 ${subset.length} / ${items.length} 条已载入记录`;
    table(id, headers, rows(subset), note);
  };
  filter.render();
}

const SVG_NS = 'http://www.w3.org/2000/svg';
function svgNode(name, attributes = {}, text = '') {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
  if (text) node.textContent = text;
  return node;
}
function renderTopology(topology) {
  if (topology.machine_graph && typeof NmsTopology !== 'undefined') {
    const graph=topology.machine_graph;
    NmsTopology.render(graph);
    $('topology-summary').textContent=`${graph.machine_count} 个机器节点，${graph.registered_address_count} 条管理地址登记。${graph.note}`;
    table('topology-edges',['关系','接口子网','状态','判断依据'],graph.edges.map(e=>[`${e.source} → ${e.target}`,e.network,e.health.label,e.health.reasons.join('；')]));
    $('identity-candidates').textContent='节点按 2026-11-17 扫描地址表与回环身份核对归并；测试角色保留，物理机数量仍需课程资源清单确认。';
    return;
  }
  const observed = topology.edges.filter(edge => edge.kind === 'ip_subnet');
  const documents = topology.edges.filter(edge => edge.data_source === 'document');
  $('topology-summary').textContent = `${topology.nodes.length} 个节点；${observed.length} 条采样子网关系，${documents.length} 条文档关系。${topology.note}`;
  table('topology-edges', ['对象', '子网', '接口/IP', '依据', '采样时间', '来源'], topology.edges.map(edge => [
    edge.source, topology.nodes.find(node => node.node_id === edge.target)?.label || edge.target,
    edge.interface_id ? `${edge.interface_id} · ${edge.address} / ${edge.mask}` : '未实测',
    edge.basis, localTime(edge.sampled_at), badge(edge.data_source)
  ]));
  $('identity-candidates').textContent = topology.identity_candidates?.length
    ? '可能指向同一 SNMP 代理的候选地址：' + topology.identity_candidates.map(group => group.device_ids.join('、')).join('；') + '。尚未归并物理设备。'
    : '设备身份按候选地址保留；当前没有充分依据归并物理设备。';
  const root = $('topology-diagram'); root.replaceChildren();
  if (!topology.nodes.length) return;
  const devices = topology.nodes.filter(node => node.role !== 'subnet');
  const subnets = topology.nodes.filter(node => node.role === 'subnet');
  const height = Math.max(220, Math.max(devices.length, subnets.length) * 54 + 55);
  const svg = svgNode('svg', {viewBox:`0 0 960 ${height}`, role:'img', 'aria-label':'设备与子网关系图'});
  svg.append(svgNode('title', {}, '实线为采样得到的子网归属，虚线为课程文档关系；不表示物理直连'));
  const positions = new Map();
  devices.forEach((node, index) => positions.set(node.node_id, {x:20, y:35 + index*54, width:250}));
  subnets.forEach((node, index) => positions.set(node.node_id, {x:650, y:35 + index*54, width:280}));
  for (const edge of topology.edges) {
    const source = positions.get(edge.source), target = positions.get(edge.target);
    if (!source || !target) continue;
    const line = svgNode('line', {x1:source.x+source.width, y1:source.y+16, x2:target.x, y2:target.y+16,
      stroke:edge.data_source === 'live' ? '#087c78' : edge.data_source === 'sample' ? '#7950b8' : '#8797a5',
      'stroke-width':edge.kind === 'ip_subnet' ? 2.5 : 1.5,
      'stroke-dasharray':edge.kind === 'ip_subnet' ? 'none' : '6 5'});
    line.append(svgNode('title', {}, `${edge.source} → ${edge.target} · ${edge.basis} · ${edge.data_source} · ${localTime(edge.sampled_at)}`));
    svg.append(line);
  }
  for (const node of topology.nodes) {
    const p = positions.get(node.node_id);
    if (!p) continue;
    svg.append(svgNode('rect', {x:p.x, y:p.y, width:p.width, height:34, rx:6, fill:'#edf5f8', stroke:'#b2cbd5'}));
    svg.append(svgNode('text', {x:p.x+10, y:p.y+22, fill:'#173b50', 'font-size':14},
      node.role === 'subnet' ? node.label : `${node.node_id} · ${node.address || ''}`));
  }
  root.append(svg);
}
// Network rates use decimal multiples. Keep counters and API values unscaled.
function formatRate(bps) {
  if (!Number.isFinite(bps) || bps < 0) return '未知';
  if (bps > 0 && bps < 0.01) return '<0.01 bit/s';
  const units = ['bit/s', 'kbps', 'Mbps', 'Gbps', 'Tbps'];
  let index = 0;
  while (bps >= 999.995 && index < units.length - 1) {
    bps /= 1000;
    index++;
  }
  return Number(bps.toFixed(2)) + ' ' + units[index];
}
function rateLabel(bps) {
  const label = document.createElement('span');
  label.textContent = formatRate(bps);
  if (Number.isFinite(bps) && bps >= 0) label.title = bps + ' bit/s';
  return label;
}
// Inventory references, administrator settings and recorded denominators are
// different facts. A changed setting never relabels a historical percentage.
const interfaceCapacity = (() => {
  const origins = {configured:'管理员设定', snmp:'SNMP 上报', local:'本机上报', sample:'样例预设',
    legacy:'早期记录', unknown:'未知'};
  const valid = n => Number.isSafeInteger(n) && n > 0;
  function speed(row) {
    return Object.hasOwn(row, 'effective_reference_bps') ? row.effective_reference_bps : row.reference_speed_bps;
  }
  function label(row, historical = false) {
    const value = historical ? row.reference_speed_bps : speed(row);
    if (!valid(value)) return row.reference_source === 'legacy' ? '早期记录未存参考值' : '参考带宽未知';
    const origin = origins[row.reference_source] || (row.data_source === 'sample' ? '样例预设' : '设备上报');
    return formatRate(value) + ' · ' + origin;
  }
  const make = (tag, text, cls) => {
    const element = document.createElement(tag);
    if (text) element.textContent = text;
    if (cls) element.className = cls;
    return element;
  };
  function jump(id) {
    const select = $('metric-trend-interface');
    if (!currentInterfaces.some(row => row.interface_id === id)) return;
    select.value = id;
    select.dispatchEvent(new Event('change', {bubbles:true}));
    location.hash = '#performance/rates';
  }
  function link(row) {
    const button = make('button', label(row), 'capacity-link');
    button.type = 'button';
    button.setAttribute('aria-label', row.interface_id + ' · ' + label(row) + '，查看接口速率');
    button.onclick = () => jump(row.interface_id);
    return button;
  }

  let ports = [], key = '', saved = null, busy = false;
  function inventory(graph, rows) {
    const linked = new Set((graph?.edges || []).flatMap(edge =>
      (edge.endpoints || []).filter(end => !/^127[.]/.test(end.address || '')).map(end => end.interface_id)));
    ports = rows.filter(row => linked.has(row.interface_id) &&
      !/^(?:lo\d*|loopback\d*)(?:\s|$)/i.test(row.description || ''));
  }
  function show(id) {
    const root = $('interface-capacity');
    if (!root) return;
    const row = currentInterfaces.find(item => item.interface_id === id);
    root.hidden = !row;
    if (!row) { root.replaceChildren(); key = ''; return; }
    const known = valid(speed(row));
    const configured = valid(row.configured_reference_bps);
    const available = ports.filter(p => valid(speed(p))).length;
    const selected = ports.some(p => p.interface_id === id);
    const signature = JSON.stringify([id, row.data_source, row.reference_speed_bps, speed(row),
      row.reference_source, row.reference_updated_at, ports.length, available, selected]);
    if (key === signature) return; // Preserve an open editor during background refresh.
    key = signature;
    if (saved?.id !== id) saved = null;
    root.className = known ? 'capacity-known' : 'capacity-unknown';
    const header = make('div', '', 'capacity-head'), main = make('div'), counts = make('div');
    main.append(make('span', '参考带宽 · ' + id), make('strong', known ? label(row) : '未知'));
    const countTitle = row.data_source === 'sample' ? '样例接口' : '拓扑关联接口 · 不含回环';
    counts.append(make('span', countTitle), make('b', row.data_source === 'sample' ? '构造数据' :
      ports.length ? available + ' / ' + ports.length + ' 已知 · ' + (ports.length - available) + ' 未知' :
      '暂无接口映射'));
    const compare = make('button', '查看历史速率偏离 →', 'secondary');
    compare.type = 'button';
    compare.onclick = () => {
      if (globalThis.NmsAnalytics?.openRate) globalThis.NmsAnalytics.openRate(id, row.data_source);
      else location.hash = '#performance/history';
    };
    header.append(main, counts, compare);
    const explanation = make('p', known ?
      '采样时按入、出方向分别计算利用率。历史百分比保留当时的参考值。' :
      '保留实测速率，暂停计算利用率和持续高利用率告警。可对比历史波动，不能据此判断链路饱和。');
    if (configured) explanation.textContent += ' 设备原值' +
      (valid(row.reference_speed_bps) ? ' ' + formatRate(row.reference_speed_bps) : '未知') +
      '，设定于 ' + localTime(row.reference_updated_at) + '（北京）。';
    const status = make('div', saved?.message, 'capacity-result');
    status.setAttribute('role', 'status');
    root.replaceChildren(header, explanation, status);
    if (!Object.hasOwn(row, 'effective_reference_bps')) return;
    const editor = make('details'), form = make('form', '', 'capacity-form');
    const input = make('input'), field = make('label', '参考带宽（Mbps）');
    input.required = true;
    input.type = 'number';
    input.min = '0.000001';
    input.max = '4294967295';
    input.step = '0.000001';
    input.placeholder = '请填写已核实的值';
    if (configured) input.value = String(row.configured_reference_bps / 1000000);
    field.append(input);
    const submit = make('button', '保存参考值'), clear = make('button', '清除设定', 'secondary');
    submit.type = 'submit';
    clear.type = 'button';
    clear.hidden = !configured;
    form.append(field, submit, clear);
    editor.append(make('summary', '管理员设置 · ' + id), form, make('p',
      '仅使用设备规格或已核实的配置。保存后优先采用设定值，清除后恢复设备上报值。仅影响后续采样，不修改设备。'));
    const review = make('details'), records = make('ol'), more = make('button', '查看变更记录', 'secondary');
    more.type = 'button';
    const feedback = make('p');
    feedback.setAttribute('role', 'status');
    review.append(make('summary', '参考带宽变更历史'), make('p',
      '仅管理员可查看。授权标识用于区分不同令牌，共用令牌时无法区分个人。'), records, more, feedback);
    root.append(editor, review);
    let before = null;
    more.onclick = async () => {
      if (signature !== key || more.disabled) return;
      more.disabled = true;
      feedback.textContent = '正在读取变更记录…';
      try {
        let path = '/interfaces/reference-history?interface_id=' + encodeURIComponent(id);
        if (before) path += '&before=' + before;
        const page = await api(path, {headers:{'X-Admin-Token':$('admin-token').value}});
        if (signature !== key || page.interface_id !== id) return;
        for (const change of page.items) {
          const action = {set:'设定',update:'修改',clear:'清除'}[change.action];
          const value = (bps, origin) => valid(bps) ? formatRate(bps) + '（' + origins[origin] + '）' : '未知';
          records.append(make('li', localTime(change.changed_at) + ' · ' +
            (change.data_source === 'sample' ? '样例' : '实网') + ' · ' + action + ' · ' +
            value(change.old_bps,change.old_source) + ' → ' + value(change.new_bps,change.new_source) +
            ' · 授权标识 ' + change.actor));
        }
        before = page.next_before;
        more.hidden = !before;
        more.textContent = '查看更多';
        feedback.textContent = records.children.length ? '' : '此接口暂无变更记录。';
      } catch (error) {
        feedback.textContent = '读取失败，' + error.message;
      } finally {
        more.disabled = false;
      }
    };

    async function write(mbps) {
      if (signature !== key || id !== $('metric-trend-interface').value) return;
      if (busy) { status.textContent = '正在保存，请稍后再试。'; return; }
      busy = true;
      status.textContent = '正在保存…';
      submit.disabled = clear.disabled = input.disabled = true;
      try {
        const result = await api('/interfaces/reference-speed', {
          method:'PUT', headers:{'Content-Type':'application/json','X-Admin-Token':$('admin-token').value},
          body:JSON.stringify({interface_id:id, mbps}),
        });
        if (result.interface_id !== id) throw new Error('接口返回不一致，请刷新核对。');
        if ($('metric-trend-interface').value === id) {
          saved = {id, message:(mbps === null ? '已清除设定' : '已保存参考值') + '，历史样本保持不变。'};
          Object.assign(row, result);
          key = '';
          show(id);
        }
        refresh();
      } catch (error) {
        status.textContent = '保存失败，' + error.message;
      } finally {
        busy = false;
        submit.disabled = clear.disabled = input.disabled = false;
      }
    }
    form.onsubmit = event => {
      event.preventDefault();
      const mbps = Number(input.value);
      if (!Number.isFinite(mbps) || mbps < 0.000001 || mbps > 4294967295) {
        status.textContent = '请输入有效的正数，最小单位为 1 bit/s。';
        return;
      }
      return write(mbps);
    };
    clear.onclick = () => write(null);
  }
  return {inventory, show, label, link};
})();

function formatAxisValue(value, unit) {
  if (unit === 'ms' && value < 1) return `${value.toFixed(3)} ms`;
  if (unit === 'bit/s') return formatRate(value);
  return `${value.toFixed(value >= 10 ? 1 : 2)} ${unit}`;
}
// A display boundary, independent of the collector's rate validation rules.
const trendGapMs = 5 * 60_000;
function trendValue(sample, item) {
  const value = item.read ? item.read(sample) : sample[item.field];
  if (!Number.isFinite(Date.parse(sample.sampled_at)) || !Number.isFinite(value) || value < 0) return null;
  if (item.isValid && !item.isValid(sample)) return null;
  if (item.field === 'loss_pct' && value > 100) return null;
  return value;
}
function separateTrends(a, b) {
  return a.data_source !== b.data_source || Date.parse(b.sampled_at) - Date.parse(a.sampled_at) > trendGapMs;
}
const chartClock = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
});
const chartTimestamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', year:'numeric', month:'2-digit', day:'2-digit',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
});
// Hidden subpages acquire a width only after selection.
const chartModels = new Map();
const chartObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
  for (const {target} of entries) {
    const model = chartModels.get(target);
    if (model && target.clientWidth && target.clientWidth !== model.width)
      renderLineChart(target.id, model.samples, model.series);
  }
}) : null;
function renderLineChart(containerId, samples, series) {
  const root = $(containerId);
  root.replaceChildren();
  const points = samples.map(sample => ({sample, time:Date.parse(sample.sampled_at),
    values:series.map(item => trendValue(sample, item))}));
  const valid = points.filter(point => point.values.some(value => value !== null));
  if (!valid.length) {
    chartModels.delete(root);
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '所选时间范围内没有可绘制的有效样本；无效采样请查看下方明细。';
    root.append(empty);
    // An empty chart should not reserve a full chart row next to a populated one.
    root.parentElement?.classList?.toggle('chart-empty', true);
    return;
  }
  root.parentElement?.classList?.toggle('chart-empty', false);

  chartModels.set(root, {samples, series, width:root.clientWidth});
  chartObserver?.observe(root);
  const width = Math.max(300, root.clientWidth || 640), height = width < 440 ? 198 : 238;
  const left = series[0].unit === 'bit/s' ? 98 : 75, right = 14, top = 15, bottom = 35;
  const plotWidth = width - left - right, plotHeight = height - top - bottom;
  const maxValue = Math.max(...valid.flatMap(point => point.values).filter(value => value !== null));
  const scaleMax = maxValue > 0 ? Math.min(series[0].field === 'loss_pct' ? 100 : Infinity, maxValue * 1.08) : 1;
  const firstTime = valid[0].time, lastTime = valid[valid.length - 1].time;
  const timeSpan = lastTime - firstTime;
  const xAt = time => left + plotWidth * (timeSpan ? (time - firstTime) / timeSpan : .5);
  const yAt = value => top + plotHeight * (1 - value / scaleMax);
  const titleId = `${containerId}-title`;
  const svg = svgNode('svg', {viewBox:`0 0 ${width} ${height}`, role:'img', 'aria-labelledby':titleId});
  svg.append(svgNode('title', {id:titleId}, `${series.map(item => item.label).join('、')}趋势`));
  svg.append(svgNode('desc', {}, `按北京时间排列，共 ${valid.length} 条有效样本。缺测处断开。`));

  for (let tick = 0; tick <= 4; tick += 1) {
    const value = scaleMax * (1 - tick / 4), y = yAt(value);
    svg.append(svgNode('line', {x1:left, y1:y, x2:width-right, y2:y, class:'chart-gridline'}));
    svg.append(svgNode('text', {x:left-10, y:y+4, 'text-anchor':'end', class:'chart-axis'}, formatAxisValue(value, series[0].unit)));
  }
  svg.append(svgNode('line', {x1:left, y1:top, x2:left, y2:top+plotHeight, class:'chart-axis-line'}));
  svg.append(svgNode('line', {x1:left, y1:top+plotHeight, x2:width-right, y2:top+plotHeight, class:'chart-axis-line'}));
  const axisTicks = !timeSpan ? 1 : timeSpan < 2000 || plotWidth < 240 ? 2 : 3;
  for (let tick = 0; tick < axisTicks; tick += 1) {
    const fraction = axisTicks === 1 ? .5 : tick / (axisTicks - 1);
    const x = left + plotWidth * fraction;
    svg.append(svgNode('line', {x1:x, y1:top, x2:x, y2:top+plotHeight, class:'chart-gridline', 'stroke-dasharray':'2 5'}));
    svg.append(svgNode('text', {x, y:height-14, 'text-anchor':axisTicks === 1 ? 'middle' : tick === 0 ? 'start' : tick === axisTicks - 1 ? 'end' : 'middle',
      class:'chart-axis'}, chartClock.format(firstTime + timeSpan * fraction)));
  }

  for (const [column, item] of series.entries()) {
    let segment = [];
    const drawSegment = () => {
      if (segment.length > 1) {
        const baseline = top + plotHeight;
        const area = `M${segment[0].x},${baseline} ` + segment.map(point => `L${point.x},${point.y}`).join(' ')
          + ` L${segment[segment.length-1].x},${baseline} Z`;
        svg.append(svgNode('path', {d:area, fill:item.color, 'fill-opacity':'0.08', stroke:'none'}));
        svg.append(svgNode('polyline', {points:segment.map(point => `${point.x},${point.y}`).join(' '),
          fill:'none', stroke:item.color, 'stroke-width':2.5, 'stroke-linecap':'round', 'stroke-linejoin':'round'}));
      }
      for (const point of segment) {
        const circle = svgNode('circle', {cx:point.x, cy:point.y, r:segment.length === 1 ? 3 : 2, fill:item.color});
        const number = point.sample.sample_id ?? point.sample.metric_id;
        let observed = item.field === 'rtt_ms' ? point.value + ' ms' : formatAxisValue(point.value, item.unit);
        if (item.unit === 'bit/s' && observed !== point.value + ' bit/s') observed += `（${point.value} bit/s）`;
        circle.append(svgNode('title', {}, `#${number} · ${chartTimestamp.format(Date.parse(point.sample.sampled_at))} · ${item.label} ${observed}`));
        svg.append(circle);
      }
      segment = [];
    };
    for (const {sample, time, values} of points) {
      const value = values[column];
      if (value === null || (segment.length && separateTrends(segment[segment.length-1].sample, sample))) drawSegment();
      if (value !== null) segment.push({x:xAt(time), y:yAt(value), value, sample});
    }
    drawSegment();
  }

  const legend = document.createElement('div');
  legend.className = 'chart-legend';
  for (const item of series) {
    const entry = document.createElement('span');
    entry.className = 'chart-legend-item';
    entry.style.setProperty('--series-color', item.color);
    entry.textContent = item.label;
    legend.append(entry);
  }
  root.append(legend, svg);
}

function sourceSummary(samples) {
  const sources = [...new Set(samples.map(item => item.data_source).filter(Boolean))];
  return sources.length ? sources.map(named).join('、') : '无来源';
}
// Use the same packet counts as history analysis. A lost probe has no RTT.
function pingLoss({query_status,packets_sent:sent,packets_received:received}) {
  if (query_status !== 'ok' || !Number.isSafeInteger(sent) || sent <= 0 ||
      !Number.isSafeInteger(received) || received < 0 || received > sent) return null;
  return 100 * (sent - received) / sent;
}
const rttSeries = {field:'rtt_ms',label:'RTT',unit:'ms',color:'#087f8c',
  isValid:item => pingLoss(item) !== null && item.packets_received > 0};
const lossSeries = {field:'loss_pct',label:'丢包率',unit:'%',color:'#c6533d',read:pingLoss};
const rateSeries = [
  {field:'in_rate_bps',label:'入方向',unit:'bit/s',color:'#087f8c',isValid:item => item.valid === true},
  {field:'out_rate_bps',label:'出方向',unit:'bit/s',color:'#c27a16',isValid:item => item.valid === true}
];

function preferredRateInterface(interfaces, recent) {
  // An operational management interface may never supply counter samples.
  const observed = new Set(), drawable = new Set();
  for (const row of recent) {
    observed.add(row.interface_id);
    if (rateSeries.some(series => trendValue(row,series) !== null)) drawable.add(row.interface_id);
  }
  return preferredObservation(interfaces.filter(item => drawable.has(item.interface_id))) ||
    preferredObservation(interfaces.filter(item => observed.has(item.interface_id))) ||
    preferredObservation(interfaces);
}

// A diagnostic includes the latest Ping sample ID even for a failed or old
// measurement. Keep the original default hosts first, independently of iperf.
function pingTargets(devices, diagnostics, previous = []) {
  const seen = new Set(diagnostics
    ? diagnostics.filter(d => d.findings?.some(f => f.ping_sample_id)).map(d => d.device_id)
    : Array.from(previous,option => option.value));
  const hosts = [], others = [];
  for (const device of devices) {
    if (device.role === 'test-host' || (device.role === 'sample' && device.device_id.startsWith('sample-host-'))) {
      hosts.push(device);
    } else if (seen.has(device.device_id) || device.device_id.toLowerCase() === 'dev') {
      others.push(device);
    }
  }
  return hosts.concat(others);
}

function trendSegments(samples, series) {
  const groups = [];
  let group;
  // Compare consecutive drawable observations. Failed requests in the gap
  // must not keep a stale period alive. Retain internal failures as line breaks.
  samples.forEach((sample, index) => {
    if (!series.some(item => trendValue(sample, item) !== null)) return;
    if (!group || separateTrends(samples[group.last], sample)) {
      group = {first:index, last:index, count:0};
      groups.push(group);
    }
    group.last = index;
    group.count++;
  });
  return groups.reverse().map(({first,last,count}) => ({
    samples:samples.slice(first,last+1), count,
    start:Date.parse(samples[first].sampled_at), end:Date.parse(samples[last].sampled_at)
  }));
}

function trendRange(group) {
  const start = chartTimestamp.format(group.start), end = chartTimestamp.format(group.end);
  if (group.start === group.end) return start;
  const day = time => Math.floor((time + 8 * 3600_000) / 86400_000);
  return start + ' – ' + (day(group.start) === day(group.end) ? chartClock.format(group.end) : end);
}

function pingHistory(id, samples, target, stamp) {
  table(id, ['样本编号', target === 'target' ? '目标' : '设备', '时间', '发包', '收包', '平均 RTT', '丢包', '查询状态', '来源'],
    samples.map(item => {
      const loss = trendValue(item,lossSeries);
      return ['#' + item.sample_id, item[target], stamp(item), item.packets_sent, item.packets_received,
        trendValue(item,rttSeries) === null ? '未知' : item.rtt_ms + ' ms',
        loss === null ? '未知' : loss + '%' + (loss === item.loss_pct ? '' : '（按收发包数复算）'),
        badge(item.query_status), badge(item.data_source)];
    }));
}

// Counter evidence is read on demand, never as part of the 30-second refresh.
const metricEvidence = (() => {
  const dialog = $('metric-evidence');
  function close() { if (dialog.open) dialog.close(); }
  globalThis.addEventListener?.('hashchange', close);

  function utilization(values, compact = false) {
    return values.map(value => {
      if (!Number.isFinite(value) || value < 0) return '未知';
      if (!compact) return value + '%';
      return value > 0 && value < .01 ? '<0.01%' : value.toFixed(2) + '%';
    }).join(' / ');
  }

  function unsigned(value) {
    if (typeof value !== 'string' || !/^\d{1,20}$/.test(value)) return null;
    const n = BigInt(value);
    return n < 2n ** 64n ? n : null;
  }

  function compare(item, [before, after]) {
    const seconds = after ? (Date.parse(after.sampled_at) - Date.parse(before.sampled_at)) / 1000 : null;
    if (item.valid !== true) {
      const gap = seconds > 0 ? `（间隔 ${seconds} 秒）` : '';
      return {note:named(item.invalid_reason || '无效区间') + gap + '，不计算速率。'};
    }
    const invalid = {note:'原始样本不完整或计数不连续，无法复算速率。'};
    // Match MAX_GAP_S in perf_accounting.py, not the chart's five-minute grouping.
    if (item.invalid_reason || [before,after].some(row => row.query_status !== 'ok' || row.invalid_reason) ||
        !Number.isInteger(seconds) || seconds <= 0 || seconds > 60) return invalid;
    for (const key of ['sys_uptime_ticks','discontinuity_ticks']) {
      if (before[key] == null || after[key] == null) continue;
      const a = unsigned(before[key]), b = unsigned(after[key]);
      if (a === null || b === null || b < a || (key === 'discontinuity_ticks' && a !== b)) return invalid;
    }
    const lines = [];
    let match = true;
    for (const [key, label] of [['in','入方向'], ['out','出方向']]) {
      const a = unsigned(before[key+'_octets']), b = unsigned(after[key+'_octets']);
      if (a === null || b === null || b < a) return invalid;
      // Subtract in integer space even when both counters exceed Number.MAX_SAFE_INTEGER.
      const delta = b - a, rate = Number(delta * 8n) / seconds;
      const bytes = item[key+'_delta_bytes'], recorded = item[key+'_rate_bps'];
      const agrees = unsigned(bytes) === delta && rate === recorded;
      if (!agrees) match = false;
      const sign = Number.isSafeInteger(rate) && BigInt(rate) * BigInt(seconds) === delta * 8n ? '=' : '≈';
      lines.push(`${label}　${delta} B × 8 ÷ ${seconds} s ${sign} ${rate} bit/s` +
        (agrees ? '' : `（记录 ${show(bytes)} B、${show(recorded)} bit/s）`));
    }
    return {lines, match, note:match ? '收发增量和速率均与记录一致。' : '复算结果与记录不符，请核查原始样本。'};
  }

  function card(row, label) {
    const dl = document.createElement('dl');
    dl.append(dashFact(label + ' #' + row.sample_id, named(row.data_source) + ' · 查询' + named(row.query_status)),
      dashFact('北京时间', localTime(row.sampled_at)),
      dashFact('累计入（B）', show(row.in_octets)), dashFact('累计出（B）', show(row.out_octets)),
      dashFact('代理运行时间（ticks）', show(row.sys_uptime_ticks)),
      dashFact('计数中断标记（ticks）', show(row.discontinuity_ticks)));
    return dl;
  }

  async function inspect(item) {
    // Each opening owns a fresh container. Late responses only update detached nodes.
    const body = document.createElement('div'), status = document.createElement('p');
    status.setAttribute('role','status');
    status.textContent = '正在读取计数器…';
    body.append(status);
    $('metric-evidence-body').replaceChildren(body);
    $('metric-evidence-title').textContent = `核对速率 #${item.metric_id} · ${item.interface_id}`;
    dialog.showModal();
    const ids = item.source_sample_ids, first = item.interval_start == null && item.valid === false;
    if (!Array.isArray(ids) || ids.length !== (first ? 1 : 2) ||
        !ids.every(id => Number.isSafeInteger(id) && id > 0) || (!first && ids[0] >= ids[1])) {
      status.textContent = '计数器编号缺失或顺序异常，无法核对。';
      return;
    }
    if (!item.interface_id || item.interface_id !== $('metric-trend-interface').value ||
        !['sample','live'].includes(item.data_source)) {
      status.textContent = '接口或数据来源不明确，无法核对。';
      return;
    }
    let rows;
    try {
      rows = await Promise.all(ids.map(async id => {
        const params = new URLSearchParams({interface_id:item.interface_id, sample_id:id, limit:1});
        const data = await api('/counter-samples?' + params);
        return data.total === 1 && data.items.length === 1 ? data.items[0] : null;
      }));
    } catch {
      status.textContent = '计数器读取失败，请关闭后重试。';
      return;
    }
    if (rows.some((row,i) => {
      const previous = i < rows.length - 1;
      const changed = previous && item.valid === false && item.invalid_reason === 'source_changed';
      return !row || row.sample_id !== ids[i] || row.interface_id !== item.interface_id ||
        !['sample','live'].includes(row.data_source) ||
        !Number.isFinite(Date.parse(row.sampled_at)) || row.sampled_at !== (previous ? item.interval_start : item.sampled_at) ||
        (changed ? row.data_source === item.data_source : row.data_source !== item.data_source);
    })) {
      status.textContent = '原始样本缺失或与速率记录不对应，无法核对。';
      return;
    }
    const comparison = compare(item, rows);
    status.textContent = comparison.note;
    if (comparison.match) status.className = 'verified';
    for (const text of comparison.lines || []) {
      const line = document.createElement('p');
      line.textContent = text;
      body.append(line);
    }
    if (comparison.match) {
      const detail = document.createElement('p');
      detail.textContent = '入 / 出利用率（记录值）　' + utilization([item.in_util_pct,item.out_util_pct]) +
        '　采样参考带宽 · ' + interfaceCapacity.label(item, true);
      body.append(detail);
    }
    const cards = document.createElement('div');
    cards.className = 'counter-cards';
    rows.forEach((row,i) => cards.append(card(row, i < rows.length - 1 ? '前次' : '本次')));
    body.append(cards);
  }

  function button(item) {
    const node = document.createElement('button');
    node.type = 'button';
    node.textContent = '#' + item.metric_id;
    node.setAttribute('aria-label', '核对速率 #' + item.metric_id + ' 的计数器');
    node.setAttribute('aria-haspopup', 'dialog');
    node.setAttribute('aria-controls', 'metric-evidence');
    node.addEventListener('click', () => inspect(item));
    return node;
  }
  return {button, close, utilization};
})();

function trendHistory(ping, samples) {
  const rows = samples.slice().reverse();
  const stamp = item => {
    const time = Date.parse(item.sampled_at);
    return Number.isFinite(time) ? chartTimestamp.format(time) : '时间无效';
  };
  if (ping) {
    pingHistory('ping-trend-history',rows,'target',stamp);
  } else {
    const utilization = values => {
      const span = document.createElement('span');
      span.textContent = metricEvidence.utilization(values, true);
      span.title = metricEvidence.utilization(values);
      return span;
    };
    table('metrics', ['速率编号', '接口', '时间', '入速率', '出速率', '入/出利用率', '采样参考带宽', '有效性', '来源'], rows.map(item => {
      const [incoming, outgoing] = rateSeries.map(series => trendValue(item,series));
      return [metricEvidence.button(item), item.interface_id, stamp(item), rateLabel(incoming), rateLabel(outgoing),
        utilization([incoming === null ? null : item.in_util_pct, outgoing === null ? null : item.out_util_pct]),
        interfaceCapacity.label(item, true), incoming !== null || outgoing !== null ? badge('ok') : named(item.invalid_reason || '无效'), badge(item.data_source)];
    }));
  }
}

function createTrend(prefix) {
  const ping = prefix === 'ping';
  const control = key => $(prefix + '-trend-' + key);
  const target = control(ping ? 'device' : 'interface');
  const summary = control('summary'), segments = control('segments');
  const series = ping ? [rttSeries, lossSeries] : rateSeries;
  const historyId = ping ? 'ping-trend-history' : 'metrics';
  let requestId = 0, applied = null, groups = [], lastQuery = '';
  function plot(samples) {
    if (ping) {
      renderLineChart('ping-rtt-chart', samples, [rttSeries]);
      renderLineChart('ping-loss-chart', samples, [lossSeries]);
    } else renderLineChart('metric-rate-chart', samples, rateSeries);
  }
  function render(result, message) {
    const samples = result.items.slice().sort((a,b) =>
      (Date.parse(a.sampled_at) || 0) - (Date.parse(b.sampled_at) || 0) ||
      (ping ? a.sample_id - b.sample_id : a.metric_id - b.metric_id));
    groups = trendSegments(samples, series);
    const current = groups[0];
    control('segment-field').hidden = groups.length < 2;
    segments.disabled = false;
    setOptions(segments, groups.map((group,index) => ({value:index, group})), 0,
      entry => trendRange(entry.group) + ' · ' + entry.group.count + ' 条');
    plot(current?.samples || []);
    trendHistory(ping, samples);
    globalThis.NmsPerfMap?.readings(prefix, samples.at(-1), series);
    if (message) { summary.textContent = message; return; }
    const totalValid = groups.reduce((sum, group) => sum + group.count, 0);
    const loaded = samples.length;
    const scope = applied ? (result.total > loaded ? `所选范围共 ${result.total} 条，仅取最近 ${loaded} 条，请缩小范围` : `所选范围 ${loaded} 条`)
      : `最近 ${loaded} 条`;
    const notes = [scope + `，无效 ${loaded - totalValid} 条`];
    if (current) {
      if (groups.length > 1) notes.push(`共 ${groups.length} 段，当前为最新一段`);
      else notes.push(trendRange(current) + '（北京时间）');
      if (ping) {
        const counts = series.map(s => current.samples.filter(item => trendValue(item,s) !== null).length);
        notes.push(`本段时延 ${counts[0]} 条，丢包率 ${counts[1]} 条`);
      } else notes.push(`本段有效 ${current.count} 条`);
      if (current.end < Date.parse(samples[loaded - 1].sampled_at)) notes.push('最新样本无效，图中为历史值');
      else if (!applied && Date.now() - current.end > trendGapMs && current.samples.at(-1).data_source === 'live')
        notes.push('最新有效观测已超过 5 分钟，图中为历史值');
      if (current.count === 1) notes.push('仅有一个有效点');
      notes.push('来源 ' + sourceSummary(current.samples));
    } else notes.push(loaded ? '没有有效样本，请展开明细查看原因' : '没有采样记录，请调整时段或监测对象');
    summary.textContent = notes.join(' · ');
  }
  async function load(id) {
    if (!ping) interfaceCapacity.show(id);
    const request = ++requestId;
    if (!id) {
      if (!ping) metricEvidence.close();
      render({items:[]}, ping ? '没有可选择的监测对象。' : '没有可选择的接口。');
      return;
    }
    const params = new URLSearchParams({[ping ? 'device_id' : 'interface_id']:id, limit:applied ? '500' : '120', ...applied});
    if (lastQuery && lastQuery !== params.toString()) {
      // Never label a previous device's chart with the newly selected device.
      globalThis.NmsPerfMap?.loading?.(prefix);
      if (!ping) metricEvidence.close();
      groups = [];
      control('segment-field').hidden = true;
      for (const id of ping ? ['ping-rtt-chart','ping-loss-chart'] : ['metric-rate-chart']) {
        chartModels.delete($(id));
        $(id).replaceChildren();
      }
      $(historyId).replaceChildren();
    }
    lastQuery = params.toString();
    segments.disabled = true;
    summary.textContent = '正在读取' + (applied ? '所选时段' : '最近 120 条') + '样本…';
    try {
      const result = await api((ping ? '/ping-samples?' : '/metrics?') + params);
      if (request === requestId && target.value === id) render(result);
    } catch (error) {
      if (request === requestId)
        render({items:[]}, (ping ? 'ping 历史' : '接口速率历史') + '读取失败：' + error.message);
    }
  }
  function edit(manual) {
    control('form').hidden = !manual;
    control('auto').setAttribute('aria-pressed', String(!manual));
    control('manual').setAttribute('aria-pressed', String(manual));
    control('manual').setAttribute('aria-expanded', String(manual));
    control('error').textContent = '';
  }
  function fill(group) {
    // API ranges are [from, to) with one-second precision.
    const toField = time => new Date(time + 8 * 3600_000).toISOString().slice(0,19);
    const end = group ? group.end + 1000 : Date.now();
    control('from').value = toField(group ? group.start : end - 3600_000);
    control('to').value = toField(end);
  }
  function apply() {
    const from = new Date(control('from').value + '+08:00');
    const to = new Date(control('to').value + '+08:00');
    if (!Number.isFinite(+from) || !Number.isFinite(+to) || from >= to) {
      control('error').textContent = '请填写有效时间，结束时间应晚于开始时间。';
      return;
    }
    control('error').textContent = '';
    applied = {from:from.toISOString(), to:to.toISOString()};
    tablePages.set(historyId,0);
    return load(target.value);
  }
  control('form').addEventListener('submit', event => { event.preventDefault(); return apply(); });
  control('manual').addEventListener('click', () => {
    if (control('form').hidden) fill(groups[0]);
    edit(true);
  });
  control('auto').addEventListener('click', () => {
    edit(false);
    applied = null;
    tablePages.set(historyId,0);
    return load(target.value);
  });
  segments.addEventListener('change', () => {
    const group = groups[Number(segments.value)];
    if (!group) return;
    edit(true);
    fill(group);
    return apply();
  });
  target.addEventListener('change', event => {
    tablePages.set(historyId,0);
    return load(event.target.value);
  });
  return load;
}
const loadPingTrend = createTrend('ping');
const loadMetricTrend = createTrend('metric');

// Label existing observations only. A bridge carrying a course network can
// still have a confirmed alarm, and a name alone does not prove non-use.
function virtualBridgeObservation(item) {
  return item.state === 'active' && item.alarm_state === 'observation' &&
    item.type === 'interface_oper_down' && item.data_source === 'live' &&
    item.interface_context?.data_source === 'live' && item.interface_context.description === 'virbr0';
}

async function loadFaultHistory(deviceId, allDiagnostics) {
  const requestId = ++faultHistoryRequestId;
  const summary = $('fault-filter-summary');
  summary.textContent = '正在核对告警、观察记录与连通性样本…';
  const filter = deviceId ? {device_id:deviceId} : {};
  // An older alert can still be active after many newer events have recovered.
  const [eventResult, historyResult, pingResult, diagnosticResult] = await Promise.allSettled([
    api('/events?' + new URLSearchParams({...filter,state:'active',limit:'500',evidence_limit:'3'})),
    api('/events?' + new URLSearchParams({...filter,state:'recovered',limit:'30',evidence_limit:'3'})),
    api('/ping-samples?' + new URLSearchParams({...filter,limit:'30'})),
    allDiagnostics || api('/diagnostics?' + new URLSearchParams(filter))
  ]);
  const isCurrent = () => requestId === faultHistoryRequestId && $('fault-device').value === deviceId;
  if (!isCurrent()) return;

  function renderEvents(id, countId, items, label, tone) {
    $(countId).textContent = String(items.length);
    table(id, ['编号', '设备 / 接口', '类型', '判定', '判定依据', '最近观测', '证据摘要', '来源', '操作'], items.map(item => {
      const acknowledge = document.createElement('button');
      acknowledge.type = 'button';
      acknowledge.disabled = Boolean(item.acknowledged_at);
      acknowledge.textContent = item.acknowledged_at ? '已知悉' : '确认知悉';
      acknowledge.setAttribute('aria-label', `${label} #${item.event_id} · ${acknowledge.textContent}`);
      acknowledge.addEventListener('click', async () => {
        if (acknowledge.disabled || !isCurrent()) return;
        acknowledge.disabled = true;
        summary.textContent = `正在标记记录 #${item.event_id} 为已知悉…`;
        try {
          await api(`/events/${item.event_id}/acknowledge`, {
            method:'POST', headers:{'X-Admin-Token':$('admin-token').value},
          });
          if (isCurrent()) await loadFaultHistory(deviceId);
        } catch (error) {
          if (!isCurrent()) return;
          acknowledge.disabled = false;
          summary.textContent = `记录 #${item.event_id} 未能标记为已知悉。${error.message}`;
        }
      });
      const actions = document.createElement('div'); actions.className = 'alert-actions';
      const link = alertLink('events', item.event_id);
      link.setAttribute('aria-label', `查看${label} #${item.event_id} 详情`);
      actions.append(link, acknowledge);
      if (globalThis.NmsAnalytics?.openEvent && item.first_seen) {
        const replay = document.createElement('button');
        replay.type = 'button'; replay.className = 'secondary'; replay.textContent = '回放';
        replay.addEventListener('click', () => window.NmsAnalytics.openEvent(item));
        actions.append(replay);
      }
      const ids = item.evidence_sample_ids || [];
      const count = item.evidence_count ?? ids.length;
      const preview = count ? `共 ${count} 条；编号 ${ids.slice(0, 3).join('、')}${count > 3 ? '…' : ''}` : '暂无关联样本';
      const types = {ping_unreachable:'连续丢包', interface_oper_down:'接口运行关闭'};
      const state = badge(virtualBridgeObservation(item) ? '虚拟桥观察' : label);
      state.className = 'badge ' + tone;
      return [item.event_id, item.interface_id ? `${item.interface_id} · ${item.interface_context?.description || '接口名称未取得'}` : item.device_id,
        types[item.type] || item.type, state, alertSummary(item.alarm_reason || '详见关联样本'), localTime(item.last_seen),
        alertSummary(preview), badge(item.data_source), actions];
    }));
  }

  let eventCount, historyCount;
  if (eventResult.status === 'fulfilled') {
    const {items, total} = eventResult.value;
    const confirmed = [], observations = [];
    for (const item of items) {
      const alarm = item.state === 'active' && item.alarm_state === 'confirmed' && item.data_source === 'live';
      (alarm ? confirmed : observations).push(item);
    }
    renderEvents('events', 'confirmed-total', confirmed, '故障告警', 'active');
    const bridges = observations.filter(virtualBridgeObservation);
    const other = observations.filter(item => !virtualBridgeObservation(item));
    renderEvents('event-observations', 'observation-total', [...other, ...bridges], '观察记录', 'neutral');
    eventCount = `${confirmed.length} 条故障告警，${observations.length} 条观察记录`;
    if (bridges.length) {
      eventCount += `（其中 virbr0 虚拟桥 ${bridges.length} 条，其他 ${other.length} 条）`;
    }
    if (total > items.length) eventCount += `（仅统计已读取的 ${items.length} / ${total} 条）`;
  } else {
    for (const id of ['events','event-observations']) failed(id, eventResult.reason);
    $('confirmed-total').textContent = $('observation-total').textContent = '—';
    eventCount = '告警与观察记录读取失败';
  }
  if (historyResult.status === 'fulfilled') {
    const {items, total} = historyResult.value;
    renderEvents('event-history', 'history-total', items, '已恢复', 'neutral');
    historyCount = total > items.length ? `已恢复记录展示 ${items.length} / ${total} 条` : `${items.length} 条已恢复记录`;
  } else {
    failed('event-history', historyResult.reason);
    $('history-total').textContent = '—';
    historyCount = '已恢复记录读取失败';
  }

  if (pingResult.status === 'fulfilled') {
    const samples = pingResult.value.items;
    pingHistory('ping',samples,'device_id',item => localTime(item.sampled_at));
  } else failed('ping', pingResult.reason);

  let diagnosticNote = '';
  if (diagnosticResult.status === 'fulfilled') {
    const devices = diagnosticResult.value.items.filter(item => !deviceId || item.device_id === deviceId);
    const sampled = devices.filter(device => device.findings?.length);
    const noSample = devices.filter(device => !device.findings?.length);
    // Each finding has its own time. A fresh ping cannot make a stale interface current.
    const findings = sampled.flatMap(device => device.findings.map(item => ({device, item})));
    const priority = x => x.item.alarm_state === 'confirmed' ? 0 : x.item.alarm_state === 'observation' ? 1 : 2;
    findings.sort((a,b) => priority(a) - priority(b));
    table('diagnostics', ['对象', '观测时效', '诊断', '依据', '建议', '来源'],
      findings.map(({device, item}) => {
        const when = item.sampled_at || device.sampled_at;
        const historical = item.sampled_at ? Date.now() - Date.parse(item.sampled_at) > trendGapMs : device.stale;
        const related = (item.related_down_interfaces || []).map(x =>
          typeof x === 'string' ? x : x.interface_id && x.interface_id + (x.address_id ? `（地址记录 #${x.address_id}）` : '')).filter(Boolean);
        const level = {confirmed:'已核实 · ', observation:'待核实 · '}[item.alarm_state] || '';
        return [device.device_id, (historical ? '历史样本（超过 5 分钟） ' : '') + localTime(when),
          level + item.summary, [item.ping_sample_id && `连通性样本 #${item.ping_sample_id}`, item.interface_id && `接口 ${item.interface_id}`,
            related.length && `关联异常接口 ${related.join('、')}`].filter(Boolean).join('；') || '见最近观测',
          item.next_steps.join('；'), badge(item.data_source)];
      }));
    $('diagnostics-no-sample').hidden = !noSample.length;
    $('diagnostics-no-sample-summary').textContent = noSample.length ? `其余 ${noSample.length} 台未取得诊断样本（执行一轮采集后查看）` : '';
    $('diagnostics-no-sample-list').textContent = noSample.map(device => device.device_id).join('、');
    diagnosticNote = `；${sampled.length} 台有诊断样本、${noSample.length} 台未取得`;
  } else {
    failed('diagnostics', diagnosticResult.reason);
    $('diagnostics-no-sample').hidden = true;
  }

  const label = deviceId || '所有设备';
  const pingCount = pingResult.status === 'fulfilled' ? `最近 ${pingResult.value.items.length} 条连通性样本` : '连通性样本读取失败';
  summary.textContent = `${label} · ${eventCount}，${historyCount}。${pingCount}${diagnosticNote}。`;
}

function setOptions(select, entries, selectedValue, labelFor) {
  select.replaceChildren();
  for (const entry of entries) {
    const option = document.createElement('option');
    option.value = String(entry.value);
    option.textContent = labelFor(entry);
    select.append(option);
  }
  if (entries.some(entry => String(entry.value) === String(selectedValue))) select.value = String(selectedValue);
  else if (entries.length) select.value = String(entries[0].value);
}

function describeSnapshotFields(change, side) {
  const snapshot = change[side];
  if (snapshot == null) return '—';
  const labels = {description:'描述', admin_status:'管理状态', oper_status:'运行状态',
    reference_speed_bps:'参考速率', destination:'目的地址', mask:'掩码', next_hop:'下一跳',
    interface_id:'接口', address:'地址', network:'子网'};
  const fields = new Set([...Object.keys(change.before || {}), ...Object.keys(change.after || {})]);
  const parts = [];
  for (const field of fields) {
    if (change.change === 'changed' && change.before?.[field] === change.after?.[field]) continue;
    const value = snapshot[field];
    const display = !Object.hasOwn(snapshot, field) ? '未记录' :
      field === 'reference_speed_bps' ? formatRate(value) :
      ['admin_status','oper_status'].includes(field) ? named(value) : show(value);
    parts.push(`${labels[field] || field} ${display}`);
  }
  return parts.join(' · ') || '—';
}

function updateSnapshotDiffControls() {
  const beforeSelect = $('config-diff-before');
  const afterSelect = $('config-diff-after');
  const entries = cachedSnapshots.slice().sort((a, b) =>
    Date.parse(a.sampled_at)-Date.parse(b.sampled_at) || a.snapshot_id - b.snapshot_id).map(item => ({
    value: item.snapshot_id,
    label: `#${item.snapshot_id} · ${localTime(item.sampled_at)} · ${named(item.data_source)}`
  }));
  const oldBefore = beforeSelect.value;
  const oldAfter = afterSelect.value;
  setOptions(beforeSelect, entries, oldBefore, item => item.label);
  setOptions(afterSelect, entries, oldAfter, item => item.label);
  if (entries.length > 1 && (!oldBefore || !oldAfter || beforeSelect.value === afterSelect.value)) {
    beforeSelect.value = String(entries[0].value);
    afterSelect.value = String(entries[entries.length - 1].value);
  }

  const hasPair = entries.length > 1 && beforeSelect.selectedIndex < afterSelect.selectedIndex;
  beforeSelect.disabled = entries.length < 2;
  afterSelect.disabled = entries.length < 2;
  $('config-diff-submit').disabled = !hasPair;
  $('config-diff-note').textContent = snapshotLoadError
    ? `快照读取失败：${snapshotLoadError}`
    : !entries.length
    ? '当前没有可比较的配置快照。'
    : entries.length < 2
      ? '此设备只有一个配置快照；需要两个不同快照才能比较。'
      : hasPair ? '比较同一设备的接口、路由和 IP 地址变化。缺少完整采样的项目会单独标明。'
        : '请按时间先后选择两个不同的快照。';
}

async function loadSnapshotChoices(deviceId) {
  const requestId = ++snapshotRequestId;
  ++diffRequestId;
  cachedSnapshots = [];
  snapshotLoadError = '';
  $('config-diff-before').disabled = true;
  $('config-diff-after').disabled = true;
  $('config-diff-submit').disabled = true;
  $('config-diff-note').textContent = '正在读取该设备的配置快照…';
  $('config-diff-summary').textContent = '';
  $('config-diff-changes').replaceChildren();
  if (!deviceId) {
    updateSnapshotDiffControls();
    return;
  }
  try {
    const params = new URLSearchParams({device_id: deviceId, limit: '500', summary:'true'});
    const result = await api('/config-snapshots?' + params);
    if (requestId !== snapshotRequestId || $('config-diff-device').value !== deviceId) return;
    cachedSnapshots = result.items;
  } catch (error) {
    if (requestId !== snapshotRequestId) return;
    snapshotLoadError = error.message;
  }
  if (requestId === snapshotRequestId) updateSnapshotDiffControls();
}

async function refresh(background = false) {
  background = background === true;
  const requestId = ++refreshRequestId;
  const isCurrent = () => requestId === refreshRequestId;
  $('refresh').disabled = true;
  try {
    // Display the current network before loading the history panels.
    const [healthResult, overviewResult, topologyResult, devicesResult, scanStatusResult] = await Promise.allSettled([
      api('/health'), api('/overview'), api('/topology'), api('/devices'), api('/security/scan-status')
    ]);
    if (!isCurrent()) return;
    const failures = [];
    let liveEnabled = false;
    if (healthResult.status === 'fulfilled') {
      liveEnabled = healthResult.value.live_enabled;
      $('health').className = 'chip ' + (liveEnabled ? 'ok' : 'muted');
      $('health').textContent = liveEnabled ? '实时采集已启用' : '实时采集未启用';
      updateNetworkControls(healthResult.value);
    } else {
      $('health').className = 'chip warn';
      updateNetworkControls(null);
      failures.push('运行状态');
      failed('health', healthResult.reason);
    }
    const ordinaryNotice = liveEnabled
      ? '实时采集已启用。请结合每条记录的来源、时间和查询状态判断结果。'
      : '当前仅显示课程文档候选对象和已有历史。启用实时采集后才会出现新的网络样本。';
    const unknownMachines = topologyResult.status === 'fulfilled' ? topologyResult.value.machine_graph?.counts?.unknown : null;
    if (overviewResult.status === 'fulfilled') {
      const counts = overviewResult.value.counts;
      $('count-devices').textContent = counts.machines ?? counts.devices;
      $('count-interfaces').textContent = counts.interfaces;
      const alarms = counts.confirmed_alarms;
      $('count-events').textContent = alarms ?? '—';
      const incomplete = !liveEnabled || topologyResult.status !== 'fulfilled' || unknownMachines > 0;
      $('alarm-status').textContent = alarms === 0 ? (incomplete ? '观测不完整' : '无告警') : alarms ? '查看故障 ↗' : '';
      $('alarm-status').className = 'metric-status' + (alarms ? ' issue' : incomplete ? ' incomplete' : '');
      $('alarm-note').textContent = counts.observation_events ? counts.observation_events+' 条观察记录单列' : '仅计入已证实的问题';
      $('count-risks').textContent = counts.unresolved_risks ?? '—';
      const defaults = counts.default_snmp_risks ?? 0, scans = counts.scan_observations ?? 0;
      const samples = counts.sample_unresolved_risks ?? 0;
      const other = (counts.unresolved_risks ?? 0) - defaults - scans - samples;
      $('risk-summary').textContent = [defaults && defaults+' 条配置风险',scans && scans+' 条探测',other>0 && other+' 条待核实',samples && samples+' 条演示'].filter(Boolean).join(' · ') || '无未解除记录';
      $('risk-groups').replaceChildren();
      for (const [title,comment] of [
        ['默认 SNMP 配置 · '+defaults,defaults ? 'DEV 曾用默认配置成功读取管理信息。未验证其他网络的可访问性。' : '暂无未解除的真实默认配置记录。'],
        ['入站探测记录 · '+scans,'仅表示观测到多端口探测。连续有效监听期间未再命中阈值，达到静默时长后自动解除。'],
        ['其他待核实 · '+Math.max(0,other),'结合服务基线、接口用途与采样时间复核。以上均为全局未解除条数，独立于下方筛选。']
      ]) { const block = document.createElement('div'), titleEl = document.createElement('strong'), note = document.createElement('p');
        titleEl.textContent=title; note.textContent=comment; block.append(titleEl,note); $('risk-groups').append(block); }
      $('risk-count-note').textContent = `共 ${counts.unresolved_risks ?? '未知'} 条未解除记录，其中 ${counts.open_risks} 条待查看。` +
        (samples ? `包含 ${samples} 条演示记录，未计入上方实网分类。` : '');
      const run = overviewResult.value.latest_collector_run;
      $('latest-collection').textContent = run
        ? '第 '+run.run_id+' 轮 · '+named(run.state)+' · '+localTime(run.finished_at||run.started_at)
        : '暂无实时采集记录';
    } else {
      failures.push('概览');
      for (const key of ['alarm-status','alarm-note','risk-summary','risk-groups','risk-count-note','latest-collection']) $(key).textContent = '';

      for (const id of ['count-devices', 'count-interfaces', 'count-events', 'count-risks']) $(id).textContent = '未知';
    }
    const devices = renderResource(devicesResult, '设备', 'devices', ['机器', '登记标识', '地址', '管理角色', '身份', '来源'],
      items => items.map(x => [x.node_label || x.device_id, x.device_id, x.address, named(x.role), named(x.identity_status), badge(x.data_source)]), failures);
    describeRegistrations(devices);
    deviceNames = new Map(devices.items.map(x => [x.device_id, x.node_id]));
    if (devicesResult.status === 'fulfilled') setOptions($('risk-filter-device'), [{value:'',label:'全部设备'}, ...devices.items.map(item => ({
      value:item.device_id, label:`${deviceName(item.device_id)} · ${item.address}`}))], $('risk-filter-device').value, item => item.label);
    if (topologyResult.status === 'fulfilled') {
      renderTopology(topologyResult.value);
    } else {
      failures.push('逻辑拓扑');
      if (typeof NmsTopology !== 'undefined') NmsTopology.clear();
      globalThis.NmsPerfMap?.clear();
      failed('topology-summary', topologyResult.reason);
      $('topology-diagram').replaceChildren();
      $('topology-edges').replaceChildren();
    }
    renderDashboard({
      health: healthResult.status === 'fulfilled' ? healthResult.value : null,
      overview: overviewResult.status === 'fulfilled' ? overviewResult.value : null,
      scan: scanStatusResult.status === 'fulfilled' ? scanStatusResult.value : null,
      devices: devices.items, unknownMachines,
      events: overviewResult.status === 'fulfilled' ? overviewResult.value.recent_alarms ?? null : null,
      risks: overviewResult.status === 'fulfilled' ? overviewResult.value.recent_unresolved_risks ?? null : null,
    });
    $('notice').hidden = liveEnabled && !failures.length;
    const [interfacesResult, routesResult, baselinesResult, checksResult, changesResult, risksResult,
      policyResult, runsResult, snapshotsResult, tasksResult, addressesResult, discoveriesResult,
      scanWindowsResult, recentRates] = await Promise.allSettled([
      api('/interfaces?limit=500'), api('/routes?limit=500'),
      api('/service-baselines?limit=500'), api('/service-checks?limit=30'), api('/security/service-changes?limit=30'),
      api('/risks' + riskQuery()), api('/security/policy'),
      api('/collector-runs?limit=10'), api('/config-snapshots?limit=10'), api('/tasks?limit=10'),
      api('/interface-addresses?latest=true&limit=500'), api('/network-discoveries?latest=true&limit=500'),
      api('/security/scan-windows?matched=true&limit=30'),
      $('metric-trend-interface').value ? null : api('/metrics?limit=240')
    ]);
    if (!isCurrent()) return;
    const interfaces = renderResource(interfacesResult, '接口', 'interfaces', ['接口', '描述', '管理/运行', '参考带宽 · 查看速率', '采样时间', '状态', '来源'],
      items => items.map(x => [x.interface_id, x.description,
      `${named(x.admin_status)} / ${named(x.oper_status)}`, interfaceCapacity.link(x),
      localTime(x.sampled_at), badge(x.query_status), badge(x.data_source)]), failures);
    currentInterfaces = interfaces.items;
    interfaceCapacity.inventory(topologyResult.value?.machine_graph, currentInterfaces);
    renderResource(routesResult, '路由', 'routes', ['对象', '目的/掩码', '下一跳', '接口', '采样时间', '来源'],
      items => items.map(x => [x.device_id, `${x.destination} / ${show(x.mask)}`, x.next_hop, x.interface_id,
        localTime(x.sampled_at), badge(x.data_source)]), failures);
    renderResource(addressesResult, '接口 IP', 'interface-addresses', ['接口', 'IP', '掩码', '子网', '采样时间', '来源'],
      items => items.map(x => [x.interface_id, x.address, x.mask, x.network, localTime(x.sampled_at), badge(x.data_source)]), failures);
    renderResource(discoveriesResult, '地址发现', 'network-discoveries', ['对象', 'sysName', '地址表状态', '采样时间', '说明', '来源'],
      items => items.map(x => [x.device_id, x.sys_name, badge(x.query_status), localTime(x.sampled_at),
        x.issues.join('；') || (x.query_status === 'ok' ? '地址表完整读取' : '地址表未完整读取'), badge(x.data_source)]), failures);
    globalThis.NmsIperfEvidence?.update(tasksResult.status === 'fulfilled' ? tasksResult.value.items : []);
    renderResource(tasksResult, '任务', 'tasks', ['任务', '操作', '端点', '状态', '目标参数', '接收速率', '完成时间', '错误', '来源'], items => items.map(x => {
      let action = '—';
      if (x.type === 'iperf3' && x.task_state === 'succeeded' && globalThis.NmsIperfEvidence) {
        action = globalThis.NmsIperfEvidence.button(x);
      }
      const canCancel = x.type === 'iperf3' && ['pending', 'running'].includes(x.task_state);
      if (canCancel) {
        const cancel = document.createElement('button');
        cancel.type = 'button'; cancel.textContent = '取消任务';
        cancel.setAttribute('aria-label', `取消 iperf3 任务 ${x.task_id}`);
        cancel.addEventListener('click', async () => {
          cancel.disabled = true;
          $('iperf-result').textContent = `正在取消任务 ${x.task_id.slice(0,8)}…`;
          try {
            const task = await api(`/tasks/${encodeURIComponent(x.task_id)}/cancel`, {
              method:'POST', headers:{'X-Admin-Token':$('admin-token').value},
            });
            $('iperf-result').textContent = `任务 ${x.task_id.slice(0,8)} 返回状态：${named(task.task_state)}。`;
            await refresh();
          } catch (error) {
            cancel.disabled = false;
            $('iperf-result').textContent = `取消任务失败：${error.message}`;
          }
        });
        action = cancel;
      }
      return [x.task_id.slice(0,8), action, `${x.client_device_id} → ${x.server_device_id}`, badge(x.task_state),
        x.params?.duration_s ? `${x.params.duration_s} 秒 · ${formatRate(x.params.target_bps)}` : '—',
        rateLabel(x.task_state === 'succeeded' ? x.result?.received_bps : null),
        localTime(x.finished_at), x.error?.message || '—', badge(x.data_source)];
    }), failures);
    renderResource(baselinesResult, '服务基线', 'baselines', ['设备', '端口', '协议', '允许', '说明', '来源', '操作'],
      items => items.map(x => {
        const remove = document.createElement('button');
        remove.type = 'button'; remove.textContent = '删除基线';
        remove.setAttribute('aria-label', `删除 ${x.device_id}:${x.port} 的服务基线`);
        remove.addEventListener('click', async () => {
          remove.disabled = true;
          $('security-result').textContent = `正在删除 ${x.device_id}:${x.port} 的基线…`;
          try {
            const result = await api(`/service-baselines/${encodeURIComponent(x.device_id)}/${x.port}`, {
              method:'DELETE', headers:{'X-Admin-Token':$('admin-token').value},
            });
            baselineInitialized = false;
            $('security-result').textContent = result.note || '基线已删除。';
            await refresh();
          } catch (error) {
            remove.disabled = false;
            $('security-result').textContent = `删除基线失败：${error.message}`;
          }
        });
        return [x.device_id, x.port, x.protocol || 'tcp', requiresService(x) ? '必须在线' : x.allowed ? '是' : '否',
          baselineNote(x), badge(x.data_source), remove];
      }), failures);
    if (baselinesResult.status === 'fulfilled') {
      cachedBaselines = baselinesResult.value.items;
      baselineCatalogComplete = !(baselinesResult.value.total > cachedBaselines.length);
      if (!baselineInitialized) {
        syncBaselineForm();
        baselineInitialized = true;
      }
    } else {
      cachedBaselines = [];
      baselineCatalogComplete = false;
      $('baseline-current').textContent = '基线读取失败；保存前请核对当前表单。';
    }
    renderResource(checksResult, '端口检查', 'service-checks', ['设备', '端口', '观测时间', '状态', '结果说明', '来源'], items => items.map(x => {
      const labels = {open:'开放',closed:'关闭（连接被拒绝）',unavailable:'未知（未能确认）'};
      const state = badge(x.state); state.textContent = labels[x.state] || show(x.state);
      return [x.device_id, x.port, localTime(x.observed_at), state, x.error || '—', badge(x.data_source)];
    }), failures);
    renderServiceChanges(changesResult, failures);
    if (policyResult.status === 'fulfilled') renderPolicy(policyResult.value);
    else { $('security-policy').textContent = '规则口径读取失败；请重试或查阅接口文档。'; failures.push('安全规则口径'); }
    if (scanStatusResult.status === 'fulfilled') renderScanStatus(scanStatusResult.value);
    else {
      $('scan-sensors').replaceChildren();
      failed('scan-summary', scanStatusResult.reason);
      $('scan-summary').textContent += ' 监听状态未知，不能据此判断没有扫描。';
      failures.push('扫描监听状态');
    }
    renderResource(scanWindowsResult, '扫描窗口', 'scan-windows',
      ['来源 IP','来源范围','目标 IP','窗口起点 / 时长','端口数 / 列表','SYN / 活跃分钟','最近观测','数据来源'],
      items => items.map(x => [x.source_ip, {external:'配置网段外',internal:'内部',unknown:'未确认'}[x.source_scope] || '未知',
        x.target_ip, `${localTime(x.window_start)} / ${x.window_seconds} 秒`,
        `至少 ${x.port_count}：${x.ports.join('、')}${x.ports_truncated ? '（列表截断）' : ''}`,
        `${x.syn_packets} / ${x.active_minutes}`, localTime(x.last_seen), badge(x.data_source)]), failures);
    $('scan-window-note').textContent = scanWindowsResult.status === 'fulfilled'
      ? (scanWindowsResult.value.note || '仅展示命中阈值的观测窗口。') + ' 只有监听覆盖范围内的命中才会显示。'
      : '扫描记录读取失败，当前状态未知。';
    renderResource(risksResult, '风险', 'risks', ['编号', '设备', '规则', '类别', '状态', '最近', '证据摘要', '来源', '详情'],
      items => items.map(x => [x.risk_id, x.device_id, named(x.rule_id),
        x.data_source === 'sample' ? '演示' : x.rule_id.startsWith('tcp_port_scan_') ? '探测记录' :
          x.rule_id === 'snmp_common_default_read_access' && x.evidence?.common_default_credential ? '配置风险' :
          /^(critical_service_closed_tcp_|ip_address_conflict_|route_change$|snmp_uptime_reset$|snmp_unreachable$|sustained_latency$|sustained_jitter$)/.test(x.rule_id) ? '独立告警' : '待核实',
        badge(x.state), localTime(x.last_seen), alertSummary(riskSummary(x)), badge(x.data_source),
        alertLink('risks', x.risk_id)]), failures);
    const activeFilters = [
      riskFilters.state ? `状态 ${named(riskFilters.state)}` : '',
      riskFilters.device_id ? `设备 ${riskFilters.device_id}` : '',
      riskFilters.from ? `开始 ${localTime(riskFilters.from)}` : '',
      riskFilters.to ? `结束 ${localTime(riskFilters.to)}` : '',
    ].filter(Boolean);
    $('risk-filter-note').textContent = activeFilters.length
      ? `当前筛选：${activeFilters.join('；')}。确认只表示已查看线索。`
      : '默认显示最近记录；可按状态、设备与时间窗筛选。进入详情可查看证据摘要和状态时间线。';
    renderResource(runsResult, '采集记录', 'runs', ['轮次', '开始', '完成', '用时', '状态', '结果'], items => items.map(x => {
      const seconds = (Date.parse(x.finished_at) - Date.parse(x.started_at))/1000;
      const issues = x.details.filter(item => item.status !== 'ok');
      const totals = x.details.length ? `${x.details.length-issues.length} / ${x.details.length} 项正常` : '暂无分项结果';
      const details = document.createElement('details'), summary = document.createElement('summary');
      details.id = 'run-details-' + x.run_id;
      if ($(details.id)?.open) details.open = true;
      summary.textContent = totals + (issues.length ? ` · ${issues.length} 项需核对` : '');
      details.append(summary);
      for (const item of [...issues,...x.details.filter(item => item.status === 'ok')]) {
        const line = document.createElement('div');
        line.textContent = [deviceName(item.device_id) || '系统', named(item.status), item.reason,
          ...(item.problems || [])].filter(Boolean).join(' · ');
        details.append(line);
      }
      return ['#'+x.run_id, localTime(x.started_at), x.finished_at ? localTime(x.finished_at) : '尚未结束',
        Number.isFinite(seconds) && seconds >= 0 ? seconds+' 秒' : '—', badge(x.state), x.details.length ? details : totals];
    }), failures);
    const snapshots = renderResource(snapshotsResult, '配置快照', 'snapshots', ['编号', '对象', '时间', '接口数', '路由数', '地址数', '来源'],
      items => items.map(x => [x.snapshot_id, x.device_id,
        localTime(x.sampled_at), ...['interfaces','routes','addresses'].map(k => x.content[k] == null ? '未完整采样' : Object.keys(x.content[k]).length),
        badge(x.data_source)]), failures);
    const deviceSelect = $('config-diff-device');
    const previousDevice = deviceSelect.value;
    const snapshotDeviceIds = new Set(snapshots.items.map(item => item.device_id));
    const configDevices = devices.items.filter(x =>
      x.role === 'router-candidate' || (x.role === 'test-host' && interfaces.items.some(i => i.device_id === x.device_id))
        || snapshotDeviceIds.has(x.device_id));
    const preferredDevice = previousDevice ||
      configDevices.find(device => snapshots.items.some(item => item.device_id === device.device_id))?.device_id ||
      configDevices[0]?.device_id || '';
    setOptions(deviceSelect, configDevices.map(item => ({value: item.device_id,
      label: `${deviceName(item.device_id)} · ${item.address}`})), preferredDevice, item => item.label);
    const snapshotsReady = !background || !cachedSnapshots.length || deviceSelect.value !== previousDevice
      ? loadSnapshotChoices(deviceSelect.value) : null;
    if (!isCurrent()) return;
    const faultSelect = $('fault-device');
    const previousFaultDevice = faultSelect.value;
    const faultOptions = [{value:'',label:'所有设备'}, ...devices.items.map(item => ({
      value:item.device_id, label:`${deviceName(item.device_id)} · ${item.address}`}))];
    setOptions(faultSelect, faultOptions, previousFaultDevice, item => item.label);
    const allDiagnostics = api('/diagnostics');
    const faultsReady = loadFaultHistory(faultSelect.value, allDiagnostics);
    const pingReady = allDiagnostics.catch(() => null).then(diagnostics => {
      if (!isCurrent()) return;
      const pingSelect = $('ping-trend-device');
      const pingDevices = pingTargets(devices.items, diagnostics?.items, pingSelect.children);
      const demoTarget = interfaces.items.length && interfaces.items.every(i => i.data_source === 'sample')
        ? pingDevices.find(d => d.device_id === 'sample-host-1') : null;
      setOptions(pingSelect, pingDevices.map(item => ({value:item.device_id,
        label:`${deviceName(item.device_id)} · ${item.address}`})), pingSelect.value || demoTarget?.device_id || pingDevices[0]?.device_id, item => item.label);
      return loadPingTrend(pingSelect.value);
    });
    const metricSelect = $('metric-trend-interface');
    const previousInterface = metricSelect.value;
    const preferredInterface = previousInterface || preferredRateInterface(interfaces.items, recentRates.value?.items || []);
    setOptions(metricSelect, interfaces.items.map(item => ({value:item.interface_id,
      label:`${item.interface_id} · ${item.description || '未命名接口'} · ${named(item.data_source)}`})), preferredInterface, item => item.label);
    await Promise.all([snapshotsReady, faultsReady, pingReady, loadMetricTrend(metricSelect.value)]);
    if (!isCurrent()) return;
    const select = $('traffic-interface'), current = select.value; select.replaceChildren();
    if (!interfaces.items.length) {
      const option = document.createElement('option'); option.value = '';
      option.textContent = interfacesResult.status === 'rejected' ? '接口读取失败，请刷新重试' : '暂无接口样本';
      select.append(option);
    }
    for (const x of interfaces.items) { const option = document.createElement('option'); option.value = x.interface_id; option.textContent = `${x.interface_id} · ${x.description || '未命名接口'}`; select.append(option); }
    select.value = interfaces.items.some(x => x.interface_id === current) ? current : preferredObservation(interfaces.items) || '';
    if(current && select.value!==current) invalidateInterfaceReport();
    globalThis.NmsPerfMap?.render(topologyResult.value?.machine_graph, interfaces.items, devices.items,
      interfaceCapacity.label);
    $('view-updated').textContent = `更新于 ${new Date().toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})}${failures.length ? ' · 部分失败' : ''}`;
    await loadWriteLimits(isCurrent);
    if (!isCurrent()) return;
    $('notice').hidden = liveEnabled && !failures.length;
    $('notice').textContent = failures.length
      ? `部分数据读取失败：${failures.join('、')}。成功区块仍已更新，请检查对应提示后重试。`
      : ordinaryNotice;
  } catch (error) {
    if (isCurrent()) { $('notice').hidden = false; $('notice').textContent = `读取失败：${error.message}`; $('view-updated').textContent = '本次刷新失败，请重试；已显示的记录可能是历史数据。'; }
  } finally {
    if (isCurrent()) $('refresh').disabled = false;
  }
}

$('config-diff-device').addEventListener('change', event => loadSnapshotChoices(event.target.value));
$('fault-device').addEventListener('change', event => {
  for (const id of ['events','event-observations','event-history','ping','diagnostics']) tablePages.set(id,0);
  return loadFaultHistory(event.target.value);
});
function invalidateDiff() {
  ++diffRequestId;
  $('config-diff-summary').textContent = '';
  $('config-diff-changes').replaceChildren();
  updateSnapshotDiffControls();
}
$('config-diff-before').addEventListener('change', invalidateDiff);
$('config-diff-after').addEventListener('change', invalidateDiff);
$('config-diff-form').addEventListener('submit', async event => {
  event.preventDefault();
  const beforeId = $('config-diff-before').value;
  const afterId = $('config-diff-after').value;
  if (!beforeId || !afterId || beforeId === afterId) {
    $('config-diff-note').textContent = '请选择两个不同的快照。';
    return;
  }
  if ($('config-diff-submit').disabled) return;
  const requestId = ++diffRequestId;
  const isCurrent = () => requestId === diffRequestId && $('config-diff-before').value === beforeId && $('config-diff-after').value === afterId;
  $('config-diff-submit').disabled = true;
  $('config-diff-summary').textContent = '正在比较配置快照…';
  $('config-diff-changes').replaceChildren();
  try {
    const params = new URLSearchParams({before_id: beforeId, after_id: afterId});
    const result = await api('/config-diff?' + params);
    if (!isCurrent()) return;
    const sections = {interfaces:'接口',routes:'路由',addresses:'IP/掩码'};
    $('config-diff-summary').textContent = result.changes.length
      ? `${result.device_id}：快照 #${result.before_id} → #${result.after_id}，${result.changes.length} 处变化；来源 ${named(result.data_source)}。`
      : `${result.device_id}：快照 #${result.before_id} → #${result.after_id}，已比较项目未发现变化；来源 ${named(result.data_source)}。`;
    if (result.incomplete_sections?.length) $('config-diff-summary').textContent += ` 未完整采样的部分（${result.incomplete_sections.map(k => sections[k] || k).join('、')}）未比较。`;
    tablePages.set('config-diff-changes', 0);
    table('config-diff-changes', ['类别', '标识', '变化', '变更前', '变更后'], result.changes.map(item => [
      sections[item.kind] || item.kind, item.id,
      {added: '新增', removed: '删除', changed: '变化'}[item.change] || item.change,
      describeSnapshotFields(item,'before'), describeSnapshotFields(item,'after')
    ]));
  } catch (error) {
    if (!isCurrent()) return;
    $('config-diff-summary').textContent = `比较失败：${error.message}`;
    table('config-diff-changes', [], []);
  } finally {
    if (isCurrent()) updateSnapshotDiffControls();
  }
});

// A port change invalidates only the interface summary. Test transfers
// depend on the time window, regardless of the observed port or direction.
let trafficRequestId = 0, interfaceRevision = 0;
function clearPricing() {
  const box=$('pricing-dashboard');
  if(box){box.hidden=true;box.replaceChildren();}
}
async function showPricing(report,params,current) {
  const box=$('pricing-dashboard');
  if(!box || !globalThis.NmsPricingData)return;
  if(!report.covered_s || !['sample','live'].includes(report.data_source)){
    box.hidden=false;
    box.textContent=report.covered_s ? '样本包含不同来源，无法比较月费。请缩短样本时段。'
      : '样本时段缺少完整有效的计数区间，暂时无法估算月费。请换用有观测数据的时段。';
    return;
  }
  box.hidden=false;
  box.textContent='正在核对当月实测流量与样本，计算五种套餐月费…';
  try {
    const data=await globalThis.NmsPricingData.load(report,params);
    if(!current())return;
    box.replaceChildren();
    if(data.bytes==null){box.textContent='样本数据无法核对，暂时无法估算月费。';return;}
    globalThis.NmsPricingUI.render(box,data);
  } catch {
    if(current())box.textContent='暂时无法比较套餐，请核对流量和有效区间。原始报表仍可查看。';
  }
}
function invalidateInterfaceReport() {
  ++interfaceRevision;
  clearPricing();
  for (const id of ['traffic-csv','traffic-evidence','traffic-evidence-note']) $(id).hidden = true;
  $('traffic-result').textContent = '查询条件已变更，请点击统计流量。';
}
function invalidateTrafficWindow() {
  ++trafficRequestId;
  invalidateInterfaceReport();
  globalThis.NmsPerfMap?.pairs(null);
  $('pair-traffic-csv').hidden = true;
  $('pair-traffic').replaceChildren();
  $('pair-traffic-note').textContent = '时间窗已变更，请点击统计流量。';
}
for (const id of ['traffic-interface','traffic-direction']) $(id).addEventListener('change',invalidateInterfaceReport);
for (const id of ['traffic-from','traffic-to']) $(id).addEventListener('input',invalidateTrafficWindow);
for (const id of ['traffic-15m','traffic-1h']) $(id).addEventListener('click',invalidateTrafficWindow);
$('traffic-form').addEventListener('submit', async event => {
  const requestId = ++trafficRequestId, revision = interfaceRevision;
  const isCurrent = () => requestId === trafficRequestId;
  event.preventDefault(); clearPricing(); $('traffic-csv').hidden = true;
  $('traffic-evidence').hidden = $('traffic-evidence-note').hidden = true;
  globalThis.NmsPerfMap?.pairs(null);
  const pairsOnly = $('traffic-interface').disabled;
  const direction = $('traffic-direction').value;
  $('pair-traffic-csv').hidden = true;
  $('traffic-result').textContent = pairsOnly ? '选择接口和时间范围后点击统计流量。' : '正在统计所选时间窗…';
  $('pair-traffic').replaceChildren();
  $('pair-traffic-note').textContent = '正在查询同一时间窗的测试传输量…';
  let params;
  try {
    const start = new Date($('traffic-from').value + '+08:00'), end = new Date($('traffic-to').value + '+08:00');
    if (!Number.isFinite(+start) || !Number.isFinite(+end) || start >= end) throw new Error('请填写有效且起始早于结束的北京时间。');
    params = new URLSearchParams({interface_id: $('traffic-interface').value, from:start.toISOString(), to:end.toISOString(), direction});
  } catch (error) { $('traffic-result').textContent = `统计失败：${error.message}`; $('pair-traffic-note').textContent = '时间范围无效，未执行统计。'; return; }
  async function loadInterface() {
    try {
      const x = await api('/traffic?' + params);
      if (!isCurrent() || revision !== interfaceRevision) return;
      const directionLabel = {in:'仅入方向',out:'仅出方向',both:'入方向与出方向'}[direction] || direction;
      const totals = direction === 'in' ? `入方向：${show(x.in_bytes)} byte`
        : direction === 'out' ? `出方向：${show(x.out_bytes)} byte`
          : `入方向：${show(x.in_bytes)} byte\n出方向：${show(x.out_bytes)} byte`;
      const quality = [];
      if (Number.isFinite(x.covered_s)) {
        quality.push(`已覆盖 ${x.covered_s} 秒，未覆盖 ${x.uncovered_s} 秒`);
        const rates = [];
        if (direction !== 'out') rates.push('入 ' + formatRate(x.in_avg_bps));
        if (direction !== 'in') rates.push('出 ' + formatRate(x.out_avg_bps));
        quality.push('有效时段平均速率　' + rates.join(' · '));
      }
      const causes = new Map();
      for (const item of x.invalid_intervals) causes.set(item.reason, (causes.get(item.reason) || 0) + 1);
      if (causes.size) quality.push([...causes].map(([reason, n]) => named(reason) + ' × ' + n).join(' · '));
      const details = quality.length ? '\n' + quality.join('\n') : '';
      const a = x.attribution;
      const mapping = a ? `\n观测设备：${show(a.device_id)}\n子网：${a.networks.join('、') || '未确认'}（${named(a.mapping_status)}）\n入方向：${a.in_direction}；出方向：${a.out_direction}\n${a.note}` : '';
      $('traffic-result').textContent = `观测接口：${x.observation_point || x.interface_id}\n时间窗：${localTime(x.from)} 至 ${localTime(x.to)}\n方向：${directionLabel}\n${totals}\n覆盖率：${x.coverage_pct}%\n完整窗口：${x.complete ? '是' : '否'}\n无效区间：${x.invalid_intervals.length}${details}\n来源：${named(x.data_source)}\n${x.note}${mapping}`;
      void showPricing(x,params,()=>isCurrent() && revision===interfaceRevision);
      $('traffic-csv').href = base + '/traffic/export.csv?' + params; $('traffic-csv').hidden = false;
      if (['sample','live'].includes(x.data_source) && x.metric_sample_ids?.length + x.invalid_intervals.length <= 4096) {
        $('traffic-evidence').href = base + '/traffic/evidence.zip?' + params;
        $('traffic-evidence').hidden = $('traffic-evidence-note').hidden = false;
      }
    } catch (error) {
      if (isCurrent() && revision === interfaceRevision) $('traffic-result').textContent = `统计失败：${error.message}`;
    }
  }
  if (!pairsOnly) await loadInterface();
  if (!isCurrent()) return;
  const pairParams = new URLSearchParams({from:params.get('from'), to:params.get('to')});
  try {
    const pairs = await api('/traffic/pairs?' + pairParams);
    if (!isCurrent()) return;
    const paint = items => table('pair-traffic', ['客户端 → 服务端', '接收字节', '成功任务数', '任务依据', '来源'],
      items.map(item => [`${item.client_device_id} → ${item.server_device_id}`, item.received_bytes,
        item.task_count, item.task_ids.join('、'), badge(item.data_source)]));
    if(globalThis.NmsPerfMap) globalThis.NmsPerfMap.pairs(pairs.items,paint);
    else paint(pairs.items);
    $('pair-traffic-note').textContent = localTime(params.get('from')) + ' 至 ' + localTime(params.get('to'))
      + (pairs.note ? ' · ' + pairs.note : '')
      + (pairs.excluded_tasks?.length ? ' 已排除 ' + pairs.excluded_tasks.length + ' 条跨界或证据不足的记录。' : '');
    $('pair-traffic-csv').href = base + '/traffic/pairs/export.csv?' + pairParams;
    $('pair-traffic-csv').hidden = false;
  } catch (error) { if (!isCurrent()) return; failed('pair-traffic-note', error); $('pair-traffic').replaceChildren(); }
});
let writeLimitConfig = null;
const writeLimitInputs = {};
let limitRevision = 0;
let savingLimits = false;
let savedLimitValues = '';

function hasLimitDraft() {
  return writeLimitConfig && JSON.stringify(readWriteLimitInputs()) !== savedLimitValues;
}

function renderWriteLimits(config) {
  writeLimitConfig = config;
  for (const key of Object.keys(writeLimitInputs)) delete writeLimitInputs[key];
  $('write-limit-global').checked = config.global_enabled !== false;
  const wrap = $('write-limit-rows');
  wrap.replaceChildren();
  const tableElement = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['范围', '说明', '每窗口次数', '窗口（秒）', '启用'].forEach(text => {
    const th = document.createElement('th'); th.textContent = text; headRow.append(th);
  });
  head.append(headRow); tableElement.append(head);
  const body = document.createElement('tbody');
  (config.scopes || []).forEach(scope => {
    const row = document.createElement('tr');
    const name = document.createElement('td'); name.textContent = scope.label;
    const note = document.createElement('td'); note.textContent = scope.note;
    const limit = document.createElement('td');
    const limitInput = document.createElement('input');
    limitInput.type = 'number'; limitInput.min = '1'; limitInput.max = '1000'; limitInput.step = '1';
    limitInput.value = String(scope.limit); limit.append(limitInput);
    const windowCell = document.createElement('td');
    const windowInput = document.createElement('input');
    windowInput.type = 'number'; windowInput.min = '1'; windowInput.max = '3600'; windowInput.step = '1';
    windowInput.value = String(scope.window_s); windowCell.append(windowInput);
    const enabledCell = document.createElement('td');
    const enabledInput = document.createElement('input');
    enabledInput.type = 'checkbox'; enabledInput.checked = scope.enabled !== false;
    enabledCell.append(enabledInput);
    limitInput.setAttribute('aria-label', scope.label + ' 每窗口次数');
    windowInput.setAttribute('aria-label', scope.label + ' 窗口秒数');
    enabledInput.setAttribute('aria-label', scope.label + ' 启用');
    writeLimitInputs[scope.scope] = {limit:limitInput, window_s:windowInput, enabled:enabledInput};
    [name, note, limit, windowCell, enabledCell].forEach(cell => row.append(cell));
    body.append(row);
  });
  tableElement.append(body); wrap.append(tableElement);
  savedLimitValues = JSON.stringify(readWriteLimitInputs());
  $('write-limit-note').textContent = config.updated_at
    ? `共 ${(config.scopes || []).length} 类写操作；上次保存 ${localTime(config.updated_at)}（${config.updated_by || '未知'}）。${config.persistence || ''}`
    : `共 ${(config.scopes || []).length} 类写操作；当前为默认值，尚未保存过修改。${config.persistence || ''}`;
  $('save-write-limits').disabled = false;
  $('reset-write-limits').disabled = false;
}

function readWriteLimitInputs() {
  const scopes = {};
  Object.keys(writeLimitInputs).forEach(scope => {
    const inputs = writeLimitInputs[scope];
    scopes[scope] = {enabled:inputs.enabled.checked, limit:Number(inputs.limit.value),
      window_s:Number(inputs.window_s.value)};
  });
  return {global_enabled: $('write-limit-global').checked, scopes};
}

async function loadWriteLimits(isCurrent) {
  if (savingLimits || hasLimitDraft()) return;
  const revision = ++limitRevision;
  const mayRender = () => isCurrent() && revision === limitRevision && !savingLimits && !hasLimitDraft();
  const note = $('write-limit-note');
  if (!note) return;
  if (globalThis.NmsAuth) {
    await globalThis.NmsAuth.ready;
    if (!mayRender()) return;
    if (!globalThis.NmsAuth.available && !$('admin-token').value) {
      writeLimitConfig = null;
      $('write-limit-rows').replaceChildren();
      $('save-write-limits').disabled = true;
      $('reset-write-limits').disabled = true;
      note.textContent = '浏览监测数据无需令牌。仅管理员可查看和修改限流配置。';
      return;
    }
  }
  try {
    const config = await api('/settings/write-limits',
      {headers:{'X-Admin-Token':$('admin-token').value}});
    if (mayRender()) renderWriteLimits(config);
  } catch (error) {
    if (!mayRender()) return;
    writeLimitConfig = null;
    $('write-limit-rows').replaceChildren();
    $('save-write-limits').disabled = true;
    $('reset-write-limits').disabled = true;
    note.textContent = `限流配置读取失败，${error.message}`;
  }
}

$('save-write-limits').addEventListener('click', async () => {
  if (savingLimits || !writeLimitConfig) return;
  const draft = readWriteLimitInputs();
  for (const scope of writeLimitConfig.scopes) {
    const {limit, window_s} = draft.scopes[scope.scope];
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000 || !Number.isInteger(window_s) || window_s < 1 || window_s > 3600) {
      $('write-limit-note').textContent = `${scope.label} 未保存。每窗口次数应为 1–1000 的整数，窗口长度应为 1–3600 秒的整数。`;
      return;
    }
  }
  const payload = JSON.stringify(draft);
  savingLimits = true;
  ++limitRevision;
  $('save-write-limits').disabled = true;
  $('reset-write-limits').disabled = true;
  $('write-limit-note').textContent = '正在保存限流配置…';
  try {
    const config = await api('/settings/write-limits', {method:'PUT', headers:{'Content-Type':'application/json',
      'X-Admin-Token':$('admin-token').value}, body:payload});
    if (payload === JSON.stringify(readWriteLimitInputs())) {
      renderWriteLimits(config);
      $('write-limit-note').textContent = `限流配置已保存。${config.persistence || ''}`;
    } else {
      writeLimitConfig = config;
      savedLimitValues = payload;
      $('write-limit-note').textContent = '已保存上次提交的配置，后续修改尚未保存。';
    }
  } catch (error) {
    $('write-limit-note').textContent = `保存失败：${error.message}`;
  } finally {
    savingLimits = false;
    $('save-write-limits').disabled = false;
    $('reset-write-limits').disabled = false;
  }
});
$('reset-write-limits').addEventListener('click', () => {
  if (!writeLimitConfig) return;
  (writeLimitConfig.scopes || []).forEach(scope => {
    const inputs = writeLimitInputs[scope.scope];
    if (!inputs) return;
    inputs.limit.value = String(scope.default_limit);
    inputs.window_s.value = String(scope.default_window_s);
    inputs.enabled.checked = true;
  });
  $('write-limit-global').checked = true;
  $('write-limit-note').textContent = '已填入默认值，尚未保存；点击“保存限流配置”后生效。';
});

$('collect').addEventListener('click', async () => {
  if (pendingNetworkActions.has('collect')) return;
  const reason = networkActionReason('collect');
  if (reason) { $('operation-result').textContent = reason; return; }
  setNetworkPending('collect', true); $('operation-result').textContent = '正在采集…';
  try {
    const result = await api('/collect', {method:'POST', headers:{'Content-Type':'application/json',
      'X-Admin-Token':$('admin-token').value}, body:'{}'});
    $('operation-result').textContent = `采集 #${result.run_id}：${named(result.state)}`; await refresh();
  } catch (error) { $('operation-result').textContent = `采集失败：${error.message}`; }
  finally { setNetworkPending('collect', false); }
});
function iperfParams() {
  return {duration_s:Number($('iperf-duration').value || 2),
    target_bps:Number($('iperf-target').value || 10) * 1_000_000};
}
function showIperfParams() {
  const p = iperfParams();
  $('iperf-start').textContent = `开始 ${p.duration_s} 秒 / ${p.target_bps / 1_000_000} Mbps 测试`;
}
for (const id of ['iperf-duration','iperf-target']) $(id).addEventListener('change', showIperfParams);
showIperfParams();
$('iperf-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (pendingNetworkActions.has('iperf')) return;
  const reason = networkActionReason('iperf');
  if (reason) { $('iperf-result').textContent = reason; return; }
  if (!$('iperf-client').value || !$('iperf-server').value || $('iperf-client').value === $('iperf-server').value) {
    $('iperf-result').textContent = '请选择两台不同的主机作为客户端和服务端。';
    return;
  }
  setNetworkPending('iperf', true);
  $('iperf-result').textContent = '正在创建任务…';
  try {
    const task = await api('/tasks/iperf3', {method:'POST', headers:{'Content-Type':'application/json',
      'X-Admin-Token':$('admin-token').value}, body:JSON.stringify({client_device_id:$('iperf-client').value,
        server_device_id:$('iperf-server').value,...iperfParams()})});
    $('iperf-result').textContent = `任务 ${task.task_id}：${named(task.task_state)}。启用自动刷新时会更新结果，也可点击“刷新数据”。`; await refresh();
  } catch (error) { $('iperf-result').textContent = `任务创建失败：${error.message}`; }
  finally { setNetworkPending('iperf', false); }
});
$('baseline-form').addEventListener('submit', async event => {
  event.preventDefault(); $('security-result').textContent = '正在保存基线…';
  try {
    const required = $('baseline-required')?.checked;
    const text = $('baseline-note').value.trim();
    if (text.startsWith(requiredMarker)) throw Error('说明开头不能使用保留标识，请使用关键服务复选框。');
    const note = required ? (requiredMarker + ' ' + text).trim() : text;
    if (note.length > 200) throw Error('说明过长。关键服务的说明最多 185 个字符。');
    await api('/service-baselines', {method:'POST', headers:{'Content-Type':'application/json',
      'X-Admin-Token':$('admin-token').value}, body:JSON.stringify({device_id:$('baseline-device').value,
        port:Number($('baseline-port').value),allowed:Boolean(required || $('baseline-allowed').value === 'true'), note})});
    baselineInitialized = false;
    $('security-result').textContent = '基线已保存。'; await refresh();
  } catch (error) { $('security-result').textContent = `保存失败：${error.message}`; }
});
$('baseline-device').addEventListener('change', syncBaselineForm);
$('baseline-required')?.addEventListener('change', () => {
  if ($('baseline-required').checked) $('baseline-allowed').value = 'true';
});
$('baseline-allowed').addEventListener('change', () => {
  if ($('baseline-allowed').value === 'false' && $('baseline-required')) $('baseline-required').checked = false;
});
$('risk-filter-apply').addEventListener('click', () => {
  const toIso = value => value ? new Date(value + '+08:00').toISOString() : '';
  const from = $('risk-filter-from').value, to = $('risk-filter-to').value;
  if (Boolean(from) !== Boolean(to)) {
    $('risk-filter-note').textContent = '请同时填写北京时间的开始和结束时间，或同时留空。'; return;
  }
  if (from && to && toIso(from) >= toIso(to)) {
    $('risk-filter-note').textContent = '开始时间必须早于结束时间。'; return;
  }
  riskFilters = {state:$('risk-filter-state').value, device_id:$('risk-filter-device').value,
    from:toIso(from), to:toIso(to)};
  tablePages.set('risks', 0);
  return refresh();
});
$('risk-filter-reset').addEventListener('click', () => {
  $('risk-filter-state').value = ''; $('risk-filter-device').value = '';
  $('risk-filter-from').value = ''; $('risk-filter-to').value = '';
  riskFilters = {state:'', device_id:'', from:'', to:''};
  tablePages.set('risks', 0);
  refresh();
});
$('baseline-port').addEventListener('change', syncBaselineForm);
$('probe-service').addEventListener('click', async () => {
  if (pendingNetworkActions.has('probe')) return;
  const reason = networkActionReason('probe');
  if (reason) { $('security-result').textContent = reason; return; }
  const device = $('baseline-device').value, port = Number($('baseline-port').value);
  if (baselineCatalogComplete && !cachedBaselines.some(item => item.device_id === device && item.port === port)) {
    $('security-result').textContent = '请先核对并保存所选设备和端口的服务基线。';
    return;
  }
  setNetworkPending('probe', true);
  $('security-result').textContent = '正在检查指定端口…';
  try {
    const result = await api('/security/probe', {method:'POST', headers:{'Content-Type':'application/json',
      'X-Admin-Token':$('admin-token').value}, body:JSON.stringify({device_id:device, port})});
    const stateLabels = {open:'开放',closed:'关闭（连接被拒绝）',unavailable:'未知（连接未能确认端口状态）'};
    $('security-result').textContent = `${device} TCP/${port} 端口检查：${stateLabels[result.state] || result.state}。${result.state === 'unavailable' ? '不可达不表示端口已关闭。' : ''}`;
    await refresh();
  } catch (error) { $('security-result').textContent = `检查失败：${error.message}`; }
  finally { setNetworkPending('probe', false); }
});
$('ack-risk').addEventListener('click', async () => {
  const id = Number($('risk-id').value);
  if (!Number.isInteger(id) || id < 1) { $('risk-ack-result').textContent = '请填写有效的风险编号。'; return; }
  try {
    const risk = await api(`/risks/${id}/acknowledge`, {method:'POST', headers:{'X-Admin-Token':$('admin-token').value}});
    $('risk-ack-result').textContent = `风险 #${id}：${named(risk.state)}`; await refresh();
  } catch (error) { $('risk-ack-result').textContent = `确认失败：${error.message}`; }
});
$('refresh').addEventListener('click', refresh);
if (globalThis.NmsAuth) globalThis.NmsAuth.ready.then(() => {
  if (currentHealth) updateNetworkControls(currentHealth);
});
refresh();
