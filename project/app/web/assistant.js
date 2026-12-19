// Short-lived, per-tab chat. The local profile never exposes its key to the page.
(() => {
  const el = id => document.getElementById('assistant-' + id);
  const dialog = el('dialog'), settings = el('settings'), body = el('body');
  const provider = el('provider'), version = el('version'), endpoint = el('base-url');
  const key = el('key'), model = el('model'), question = el('question');
  const messages = el('messages'), form = el('form');
  const routes = new Set(Array.from(document.querySelectorAll('.app-bar nav a, .subnav a'), a => a.hash));
  const currentPage = () => routes.has(location.hash) ? location.hash : '#overview';
  const token = () => document.getElementById('admin-token').value.trim();
  const history = [];
  let available = {}, started = false, busy = false, secret = '', keyOrigin = '';
  const node = (tag, text, className) => {
    const child = document.createElement(tag);
    if (className) child.className = className;
    if (text) child.textContent = text;
    return child;
  };
  const button = (text, className) => {
    const child = node('button', text, className);
    child.type = 'button';
    return child;
  };
  function status(message = '', error = false) {
    el('status').textContent = message;
    el('status').dataset.error = String(error);
  }
  function connection(message, state = '') {
    el('connection').textContent = message;
    el('connection').dataset.state = state;
  }
  function lock(active) {
    busy = active;
    form.setAttribute('aria-busy', String(active));
    for (const id of ['send','test','clear','disconnect','scope','provider','base-url','model','key']) {
      el(id).disabled = active;
    }
    version.disabled = active || provider.value === 'official';
    question.readOnly = active;
    for (const item of el('prompts').children) item.disabled = active;
  }
  function requireAdmin(message) {
    el('auth-note').textContent = message;
    el('auth').hidden = false;
    settings.open = false;
    body.scrollTop = 0;
  }
  async function request(action, payload) {
    await NmsAuth.ready;
    if (!NmsAuth.local && !token()) {
      const message = NmsAuth.available ? '本机授权失效，请重新连接。' : '请先在运行页填入网页管理令牌，再重新打开助手。';
      requireAdmin(message);
      throw new Error(message);
    }
    const path = '/assistant/' + action;
    const options = await NmsAuth.prepare({
      method:'POST', headers:{'Content-Type':'application/json', 'X-Admin-Token':token()}
    }, path);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), action === 'status' ? 30000 : 360000);
    try {
      const response = await fetch('/api/v1' + path, {
        ...options, mode:'same-origin', redirect:'error', cache:'no-store',
        signal:controller.signal, body:JSON.stringify(payload)
      });
      const result = await response.json();
      if (response.status === 401) requireAdmin('网页管理授权未通过，请核对管理令牌。');
      if (!response.ok || result.status !== 'ok') {
        const message = result.error?.message || '助手暂时不可用，请稍后重试。';
        throw new Error(message);
      }
      return result.data;
    } catch (error) {
      if (controller.signal.aborted) throw new Error('等待响应超时，请稍后重试。');
      if (error instanceof TypeError || error instanceof SyntaxError) throw new Error('无法连接助手，请检查网页服务和网络。');
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  function clearChat() {
    messages.replaceChildren();
    history.length = 0;
    question.value = '';
    el('scope').value = 'auto';
    el('welcome').hidden = false;
    status();
  }
  function forgetKey() {
    key.value = secret = keyOrigin = '';
    key.placeholder = '粘贴当前服务商的 API Key';
  }
  function configure() {
    const local = provider.value === 'local', custom = provider.value === 'custom';
    endpoint.closest('label').hidden = model.closest('label').hidden = !custom;
    key.closest('label').hidden = local;
    version.disabled = busy || provider.value === 'official';
    for (const option of version.options) option.disabled = local && !available[option.value];
    if (!custom) version.value = local && !available['1214'] ? '1017' : '1214';
    if (custom) model.value = 'DeepSeek-V4.1-Flash-' + version.value;
    el('help').textContent = local ? '使用本机配置，无需填写密钥。断开只会清空本页对话与连接。'
      : custom ? '只填写可信的 HTTPS 地址。API Key 仅暂存于本页，更换地址后需重新输入。'
      : '使用官方 deepseek-flash。密钥仅暂存于本页，刷新后需要重新输入。';
    connection(local ? '本机 · ' + version.value : '待填写密钥', local ? 'ready' : '');
  }
  provider.addEventListener('change', () => {
    clearChat();
    forgetKey();
    configure();
  });
  endpoint.addEventListener('input', () => {
    forgetKey();
    clearChat();
    connection('待填写密钥');
  });
  version.addEventListener('change', () => {
    if (provider.value === 'custom') model.value = 'DeepSeek-V4.1-Flash-' + version.value;
    connection('Flash · ' + version.value, 'ready');
  });
  model.addEventListener('input', () => {
    const suffix = model.value.trim().match(/(1017|1214)$/);
    if (suffix) version.value = suffix[1];
    connection('待测试');
  });
  key.addEventListener('input', () => {
    if (secret) clearChat();
    secret = keyOrigin = '';
    connection(key.value ? '待测试' : '待填写密钥');
  });
  el('disconnect').addEventListener('click', () => {
    clearChat();
    forgetKey();
    endpoint.value = model.value = '';
    provider.value = 'official';
    configure();
    connection('已断开');
  });
  window.addEventListener('pagehide', forgetKey);

  function credentials() {
    const type = provider.value;
    if (type === 'local') return {provider:type, version:version.value};
    const custom = type === 'custom';
    const origin = custom ? endpoint.value.trim() : 'official';
    if (custom && (!origin.startsWith('https://') || !endpoint.validity.valid || !model.value.trim())) {
      throw new Error('请填写完整的 HTTPS 服务地址和模型 ID。');
    }
    const entered = key.value.trim();
    if (entered) {
      if (entered === token() || /^nms2_/i.test(entered)) {
        forgetKey();
        throw new Error('这里需要模型 API Key，请勿使用网页管理令牌。');
      }
      secret = entered;
      keyOrigin = origin;
      key.value = '';
      key.placeholder = '密钥已暂存，输入新密钥可替换';
    }
    if (!secret || keyOrigin !== origin) {
      forgetKey();
      throw new Error('请先在模型连接中填写当前服务商的 API Key。');
    }
    return custom ? {provider:type, version:version.value, api_key:secret, base_url:origin, model:model.value.trim()}
      : {provider:type, api_key:secret};
  }
  function readyConfig() {
    try { return credentials(); }
    catch (error) {
      settings.open = true;
      body.scrollTop = 0;
      status(error.message, true);
      return null;
    }
  }
  el('test').addEventListener('click', async () => {
    if (busy) return;
    const config = readyConfig();
    if (!config) return;
    lock(true);
    status('正在测试模型连接…');
    try {
      const result = await request('test', config);
      if (!result?.connected) throw new Error('未能验证模型连接。');
      connection('已连接 · ' + version.value, 'connected');
      status('连接成功，可使用 ' + result.model + ' 提问。');
      settings.open = false;
      question.focus();
    } catch (error) {
      connection('测试失败', 'error');
      status(error.message, true);
    } finally { lock(false); }
  });

  function selected(id) {
    const value = document.getElementById(id).value;
    return /^[\w:-]{1,40}$/.test(value) ? value : '';
  }
  function pageSelection(page) {
    const field = {
      '#performance':'ping-trend-device', '#performance/latency':'ping-trend-device',
      '#performance/rates':'metric-trend-interface', '#config/snapshots':'config-diff-device',
      '#accounting':'traffic-interface', '#accounting/interfaces':'traffic-interface',
      '#security':'risk-filter-device', '#security/risks':'risk-filter-device'
    }[page];
    if (page.split('/')[0] === '#fault') return selected('fault-device');
    return field ? selected(field) : '';
  }
  function shortcuts() {
    const page = currentPage();
    const primary = page.split('/')[0];
    const sub = document.querySelector('.subnav a[aria-current="page"]');
    el('page').textContent = sub?.textContent.trim() || document.getElementById('page-title').textContent;
    const traffic = selected('traffic-interface');
    const selection = pageSelection(page);
    if (selection) el('page').textContent += ' · ' + selection;
    const prompts = {
      '#overview':'全网运行情况如何？哪些问题需要我先处理？',
      '#fault':'当前有哪些已核实的故障？列出证据和排查顺序。',
      '#config':'比较 R1 最近两份配置快照，哪些变化需要复核？',
      '#config/snapshots':'比较 ' + (selection || 'R1') + ' 最近两份配置快照，哪些变化需要复核？',
      '#config/topology':'哪些节点或连线异常？依据是什么？',
      '#performance':'帮我分析 ' + selected('ping-trend-device') + ' 的时延和丢包趋势，哪些时段缺少有效样本？',
      '#performance/rates':'解释 ' + selected('metric-trend-interface') + ' 的进出速率趋势和缺测原因。',
      '#performance/iperf':'查阅已有的网络测速记录，哪些测试成功？吞吐量如何？',
      '#accounting':traffic ? '分析 ' + traffic + ' 近 15 分钟的进出流量，统计窗口是否完整？' : '近 15 分钟有多少网元对测试流量？',
      '#accounting/pairs':'近 15 分钟成功测速的网元对传输了多少字节？',
      '#security':'哪些安全风险仍未解除？应该先核实哪些证据？',
      '#security/scans':'最近有持续的入站探测吗？请说明监听覆盖范围。',
      '#operations':'最近的采集成功吗？哪些数据可能已经过期？'
    };
    el('prompts').replaceChildren();
    for (const text of [prompts[page] || prompts[primary],
      primary === '#fault' ? prompts['#operations'] : '有哪些观察记录尚未达到告警条件？',
      primary === '#security' ? prompts['#overview'] : prompts['#security/scans']]) {
      const prompt = button(text, 'assistant-prompt');
      prompt.addEventListener('click', () => {
        question.value = text;
        question.focus();
      });
      el('prompts').append(prompt);
    }
  }
  el('open').addEventListener('click', async () => {
    shortcuts();
    dialog.showModal();
    if (busy) return;
    lock(true);
    try {
      const result = await request('status', {});
      el('auth').hidden = true;
      available = result.models || {};
      const local = result.local_profile && (available['1017'] || available['1214']);
      provider.querySelector('[value="local"]').disabled = !local;
      if (!started || (provider.value === 'local' && !local)) {
        provider.value = local ? 'local' : 'official';
        configure();
        settings.open = !local;
        started = true;
        status();
      }
      if (result.busy >= result.parallel) status('两路模型请求都在运行，稍后再试。');
    } catch (error) {
      status(error.message, true);
      connection('助手未就绪', 'error');
    } finally { lock(false); }
  });
  el('close').addEventListener('click', () => dialog.close());
  el('clear').addEventListener('click', () => { clearChat(); shortcuts(); question.focus(); });
  dialog.addEventListener('click', event => {
    if (event.target.closest('a')) dialog.close();
    if (event.target === dialog && event.clientX < dialog.getBoundingClientRect().left) dialog.close();
  });
  window.addEventListener('hashchange', () => { if (dialog.open) shortcuts(); });

  function evidenceCard(item) {
    const safe = routes.has(item.href);
    const card = node(safe ? 'a' : 'div', '', 'assistant-evidence');
    if (safe) card.href = item.href;
    card.append(node('strong',item.title), node('span',item.summary));
    if (item.time) {
      const parsed = Date.parse(item.time);
      card.append(node('small', '查询于 ' + (Number.isFinite(parsed) && /(?:Z|[+-]\d\d:\d\d)$/.test(item.time)
        ? localTime(item.time) + '（北京时间）' : item.time)));
    }
    return card;
  }

  // Model text never supplies a URL. Re-read the exact live record before both
  // preview and submission, and never retry an ambiguous write automatically.
  function appendAction(parent, action) {
    if (!['ack_event', 'ack_risk'].includes(action.kind) || !Number.isSafeInteger(action.id) ||
        action.id < 1 || !action.device_id || !action.last_seen) return;
    const event = action.kind === 'ack_event';
    const path = (event ? '/events/' : '/risks/') + action.id;
    const record = (event ? '告警' : '风险') + ' #' + action.id;
    const box = node('div', '', 'assistant-proposal');
    const note = node('p', action.detail);
    const row = node('div', '', 'assistant-controls');
    const preview = button('核对并确认', 'assistant-action');
    row.append(preview);
    box.append(node('strong', action.label), note, row);
    parent.append(box);
    async function verify() {
      const item = await api(path);
      const eligible = event
        ? item.event_id === action.id && item.state === 'active' && item.alarm_state === 'confirmed' && !item.acknowledged_at
        : item.risk_id === action.id && item.state === 'open';
      if (!eligible || item.data_source !== 'live' || item.device_id !== action.device_id || item.last_seen !== action.last_seen)
        throw new Error('记录已发生变化，请重新查询，再决定是否确认。');
    }
    preview.addEventListener('click', async () => {
      if (busy || preview.disabled) return;
      preview.disabled = true;
      lock(true);
      try {
        await verify();
        note.textContent = action.device_id + ' · ' + localTime(action.last_seen) +
          '。此操作仅标记已知悉，后续仍需处理。';
        const confirm = button('确认知悉' + record, 'assistant-confirm');
        const cancel = button('取消', 'assistant-cancel');
        row.replaceChildren(confirm, cancel);
        cancel.addEventListener('click', () => {
          note.textContent = action.detail;
          preview.disabled = false;
          row.replaceChildren(preview);
        });
        confirm.addEventListener('click', async () => {
          if (busy || confirm.disabled) return;
          lock(true);
          confirm.disabled = cancel.disabled = true;
          try {
            await verify();
            const result = await api(path + '/acknowledge', {method:'POST', headers:{'X-Admin-Token':token()}});
            note.textContent = (event ? result.acknowledged_at : result.state === 'acknowledged')
              ? record + ' 已标记为知悉。' : '记录已变化，请查看当前状态。';
            await refresh();
          } catch (error) { note.textContent = error.message; }
          finally { row.remove(); lock(false); }
        });
        confirm.focus();
      } catch (error) {
        note.textContent = error.message;
        row.remove();
      } finally { lock(false); }
    });
  }
  function answerText(text) {
    const value = node('div', '', 'assistant-answer');
    // Support emphasis and short identifiers without interpreting links or HTML.
    const parts = text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g);
    if (parts.length === 1) value.textContent = text;
    else parts.forEach((part, i) => {
      if (!(i % 2)) value.append(node('span',part));
      else if (part.startsWith('**')) value.append(node('strong',part.slice(2,-2)));
      else value.append(node('code',part.slice(1,-1)));
    });
    return value;
  }
  function answer(data) {
    const reply = node('article');
    const meta = node('div', '', 'assistant-meta');
    meta.append(node('strong','网管助手'),node('span',data.model));
    reply.append(meta,answerText(data.answer));
    if (data.evidence?.length) {
      reply.append(node('div','数据依据','assistant-sources'));
      for (const item of data.evidence) reply.append(evidenceCard(item));
    }
    for (const action of data.actions || []) appendAction(reply, action);
    messages.append(reply);
    reply.scrollIntoView({block:'start'});
  }
  function chatPayload(config, text) {
    const payload = {...config, question:text, scope:el('scope').value, page:currentPage(), history:history.slice(-8)};
    const selection = pageSelection(payload.page);
    if (selection) payload.selected = selection;
    while (payload.history.length && new TextEncoder().encode(JSON.stringify(payload)).length > 63000) {
      payload.history.splice(0,2);
    }
    return payload;
  }
  question.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.isComposing && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const text = question.value.trim();
    if (busy || !text) return;
    if ([key.value.trim(), secret, token()].some(value => value && text.includes(value)) || /\b(?:sk-|nms2_)[\w-]{12,}/i.test(text)) {
      status('问题中疑似包含密钥或令牌，请先移除。', true);
      return;
    }
    const config = readyConfig();
    if (!config) return;
    lock(true);
    settings.open = false;
    el('welcome').hidden = true;
    const user = node('div',text,'assistant-user');
    messages.append(user);
    body.scrollTop = body.scrollHeight;
    question.value = '';
    status('正在核对监测数据并分析…');
    try {
      const data = await request('ask', chatPayload(config,text));
      if (!data?.answer) throw new Error('助手没有返回结论，请稍后重试。');
      answer(data);
      history.push({role:'user',content:text},{role:'assistant',content:data.answer.slice(0,3000)});
      if (history.length > 8) history.splice(0,2);
      connection('已连接 · ' + version.value, 'connected');
      status();
    } catch (error) {
      user.remove();
      el('welcome').hidden = !messages.children.length;
      question.value = text;
      status(error.message,true);
    } finally { lock(false); }
  });
})();
