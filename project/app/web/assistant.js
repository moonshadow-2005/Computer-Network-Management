// Short-lived, per-tab chat. The local profile never exposes its key to the page.
(() => {
  const el = id => document.getElementById('assistant-' + id);
  const dialog = el('dialog'), settings = el('settings'), body = el('body');
  const provider = el('provider'), version = el('version'), endpoint = el('base-url');
  const key = el('key'), model = el('model'), question = el('question');
  const openaiModel = el('openai-model');
  const currentModel = () => provider.value === 'openai' ? openaiModel.value : version.value;
  const messages = el('messages'), form = el('form');
  const routes = new Map(Array.from(document.querySelectorAll('.app-bar nav a, .subnav a'),
    a => [a.hash,a.textContent.trim()]));
  const currentPage = () => routes.has(location.hash) ? location.hash : '#overview';
  // A hidden password field can be autofilled, even after it was cleared.
  const token = () => NmsAuth.local ? '' : document.getElementById('admin-token').value.trim();
  const history = [];
  let sampleRef = null, actionRef = null, pageRef = null, pendingPage = null;
  let conversation = 0;
  let available = {}, started = false, busy = false, secret = '', keyOrigin = '';
  let keySource = '', manualOpenAI = false;
  const hasOpenAI = () => keySource === 'saved' || keySource === 'environment';
  const usingOpenAIKey = () => provider.value === 'openai' && hasOpenAI() && !manualOpenAI;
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
    for (const id of ['send','test','clear','disconnect','scope','provider','base-url','model','openai-model','key','save-key','switch-key','remove-key']) {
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
  // Only display events explicitly intended for the page. Partial text is
  // transient, and never becomes a reply or a history entry without "done".
  function startProgress(testing = false) {
    const controller = new AbortController();
    const start = performance.now();
    const elapsed = () => (performance.now() - start) / 1000;
    const card = node('div');
    card.id = 'assistant-progress';
    const head = node('div', '', 'assistant-progress-head');
    const stage = node('strong', '正在发送');
    stage.id = 'assistant-stage';
    stage.setAttribute('role','status');
    const clock = node('span', '已用 0 秒');
    clock.id = 'assistant-elapsed';
    clock.setAttribute('aria-hidden','true');
    head.append(stage, clock);
    const tools = node('div', '', 'assistant-tools');
    const rows = new Map();
    const draft = node('div');
    draft.id = 'assistant-draft';
    draft.setAttribute('aria-hidden','true');
    card.append(head, tools, draft);
    let stopped = false, firstText = true, streamText = null, scrollFrame = 0;
    const stop = button('停止等待', 'assistant-stop');
    stop.id = 'assistant-stop';
    stop.title = '仅停止网页等待，后台请求仍可能占用并发名额';
    stop.addEventListener('click', () => {
      stopped = true;
      stop.disabled = true;
      controller.abort();
    });
    status();
    el('send').hidden = true;
    el('send').after(stop);
    if (testing) form.prepend(card);
    else {
      messages.append(card);
      body.scrollTop = body.scrollHeight;
    }
    const timer = setInterval(() => { clock.textContent = '已用 ' + Math.floor(elapsed()) + ' 秒'; }, 1000);
    const log = node('ol');
    function record(text) {
      const item = node('li');
      item.append(node('span',elapsed().toFixed(1) + ' 秒'),node('div',text));
      log.append(item);
    }
    record('正在发送');

    function tool(event) {
      if (!event.tool || !event.title) return;
      let row = rows.get(event.tool);
      if (!row) {
        row = node('div', '', 'assistant-tool');
        row.append(node('strong',event.title),node('span'),node('small'));
        rows.set(event.tool,row);
        tools.append(row);
      }
      row.dataset.state = event.stage;
      row.dataset.partial = String(event.partial === true);
      row.children[1].textContent = event.stage === 'reading' ? '查询中' : event.partial ? '数据缺失' : '已查询';
      row.children[2].textContent = event.summary || '';
    }
    function update(event) {
      // Follow only if the reader was already at the bottom. Coalesce multiple
      // deltas in one network chunk into a single layout update per frame.
      if (!testing && !scrollFrame && body.scrollHeight - body.clientHeight - body.scrollTop < 36) {
        const before = body.scrollTop;
        scrollFrame = requestAnimationFrame(() => {
          if (body.scrollTop >= before) body.scrollTop = body.scrollHeight;
          scrollFrame = 0;
        });
      }
      if (event.type === 'delta' && typeof event.text === 'string' && !testing) {
        if (!event.text) return;
        if (!streamText) {
          streamText = replyWriter(draft);
          stage.textContent = '正在生成回答';
          if (firstText) record('收到首字，正在生成回答');
          firstText = false;
        }
        streamText(event.text);
      } else if (event.type === 'progress' && (typeof event.message === 'string' || event.stage === 'followup')) {
        // A second pass may query the same tool again. Keep its first result visible.
        if (event.stage === 'followup') rows.clear();
        const message = event.message || '正在根据现有结果补查';
        card.dataset.stage = event.stage;
        stage.textContent = message;
        if (event.stage === 'retry' || event.stage === 'fallback') {
          streamText = null;
          draft.replaceChildren();
        }
        if (event.stage === 'reading' || event.stage === 'evidence') tool(event);
        const title = event.title && !message.includes(event.title) ? ' · ' + event.title : '';
        record(message + title + (event.summary ? ' · ' + event.summary : ''));
      }
    }
    return {
      controller, update,
      get stopped() { return stopped; },
      duration: () => elapsed().toFixed(1) + ' 秒',
      trace() {
        const detail = node('details', '', 'assistant-trace');
        record('已收到完整回答');
        detail.append(node('summary', '处理记录 · 用时 ' + this.duration()),log);
        return detail;
      },
      dispose() {
        clearInterval(timer);
        if (scrollFrame) cancelAnimationFrame(scrollFrame);
        card.remove();
        stop.remove();
        el('send').hidden = false;
      }
    };
  }

  async function readEvents(response, work) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8', {fatal:true});
    const signal = work.controller.signal;
    const cancel = () => reader.cancel().catch(() => {});
    signal.addEventListener('abort', cancel, {once:true});
    let pending = '';
    try {
      while (!signal.aborted) {
        const {done, value} = await reader.read();
        if (signal.aborted) break;
        const lines = (pending + decoder.decode(value,{stream:!done})).split('\n');
        pending = done ? '' : lines.pop();
        if (pending.length > 1024 * 1024) throw new Error('助手响应过长，请缩短问题后重试。');
        for (const line of lines) {
          if (!line.trim()) continue;
          const event = JSON.parse(line);
          if (event.type === 'error') throw new Error(event.message || '请求失败，请稍后重试。');
          if (event.type === 'done' && response.ok) return event.data;
          if (response.ok && (event.type === 'progress' || event.type === 'delta')) work.update(event);
        }
        if (done) break;
      }
      throw new Error('助手连接已中断，未收到完整结果，请稍后重试。');
    } finally {
      signal.removeEventListener('abort', cancel);
      cancel();
      reader.releaseLock();
    }
  }
  async function request(action, payload, work) {
    await NmsAuth.ready;
    if (!NmsAuth.local && !token()) {
      const message = NmsAuth.available ? '本机授权失效，请重新连接。' : '请先在运行页填入网页管理令牌，再重新打开助手。';
      requireAdmin(message);
      throw new Error(message);
    }
    if (action === 'openai-key' && (!NmsAuth.local || !keySource)) throw new Error('请从 Windows 本机网关保存密钥。');
    const path = '/assistant/' + action;
    const options = await NmsAuth.prepare({
      method:'POST', headers:{'Content-Type':'application/json', 'X-Admin-Token':token()}
    }, path);
    const controller = work?.controller || new AbortController();
    const streaming = work && typeof ReadableStream !== 'undefined' && typeof TextDecoder !== 'undefined';
    if (streaming) options.headers.Accept = 'application/x-ndjson';
    const timer = setTimeout(() => controller.abort(), action === 'status' ? 30000 : 360000);
    try {
      if (controller.signal.aborted) throw new Error();
      const response = await fetch('/api/v1' + path, {
        ...options, mode:'same-origin', redirect:'error', cache:'no-store',
        signal:controller.signal, body:JSON.stringify(payload)
      });
      if (response.status === 401) requireAdmin('网页管理授权未通过，请核对管理令牌。');
      const type = response.headers?.get('Content-Type')?.split(';')[0].trim().toLowerCase();
      if (streaming && type === 'application/x-ndjson' && response.body?.getReader) {
        return await readEvents(response, work);
      }
      const result = await response.json();
      if (controller.signal.aborted) throw new Error();
      if (!response.ok || result.status !== 'ok') {
        const message = result.error?.message || '助手暂时不可用，请稍后重试。';
        throw new Error(message);
      }
      return result.data;
    } catch (error) {
      if (work?.stopped) throw new Error('已停止等待，尚未完成的模型请求仍可能占用并发名额。');
      if (controller.signal.aborted) throw new Error('等待响应超时，请稍后重试。');
      if (error instanceof TypeError || error instanceof SyntaxError) throw new Error('无法连接助手，请检查网页服务和网络。');
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  function clearChat() {
    conversation++;
    messages.replaceChildren();
    history.length = 0;
    sampleRef = null;
    actionRef = null;
    pageRef = null;
    question.value = '';
    el('scope').value = 'auto';
    el('welcome').hidden = false;
    status();
  }
  function keyError(message = '') {
    el('key-error').textContent = message;
    key.setAttribute('aria-invalid',String(!!message));
  }
  function forgetKey() {
    keyError();
    key.value = secret = keyOrigin = '';
    key.placeholder = provider.value === 'openai' ? '粘贴 OpenAI API Key（sk- 开头）' : '粘贴当前服务商的 API Key';
  }
  function configure() {
    const local = provider.value === 'local', custom = provider.value === 'custom';
    const openai = provider.value === 'openai';
    forgetKey();
    version.closest('label').hidden = openai;
    openaiModel.closest('label').hidden = !openai;
    endpoint.closest('label').hidden = model.closest('label').hidden = !custom;
    const auto = usingOpenAIKey();
    key.closest('label').hidden = local || auto;
    el('local-keys').hidden = !openai || !keySource;
    el('save-key').hidden = auto;
    el('save-key').textContent = keySource === 'saved' ? '更新本机密钥' : '保存到本机';
    el('switch-key').hidden = !hasOpenAI();
    el('switch-key').textContent = auto ? '本次手填' : '用本机密钥';
    el('remove-key').hidden = keySource !== 'saved' && keySource !== 'unavailable';
    version.disabled = busy || provider.value === 'official';
    for (const option of version.options) option.disabled = local && !available[option.value];
    if (!custom) version.value = local && !available['1214'] ? '1017' : '1214';
    if (custom) model.value = 'DeepSeek-V4.1-Flash-' + version.value;
    el('help').textContent = local ? '使用本机配置，无需填写密钥。断开只会清空本页对话与连接。'
      : openai ? '默认用 Luna 节省费用，复杂排查可手动选 Sol。密钥仅暂存于本页，测试连接也会计费。提问时会向 OpenAI 发送脱敏后的问题、对话和监测摘要。'
      : custom ? '只填写可信的 HTTPS 地址。API Key 仅暂存于本页，更换地址后需重新输入。'
      : '使用官方 deepseek-flash。密钥仅暂存于本页，刷新后需要重新输入。';
    if (openai && keySource) {
      const tip = auto ? (keySource === 'saved' ? '使用当前 Windows 账户加密保存的密钥。' : '使用网关的 OPENAI_API_KEY 环境变量。')
        : (keySource === 'unavailable' ? '无法读取已保存的密钥，请重新保存。' : '') +
          '手填仅本页有效。保存后由 Windows 加密，下次默认使用 OpenAI。';
      el('help').textContent = tip + '保存不调用模型。测试和提问会计费，提问会向 OpenAI 发送脱敏的对话和监测摘要。';
    }
    if (auto) return connection('本机 · ' + openaiModel.value, 'ready');
    connection(local ? '本机 · ' + version.value : '待填写密钥', local ? 'ready' : '');
  }
  el('switch-key').addEventListener('click', () => {
    if (busy || !hasOpenAI()) return;
    manualOpenAI = !manualOpenAI;
    clearChat();
    configure();
    if (manualOpenAI) key.focus();
  });
  async function updateKey(remove) {
    if (busy || !NmsAuth.local || !keySource || provider.value !== 'openai') return;
    if (remove && !window.confirm('移除这个 Windows 账户为网管助手保存的 OpenAI 密钥？此操作不会撤销平台密钥或删除环境变量。')) return;
    const config = remove ? null : readyConfig();
    if (!remove && !config?.api_key) return;
    lock(true);
    connection(remove ? '正在移除…' : '正在保存…');
    try {
      const result = await request('openai-key', remove ? {action:'remove'} : {action:'save',api_key:config.api_key});
      keySource = result.openai_key_source;
      manualOpenAI = false;
      if (remove) clearChat();
      configure();
      if (!remove && keySource !== 'saved') throw new Error('密钥未保存，请检查本机网关。');
      status(remove ? '已移除本机保存的密钥。' : '已加密保存。可测试连接或直接提问。');
    } catch (error) {
      connection(remove ? '移除失败' : '保存失败','error');
      keyError(error.message);
    } finally { lock(false); }
  }
  el('save-key').addEventListener('click', () => updateKey(false));
  el('remove-key').addEventListener('click', () => updateKey(true));
  provider.addEventListener('change', () => {
    manualOpenAI = false;
    clearChat();
    configure();
  });
  openaiModel.addEventListener('change', () => {
    if (usingOpenAIKey()) return connection('本机 · ' + openaiModel.value, 'ready');
    connection(secret || key.value.trim() ? '待测试' : '待填写密钥');
    status();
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
    keyError();
    const suffix = model.value.trim().match(/(1017|1214)$/);
    if (suffix) version.value = suffix[1];
    connection('待测试');
  });
  key.addEventListener('input', () => {
    if (usingOpenAIKey()) return forgetKey();
    keyError();
    status();
    if (secret) clearChat();
    secret = keyOrigin = '';
    connection(key.value ? '待测试' : '待填写密钥');
  });
  el('disconnect').addEventListener('click', () => {
    clearChat();
    endpoint.value = model.value = '';
    provider.value = 'official';
    configure();
    connection('已断开');
  });
  window.addEventListener('pagehide', forgetKey);

  function credentials() {
    const type = provider.value;
    if (usingOpenAIKey()) return {provider:'openai', model:openaiModel.value, use_local_key:true};
    if (type === 'local') return {provider:type, version:version.value};
    const custom = type === 'custom';
    const origin = custom ? endpoint.value.trim() : type;
    if (custom && (!origin.startsWith('https://') || !endpoint.validity.valid || !model.value.trim())) {
      throw new Error('请填写完整的 HTTPS 服务地址和模型 ID。');
    }
    const entered = key.value.trim();
    if (entered) {
      if (type !== 'openai' && /^sk-proj-/i.test(entered)) {
        forgetKey();
        throw new Error('请先选择 OpenAI 官方，再输入项目密钥。');
      }
      if (/^nms2_/i.test(entered)) {
        forgetKey();
        throw new Error('这是 nms2_ 开头的网页管理令牌。请改填所选服务商的模型 API Key。');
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
    if (secret === token()) {
      forgetKey();
      throw new Error('两个输入框内容相同。请检查“运行 → 采集管理”的管理令牌，关闭密码自动填充后分别填写。');
    }
    if (type === 'openai') return {provider:type, api_key:secret, model:openaiModel.value};
    return custom ? {provider:type, version:version.value, api_key:secret, base_url:origin, model:model.value.trim()}
      : {provider:type, api_key:secret};
  }
  function readyConfig() {
    keyError();
    try { return credentials(); }
    catch (error) {
      settings.open = true;
      body.scrollTop = 0;
      connection('未发送', 'error');
      status();
      keyError(error.message);
      key.focus();
      return null;
    }
  }
  el('test').addEventListener('click', async () => {
    if (busy) return;
    const config = readyConfig();
    if (!config) return;
    lock(true);
    connection('正在测试连接…');
    el('test').textContent = '测试中…';
    const work = startProgress(true);
    try {
      const result = await request('test', config, work);
      window.NmsAnalytics?.usage(result);
      if (!result?.connected) throw new Error('未能验证模型连接。');
      connection('已连接 · ' + currentModel(), 'connected');
      status('连接成功，用时 ' + work.duration() + '。可使用 ' + result.model + ' 提问。');
      settings.open = false;
      question.focus();
    } catch (error) {
      connection(work.stopped ? '已停止等待' : '测试失败', work.stopped ? '' : 'error');
      status(error.message, !work.stopped);
    } finally {
      el('test').textContent = '测试连接';
      work.dispose();
      lock(false);
    }
  });

  function selected(id) {
    const value = document.getElementById(id).value;
    return /^[\w:-]{1,40}$/.test(value) ? value : '';
  }
  function selectionControl(page) {
    if (page.split('/')[0] === '#fault') return 'fault-device';
    return {
      '#performance':'ping-trend-device', '#performance/latency':'ping-trend-device',
      '#performance/rates':'metric-trend-interface', '#config/snapshots':'config-diff-device',
      '#accounting':'traffic-interface', '#accounting/interfaces':'traffic-interface',
      '#security':'risk-filter-device', '#security/risks':'risk-filter-device'
    }[page];
  }
  function pageSelection(page) {
    const field = selectionControl(page);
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
      '#performance/history':'按当前时段对比三台主机的 Ping 趋势，标出异常对象。',
      '#accounting/analysis':'按当前时段列出接口流量排行，说明覆盖和环比。',
      '#accounting/matrix':'按当前时段分析流量矩阵，哪些方向有记录？能说明哪些流量？',
      '#accounting/bills':'如何核对模拟账单？哪些接口流量可能重复计入？',
      '#fault/replay':'复盘当前时段的故障，对照配置快照与性能变化。',
      '#operations/health':'检查系统健康、采集覆盖与成功率。',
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
    const samplePrompt = page === '#performance/rates' && selection
      ? '查 ' + selection + ' 最新一条原始采样，列出接口速率编号及进出速率。'
      : '查 ' + (selected('ping-trend-device') || 'DEV') + ' 最新一条原始采样，这轮 Ping 发了多少包，收到多少包？';
    el('prompts').replaceChildren();
    for (const text of [prompts[page] || prompts[primary],
      primary === '#performance' ? samplePrompt : primary === '#fault' ? prompts['#operations'] : '有哪些观察记录尚未达到告警条件？',
      primary === '#security' ? prompts['#overview'] : primary === '#overview' ? '画出三台主机近 24 小时的 Ping 曲线。' : prompts['#security/scans'],
      '请从 host-1 向 host-2 发起一次测速，2 秒，10 Mbps。', '请对 DEV 执行一轮采集。']) {
      const prompt = button(text, 'assistant-prompt');
      prompt.addEventListener('click', () => {
        if (busy) return;
        if (text.includes('发起一次测速') || text.includes('执行一轮采集')) el('scope').value = 'auto';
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
      const oldSource = keySource;
      keySource = NmsAuth.local && ['saved','environment','none','unavailable'].includes(result.openai_key_source)
        ? result.openai_key_source : '';
      available = result.models || {};
      const local = result.local_profile && (available['1017'] || available['1214']);
      provider.querySelector('[value="local"]').disabled = !local;
      if (!started || (provider.value === 'local' && !local)) {
        if (started) clearChat();
        manualOpenAI = false;
        provider.value = keySource === 'saved' ? 'openai' : local ? 'local' : hasOpenAI() ? 'openai' : 'official';
        configure();
        settings.open = !local && !usingOpenAIKey();
        started = true;
        status();
      } else if (provider.value === 'openai' && oldSource !== keySource) {
        clearChat();
        manualOpenAI = false;
        configure();
        settings.open = true;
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
    const link = event.target.closest('a');
    if (link && link.target !== '_blank') dialog.close();
    if (event.target === dialog && event.clientX < dialog.getBoundingClientRect().left) dialog.close();
  });
  window.addEventListener('hashchange', () => {
    // views.js has now activated the requested subpage and enabled its filters.
    if (pendingPage?.href === location.hash) applyTarget(pendingPage);
    pendingPage = null;
    if (dialog.open) shortcuts();
  });

  function targetControl({href,target}) {
    const id = selectionControl(href);
    if (!id || !target) return;
    const select = document.getElementById(id);
    if (select && Array.from(select.options).some(o => !o.disabled && o.value === target)) return select;
  }
  function applyTarget({href,target}) {
    const select = targetControl({href,target});
    if (!select || select.disabled || select.value === target) return;
    const id = selectionControl(href);
    select.value = target;
    select.dispatchEvent(new Event('change',{bubbles:true}));
    if (id === 'traffic-interface') {
      document.getElementById('traffic-csv').hidden = true;
      document.getElementById('traffic-result').textContent = '已选择 ' + target + '，核对时间范围后点击“统计流量”。';
    } else if (id === 'risk-filter-device') {
      document.getElementById('risk-filter-note').textContent = '已选择 ' + target + '，请应用筛选后核对风险记录。';
    }
  }
  function visit(page) {
    if (!routes.has(page.href)) return;
    if (page.target && !targetControl(page)) {
      status('可选对象中没有 ' + page.target + '，已保留当前页面。请刷新后再试。',true);
      return;
    }
    pageRef = page;
    dialog.close();
    if (location.hash === page.href) {
      applyTarget(page);
      window.scrollTo(0,0);
    } else {
      pendingPage = page;
      location.hash = page.href;
    }
  }
  function explicitVisit(text) {
    const command = text.trim().replace(/[ \t]+/g,'').replace(/[。！!]+$/,'');
    // A question, alternative, negation or new-window request needs a click.
    if (/[\n?？；;，,、。]|不|别|禁止|取消|无需|哪里|在哪|哪儿|哪个|如何|怎么|是否|为什么|吗|么|或|还是|同时|然后|并且|新(?:的|建)?(?:窗|开|标签|页面|浏览器)|另|弹窗|外部|链接|独立窗口/.test(command)) return false;
    return /^(?:请|麻烦|你|现在|直接|帮我|给我|为我|替我|帮忙|我想)*(?:打开|跳转|跳到|切换到|切到|进入|前往|转到|直达|带我去|带我到).+/.test(command);
  }
  function navigation(reply, data) {
    if (!Array.isArray(data.navigation) || !data.navigation.length) return;
    const pages = [];
    for (const item of data.navigation.slice(0,3)) {
      if (!routes.has(item?.href)) continue;
      const target = item.target ?? '';
      if (typeof target !== 'string' || (target && !/^(?:dev|r\d{1,2}|r-\d+-\d+|host-[123]|sample-router|sample-host-\d+)(?::[1-9]\d{0,8})?$/i.test(target))) continue;
      if (!pages.some(p => p.href === item.href && p.target === target)) pages.push({href:item.href,target});
    }
    if (!pages.length) return;
    const unique = data.navigation.length === 1;
    pageRef = unique ? pages[0] : null;
    const group = node('div','','assistant-navigation');
    for (const page of pages) {
      const primary = page.href.split('/')[0];
      const label = (primary === page.href ? '' : routes.get(primary) + ' → ') + routes.get(page.href);
      const destination = button(label + (page.target ? ' · ' + page.target : ''),'assistant-destination');
      destination.dataset.href = page.href;
      destination.dataset.target = page.target;
      destination.addEventListener('click', () => visit(page));
      const link = node('a','新窗口打开','assistant-new-window');
      link.href = '/' + page.href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.title = '新窗口只打开对应页面，不带入筛选条件和手填令牌';
      link.setAttribute('aria-label','新窗口打开' + label);
      group.append(destination,link);
    }
    reply.append(group);
    if (unique && data.open_page === true && data.model === '站内导航' && !data.actions?.length) return pages[0];
  }

  const sampleTypes = {ping:'Ping', metric:'接口速率', counter:'原始计数器', status:'接口状态'};
  const sampleId = value => Number.isSafeInteger(value) && value > 0;
  function sampleTime(at) {
    if (typeof at !== 'string' || !/(?:Z|[+-]\d\d:\d\d)$/.test(at) || !Number.isFinite(Date.parse(at))) return '';
    return new Date(Date.parse(at) + 8 * 3600000).toISOString().slice(0,19).replace('T',' ');
  }
  function sampleReference(kind, row) {
    const target = kind === 'ping' ? row.device_id : row.interface_id;
    const id = kind === 'metric' ? row.metric_id : row.sample_id;
    if (!sampleId(id) || typeof target !== 'string' || !/^[\w-]{1,40}(?::[1-9]\d{0,8})?$/.test(target) ||
        !sampleTime(row.sampled_at)) return null;
    return {kind, target, id, at:row.sampled_at};
  }
  function sampleRow(kind, row) {
    const ref = sampleReference(kind,row);
    const target = kind === 'ping' ? row.device_id : row.interface_id;
    const id = kind === 'metric' ? row.metric_id : row.sample_id;
    const when = sampleTime(row.sampled_at);
    const item = node('div', '', 'assistant-sample');
    const head = node('div', '', 'assistant-sample-head');
    head.append(node('strong', (target || '未知对象') + ' · ' + sampleTypes[kind] + (sampleId(id) ? ' #' + id : '')),
      node('span', '来源 · ' + named(row.data_source)));
    item.append(head, node('div', '采样时间（北京时间）' + (when || '未知'), 'assistant-sample-time'));
    const facts = node('dl');
    const add = (label,value) => appendFact(facts,label,value);
    const numeric = (value,unit) => Number.isFinite(value) && value >= 0 ? value + unit : '未知';
    // Keep 64-bit counter strings intact. Number conversion can round off bytes.
    const integer = (value, unit) => (typeof value === 'string' && /^\d+$/.test(value)) ||
      (Number.isSafeInteger(value) && value >= 0) ? value + unit : '未知';
    if (kind === 'ping') {
      add('本轮发包',numeric(row.packets_sent,' 个'));
      add('本轮收包',numeric(row.packets_received,' 个'));
      const measured = row.query_status === 'ok';
      add('平均往返时间',measured && row.loss_pct !== 100 && row.packets_received !== 0 ? numeric(row.rtt_ms,' ms') : '未知');
      add('丢包率',measured && row.loss_pct <= 100 ? numeric(row.loss_pct,'%') : '未知');
    } else if (kind === 'metric') {
      add('有效性',row.valid === true ? '有效' : row.valid === false ? '无效' : '未知');
      if (row.interval_start) add('区间起点',sampleTime(row.interval_start) || '未知');
      add('入速率',row.valid === true ? rateLabel(row.in_rate_bps) : '未知');
      add('出速率',row.valid === true ? rateLabel(row.out_rate_bps) : '未知');
      if (row.valid === true) {
        add('区间入流量',integer(row.in_delta_bytes,' 字节'));
        add('区间出流量',integer(row.out_delta_bytes,' 字节'));
        add('入利用率',numeric(row.in_util_pct,'%'));
        add('出利用率',numeric(row.out_util_pct,'%'));
      }
    } else if (kind === 'counter') {
      add('累计入流量',integer(row.in_octets,' 字节'));
      add('累计出流量',integer(row.out_octets,' 字节'));
      add('设备运行计时',integer(row.sys_uptime_ticks,' ticks'));
      add('计数中断标记',integer(row.discontinuity_ticks,' ticks'));
    } else {
      add('管理状态',named(row.admin_status));
      add('运行状态',named(row.oper_status));
    }
    if (kind !== 'metric' || row.query_status) add('查询状态',named(row.query_status));
    if (row.invalid_reason) add('无效原因',named(row.invalid_reason));
    item.append(facts);
    const follow = node('div', '', 'assistant-followups');
    function suggest(label,text) {
      const next = button(label,'assistant-follow');
      next.title = '填入问题，确认后再发送';
      next.addEventListener('click', () => {
        if (busy) return;
        el('scope').value = 'auto';
        question.value = text;
        question.focus();
      });
      follow.append(next);
    }
    if (ref) {
      suggest('查前一条', '查 ' + target + ' 在北京时间 ' + when + ' 前一条 ' + sampleTypes[kind] + ' 样本');
      if (kind === 'metric' && Array.isArray(row.source_sample_ids)) {
        for (const source of row.source_sample_ids.filter(sampleId)) {
          suggest('查计数器 #' + source, '查 ' + target + ' 的原始计数器 #' + source);
        }
      }
      item.append(follow);
    }
    return item;
  }

  function evidenceCard(item) {
    // A plain performance hash can open a different device. Show exact rows here.
    const safe = !item.samples && routes.has(item.href);
    const card = node(safe ? 'a' : 'div', '', 'assistant-evidence');
    if (safe) card.href = item.href;
    card.append(node('strong',item.title), node('span',item.summary));
    if (item.time) {
      const parsed = Date.parse(item.time);
      card.append(node('small', '查询于 ' + (Number.isFinite(parsed) && /(?:Z|[+-]\d\d:\d\d)$/.test(item.time)
        ? localTime(item.time) + '（北京时间）' : item.time)));
    }
    const {kind,rows} = item.samples || {};
    if (Object.hasOwn(sampleTypes,kind) && Array.isArray(rows) && rows.length) {
      const details = node('details','','assistant-samples');
      details.open = rows.length === 1;
      details.append(node('summary','查看样本明细 · ' + rows.length + ' 条'));
      for (const row of rows) details.append(sampleRow(kind,row));
      card.append(details);
    }
    return card;
  }

  // These are the only operation parameters the page will submit. Neither a
  // URL nor a free-form label supplied with an assistant proposal is executed.
  const testHosts = ['host-1','host-2','host-3'];
  const collectionTargets = [null,'dev',...testHosts,
    'r-0-1','r-0-2','r-1-5','r-1-6','r-0-5','r-2-2','r-0-8','r-3-2'];
  const taskIdPattern = /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/i;
  const activeStates = ['pending','running'];
  function validTest(params, hosts) {
    return hosts.includes(params.client_device_id) && hosts.includes(params.server_device_id) &&
      params.client_device_id !== params.server_device_id &&
      Number.isInteger(params.duration_s) && params.duration_s >= 1 && params.duration_s <= 3 &&
      Number.isInteger(params.target_bps) && params.target_bps % 1000000 === 0 &&
      params.target_bps >= 1000000 && params.target_bps <= 10000000;
  }
  async function verifyOperation(test) {
    const health = await api('/health', {cache:'no-store'});
    if (health?.live_enabled !== true) throw new Error('当前未启用真实采集。');
    if (!test) return;
    const allowed = testHosts.filter(host => Array.isArray(health.iperf3_allowed_devices) &&
      health.iperf3_allowed_devices.includes(host));
    if (health.iperf3_enabled !== true || !validTest(test,allowed)) {
      throw new Error('测速未启用，或所选主机不在当前测速名单内。');
    }
    return allowed;
  }
  function writeOptions(payload) {
    return {method:'POST',mode:'same-origin',redirect:'error',headers:{
      'Content-Type':'application/json','X-Admin-Token':token()
    },body:JSON.stringify(payload)};
  }
  function operationError(error, speed) {
    if (error.status === 409 || /already running|already in use/i.test(error.message)) {
      return speed ? '测速端点正忙，本次未创建任务。请稍后重新提问。'
        : 'DEV 正在采集，本次未创建新轮次。请稍后查看采集记录。';
    }
    if (error.status === 429) return '操作过于频繁，本次未执行。请稍后重试。';
    if ([401,403,404,422,503].includes(error.status) || /管理令牌|授权/.test(error.message)) {
      return '服务拒绝了请求，请核对管理授权、操作参数和服务开关。';
    }
    return '无法确定提交结果，未自动重试。请先到' + (speed ? '“性能 → 网络测速”' : '“运行 → 采集记录”') + '核实，避免重复执行。';
  }
  function describeTest(test) {
    return test.client_device_id + ' → ' + test.server_device_id + ' · ' + test.duration_s + ' 秒 · ' +
      test.target_bps / 1000000 + ' Mbps';
  }
  function editTest(box, test, hosts) {
    const fields = node('div','','assistant-parameters');
    function select(name, label, values, initial) {
      const field = node('label',label);
      const input = node('select','','assistant-' + name);
      for (const [value,text] of values) {
        const option = node('option',text);
        option.value = String(value);
        input.append(option);
      }
      input.value = String(initial);
      field.append(input);
      fields.append(field);
      return input;
    }
    const directions = hosts.flatMap(from => hosts.filter(to => to !== from).map(to =>
      [from + '/' + to, from + ' → ' + to]));
    const direction = select('direction','测速方向',directions,test.client_device_id + '/' + test.server_device_id);
    const duration = select('duration','时长',[1,2,3].map(n => [n,n + ' 秒']),test.duration_s);
    const bandwidth = select('bandwidth','目标速率',Array.from({length:10},(_,i) => [i+1,(i+1) + ' Mbps']),test.target_bps/1000000);
    box.append(fields);
    return () => {
      const [client,server] = direction.value.split('/');
      const params = {client_device_id:client,server_device_id:server,duration_s:Number(duration.value),
        target_bps:Number(bandwidth.value)*1000000};
      if (!directions.some(([value]) => value === direction.value) || !validTest(params,hosts)) {
        throw new Error('请使用列表中的方向、时长和目标速率。');
      }
      fields.remove();
      return params;
    };
  }
  function interpret(text) {
    const btn = button('解读结果','assistant-interpret');
    btn.addEventListener('click', () => {
      if (busy) return;
      el('scope').value = 'auto';
      question.value = text;
      question.focus();
    });
    return btn;
  }
  function appendFact(list,term,value) {
    const detail = node('dd');
    if (value instanceof Node) detail.append(value);
    else detail.textContent = String(value);
    list.append(node('dt',term),detail);
  }
  function resultFields(result, entries) {
    result.replaceChildren();
    for (const [term,value] of entries) appendFact(result,term,value);
  }
  function showRun({result,controls,note}, run) {
    if (!sampleId(run?.run_id) || !Array.isArray(run.details)) throw new Error('Invalid collection response');
    actionRef = {kind:'collect',id:run.run_id};
    const ok = run.details.filter(item => item.status === 'ok').length;
    note.textContent = '采集轮次 #' + run.run_id + ' · ' + named(run.state);
    resultFields(result, [['开始时间',localTime(run.started_at) + '（北京时间）'],
      ['结果数',run.details.length + ' 条'],['成功',ok + ' 条'],['需核实',(run.details.length - ok) + ' 条']]);
    controls.replaceChildren(interpret('解读采集轮次 #' + run.run_id));
    void refresh();
  }

  // Wait before the single write. Cancellation and expiration cannot replay
  // an operation or cancel another user's existing collection cycle.
  async function waitForCollector({controls,note}) {
    const controller = new AbortController();
    const stop = button('取消等待','assistant-queue-cancel');
    const deadline = performance.now() + 60000;
    let pause, wake, expired = false;
    function cancel() {
      stop.disabled = true;
      controller.abort();
      clearTimeout(pause);
      wake?.();
    }
    stop.addEventListener('click',cancel);
    controls.replaceChildren(stop);
    const timer = setTimeout(() => { expired = true; cancel(); },60000);
    try {
      while (!controller.signal.aborted && performance.now() < deadline) {
        const latest = await api('/collector-runs?limit=1',{signal:controller.signal,cache:'no-store'});
        if (controller.signal.aborted || performance.now() >= deadline) break;
        if (!Array.isArray(latest?.items)) throw new Error('无法核实当前采集状态。');
        if (latest.items[0]?.state !== 'running') return true;
        note.textContent = 'DEV 正在采集。等待当前轮次结束后提交一次，最多再等 ' +
          Math.ceil((deadline - performance.now()) / 1000) + ' 秒。';
        await new Promise(resolve => { wake = resolve; pause = setTimeout(resolve,2000); });
      }
    } catch (error) {
      if (!controller.signal.aborted) throw error;
    } finally {
      clearTimeout(timer);
      controls.replaceChildren();
    }
    note.textContent = (expired || performance.now() >= deadline ? '等待已超时' : '已取消等待') + '，未提交新一轮采集。';
    return false;
  }

  function monitorTest({note,controls,result}, params, task) {
    const id = task?.task_id;
    if (typeof id !== 'string' || !taskIdPattern.test(id)) throw new Error('Invalid task ID');
    const path = '/tasks/' + id;
    const chat = conversation;
    const check = button('查询状态','assistant-task-check');
    const cancel = button('取消测速','assistant-task-cancel');
    let timer, finished = false, revision = 0, polls = 0, cancelling = false;
    const current = () => chat === conversation && !finished;
    const measure = (value,unit) => Number.isFinite(value) && value >= 0 ? value + unit : '未知';
    function render(item) {
      if (item.task_id !== id || item.type !== 'iperf3' || item.data_source !== 'live' ||
          item.client_device_id !== params.client_device_id || item.server_device_id !== params.server_device_id ||
          item.params?.duration_s !== params.duration_s || item.params?.target_bps !== params.target_bps ||
          ![...activeStates,'succeeded','failed','cancelled'].includes(item.task_state)) {
        throw new Error('Task identity changed');
      }
      const active = activeStates.includes(item.task_state);
      const entries = [['任务编号',id],['状态',named(item.task_state)]];
      if (item.finished_at) entries.push(['完成时间',localTime(item.finished_at) + '（北京时间）']);
      if (item.task_state === 'succeeded') {
        const data = item.result || {};
        entries.push(['发送速率',rateLabel(data.sent_bps)],['接收速率',rateLabel(data.received_bps)],
          ['发送字节',measure(data.sent_bytes,' 字节')],['接收字节',measure(data.received_bytes,' 字节')],
          ['重传',measure(data.retransmits,' 次')]);
      }
      resultFields(result,entries);
      if (active) {
        note.textContent = cancelling ? '已请求取消，正在核实任务状态…' : '已提交测速，正在查询结果…';
        controls.replaceChildren(check,cancel);
        check.disabled = false;
        if (++polls <= 25) timer = setTimeout(() => query(false),1200);
        else note.textContent = '任务仍在运行。可继续查询状态，系统不会重复提交。';
      } else {
        finished = true;
        actionRef = {kind:'iperf3',id};
        note.textContent = item.task_state === 'succeeded' ? '真实测速已完成。结果仅代表本次限速测试。'
          : item.task_state === 'cancelled' ? '测速已取消。' : '测速失败，请在网络测速页查看错误。';
        controls.replaceChildren(interpret('解读测速任务 ' + id));
        void refresh();
      }
    }
    async function query(cancelTask) {
      if (!current() || (cancelTask ? cancel.disabled : check.disabled)) return;
      clearTimeout(timer);
      const version = ++revision;
      check.disabled = true;
      if (cancelTask) {
        cancelling = true;
        cancel.disabled = true;
        note.textContent = '正在请求取消测速…';
      }
      try {
        const next = cancelTask ? await api(path + '/cancel',writeOptions({})) : await api(path,{cache:'no-store'});
        if (current() && version === revision) render(next);
      } catch (error) {
        if (!current() || version !== revision) return;
        note.textContent = (cancelTask ? '取消结果未知。' : '未能核实任务状态。') + '请查询状态，不要重复提交。';
        check.disabled = false;
        if (cancelTask) timer = setTimeout(() => query(false),1200);
      }
    }
    check.addEventListener('click', () => query(false));
    cancel.addEventListener('click', () => query(true));
    render(task);
  }

  function appendOperation(parent, action) {
    const speed = action.kind === 'iperf3';
    const fields = speed ? ['client_device_id','server_device_id','duration_s','target_bps'] : ['device_id'];
    if (Object.keys(action).some(key => !['kind','label','detail',...fields].includes(key))) return;
    if (speed ? !validTest(action,testHosts) : !collectionTargets.includes(action.device_id)) return;
    const box = node('div','','assistant-operation');
    box.dataset.kind = action.kind;
    const target = action.device_id === 'dev' ? 'DEV' : action.device_id;
    const scope = node('div',speed ? describeTest(action) : target === null ? '全部受管设备' : '仅 ' + target,'assistant-operation-scope');
    const note = node('p',speed ? '确认后会在两端产生真实测试流量。' : '确认后将读取设备状态并保存新样本。','assistant-operation-note');
    note.setAttribute('role','status');
    const settings = node('div');
    const result = node('dl','','assistant-operation-result');
    const controls = node('div','','assistant-operation-controls');
    const preview = button('核对操作','assistant-preview');
    const decline = button('放弃','assistant-decline');
    controls.append(preview,decline);
    box.append(node('strong',speed ? '发起受控测速' : '执行一轮采集'),scope,note,settings,result,controls);
    parent.append(box);
    let closed = false;
    decline.addEventListener('click', () => {
      if (closed || busy) return;
      closed = true;
      settings.replaceChildren();
      controls.replaceChildren();
      note.textContent = '已放弃，未提交。';
    });
    preview.addEventListener('click', async () => {
      if (closed || busy || preview.disabled) return;
      preview.disabled = true;
      lock(true);
      note.textContent = '正在核对实时服务状态…';
      try {
        const hosts = await verifyOperation(speed ? action : null);
        const readTest = speed ? editTest(settings,action,hosts) : null;
        const execute = button(speed ? '确认发起测速' : '确认执行采集','assistant-execute');
        if (speed) scope.textContent = 'iperf3 · TCP';
        note.textContent = speed ? '将按下方方向和参数产生真实测试流量。'
          : '将采集并保存真实数据。如 DEV 正忙，最多等 60 秒再提交一次。';
        controls.replaceChildren(execute,decline);
        execute.addEventListener('click', async () => {
          if (closed || busy || execute.disabled) return;
          closed = true;
          execute.disabled = true;
          lock(true);
          controls.replaceChildren();
          note.textContent = '正在复核操作…';
          let submitting = false;
          try {
            const test = speed ? readTest() : null;
            if (speed) scope.textContent = describeTest(test);
            else if (!await waitForCollector({controls,note})) return;
            await verifyOperation(test);
            submitting = true;
            note.textContent = speed ? '正在提交测速…' : '正在执行采集，请等待本轮结果…';
            if (speed) monitorTest({note,controls,result},test,await api('/tasks/iperf3',writeOptions(test)));
            else showRun({note,controls,result},await api('/collect',writeOptions(action.device_id ? {device_id:action.device_id} : {})));
          } catch (error) {
            note.textContent = submitting ? operationError(error,speed) : '未提交。' + error.message;
            settings.replaceChildren();
          } finally { lock(false); }
        });
      } catch (error) {
        note.textContent = '未提交。' + error.message;
        controls.replaceChildren(decline);
      } finally { lock(false); }
    });
  }

  // Model text never supplies a URL. Re-read the exact live record before both
  // preview and submission, and never retry an ambiguous write automatically.
  function appendAction(parent, action) {
    if (action.kind === 'iperf3' || action.kind === 'collect') return appendOperation(parent,action);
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
  // Keep model output as text. Only the fixed elements below can be created.
  function inlineText(parent, text) {
    const parts = text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g);
    if (parts.length === 1) parent.textContent = text;
    else parts.forEach((part, i) => {
      if (!(i % 2)) parent.append(document.createTextNode(part));
      else if (part.startsWith('**')) parent.append(node('strong',part.slice(2,-2)));
      else parent.append(node('code',part.slice(1,-1)));
    });
  }
  function tableCells(line, partial = false) {
    if (!line.includes('|')) return null;
    const text = line.trim();
    const cells = [];
    let pos = 0, cell = '';
    // Escaped pipes and pipes inside inline code belong to the current cell.
    for (const m of text.matchAll(/\\[\\|]|`[^`\n]+`|\|/g)) {
      cell += text.slice(pos,m.index);
      if (m[0] === '|') {
        if (m.index) cells.push(cell.trim());
        cell = '';
      } else cell += m[0] === '\\|' ? '|' : m[0];
      pos = m.index + m[0].length;
    }
    if (pos < text.length || cell) cells.push((cell + text.slice(pos)).trim());
    if (cells.length >= 2 || (partial && text.startsWith('|'))) return cells;
    return cells.length && text.startsWith('|') && text.endsWith('|') ? cells : null;
  }
  function replyTable(root, headings, separators) {
    const box = node('div','','assistant-table');
    box.setAttribute('role','region');
    box.setAttribute('aria-label','回答表格，可横向滚动');
    box.tabIndex = 0;
    const table = node('table'), head = node('thead'), rows = node('tbody');
    const align = separators.map(s => s.endsWith(':') ? (s.startsWith(':') ? 'center' : 'right') : 'left');
    function add(values, header = false) {
      const tr = node('tr');
      values.forEach((text,i) => {
        const cell = node(header ? 'th' : 'td');
        if (header) cell.setAttribute('scope','col');
        cell.dataset.align = align[i];
        // Keep the measured value and its parenthesized time together on narrow screens.
        const timed = !header && text.match(/^(.+?)(（[^（）]*\d{1,2}:\d{2}[^（）]*）)$/);
        if (!header && /^[-+]?\d+(?:[.,]\d+)*\s*[a-z%/]{1,8}$/i.test(text)) cell.className = 'assistant-quantity';
        inlineText(cell,timed ? timed[1] : text);
        if (timed) cell.append(node('span',timed[2],'assistant-cell-time'));
        tr.append(cell);
      });
      (header ? head : rows).append(tr);
      return tr;
    }
    add(headings,true);
    table.append(head,rows);
    box.append(table);
    root.append(box);
    return {count:headings.length,add};
  }
  // Commit complete lines once. While streaming, only the unfinished row is
  // provisional, so a long table keeps its scroll position as new rows arrive.
  function replyWriter(root) {
    let candidate = null, table = null, fence = '', tail = '', preview = null, blank = null;
    function commit(line, newline) {
      const marker = line.match(/^ {0,3}(`{3,}|~{3,})/);
      const literal = fence || marker;
      if (!fence && marker) fence = marker[1];
      else if (fence && marker?.[1].startsWith(fence) && !line.slice(marker[0].length).trim()) fence = '';
      const cells = literal ? null : tableCells(line);
      if (candidate && cells?.length === candidate.cells.length && cells.every(s => /^:?-+:?$/.test(s))) {
        candidate.element.remove();
        candidate.blank?.remove();
        table = replyTable(root,candidate.cells,cells);
        candidate = null;
        return;
      }
      candidate = null;
      if (table && cells?.length === table.count) {
        table.add(cells);
        return;
      }
      const afterTable = !!table;
      table = null;
      if (afterTable && !line.trim()) return;
      const element = node('span');
      if (literal) element.textContent = line + newline;
      else inlineText(element,line + newline);
      root.append(element);
      if (cells) candidate = {cells,element,blank};
      blank = !literal && !line.trim() ? element : null;
    }
    return (chunk, final = false) => {
      if (!final && !table && preview && !chunk.includes('\n')) {
        tail += chunk;
        preview.appendData(chunk);
        return;
      }
      const lines = (tail + chunk).split('\n');
      tail = lines.pop();
      if (preview) preview.remove();
      preview = null;
      for (const line of lines) commit(line.replace(/\r$/,''),'\n');
      if (!tail) return;
      if (final) return commit(tail,'');
      const cells = table && tableCells(tail,true);
      if (table && cells && cells.length <= table.count) {
        preview = table.add(cells);
      } else {
        preview = document.createTextNode(tail);
        root.append(preview);
      }
    };
  }
  function answerText(text) {
    const value = node('div', '', 'assistant-answer');
    if (text.includes('|') && text.includes('\n')) replyWriter(value)(text,true);
    else inlineText(value,text);
    return value;
  }
  function answer(data, trace) {
    const reply = node('article');
    const meta = node('div', '', 'assistant-meta');
    meta.append(node('strong','网管助手'),node('span',data.model));
    reply.append(meta,trace,answerText(data.answer));
    window.NmsAnalytics?.usage(data,reply);
    if (data.chart) window.NmsAnalytics?.inline(reply,data.chart);
    const destination = navigation(reply,data);
    if (data.evidence?.length) {
      reply.append(node('div','数据依据','assistant-sources'));
      for (const item of data.evidence) reply.append(evidenceCard(item));
    }
    for (const action of data.actions || []) appendAction(reply, action);
    messages.append(reply);
    for (const {samples} of data.evidence || []) {
      if (!samples || !Object.hasOwn(sampleTypes,samples.kind) || !Array.isArray(samples.rows)) continue;
      const ref = samples.rows.map(row => sampleReference(samples.kind,row)).find(Boolean);
      if (ref) sampleRef = ref;
    }
    return destination;
  }
  function chatPayload(config, text) {
    const payload = {...config, question:text, scope:el('scope').value, page:currentPage(), history:history.slice(-8)};
    if (payload.page === '#accounting/matrix') {
      const range = window.NmsAccounting?.range();
      if (range && ['links','flows','tests','inventory'].includes(range.kind)) {
        const {from,to,source,kind} = range;
        payload.history_window = {from,to,source,kind};
      }
    } else {
      const range = window.NmsAnalytics?.range(payload.page);
      if (range) payload.history_window = range;
    }
    const selection = pageSelection(payload.page);
    if (selection) payload.selected = selection;
    if (sampleRef) payload.sample_ref = sampleRef;
    if (actionRef) payload.action_ref = actionRef;
    if (pageRef) payload.page_ref = pageRef;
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
    question.value = '';
    const work = startProgress();
    try {
      const originPage = location.hash;
      const data = await request('ask', chatPayload(config,text), work);
      if (!data?.answer) throw new Error('助手没有返回结论，请稍后重试。');
      const destination = answer(data, work.trace());
      history.push({role:'user',content:text},{role:'assistant',content:data.answer.slice(0,3000)});
      if (history.length > 8) history.splice(0,2);
      // Local operations and menu navigation do not verify the model key.
      if (!['站内操作','站内导航'].includes(data.model)) connection('已连接 · ' + currentModel(), 'connected');
      status();
      if (destination && dialog.open && location.hash === originPage && explicitVisit(text)) visit(destination);
    } catch (error) {
      user.remove();
      question.value = text;
      status(error.message,!work.stopped);
    } finally {
      work.dispose();
      el('welcome').hidden = !!messages.children.length;
      lock(false);
    }
  });
})();
