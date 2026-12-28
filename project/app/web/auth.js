// The local gateway keeps the DEV token outside the browser.
(() => {
  const isMutation = method => ['POST', 'PUT', 'DELETE'].includes(method?.toUpperCase());
  // Bound both headers and JSON body reads. Never retry a timed-out mutation:
  // the server may already have accepted it even if its response was lost.
  globalThis.NmsRequest = async (url, options = {}) => {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (options.signal?.aborted) abort();
    else options.signal?.addEventListener('abort', abort, {once:true});
    let timedOut = false;
    // Manual collection waits for the whole round (currently >30s). Give
    // writes 75s, covering the local gateway's 70s upstream deadline.
    const mutation = isMutation(options.method);
    const timeoutMs = mutation ? 75000 : 30000;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
    try {
      const response = await fetch(url, {...options, signal:controller.signal});
      const body = await response.json();
      return {response, body};
    } catch (error) {
      if (timedOut) throw new Error(mutation
        ? '请求超过 75 秒未完成。操作可能已提交，请恢复连接并查看记录后再决定是否重试。'
        : '读取超过 30 秒未完成，请检查连接后点击刷新重试。');
      throw error;
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener('abort', abort);
    }
  };
  const state = {local:false, available:false};
  const ready = (async () => {
    try {
      const {response, body} = await globalThis.NmsRequest('/api/v1/auth/status', {
        headers:{'X-NMS-Local-Auth':'1'}, cache:'no-store',
      });
      state.available = response.headers.get('X-NMS-Local-Gateway') === '1';
      if (response.ok && state.available) {
        state.local = body.status === 'ok' && body.data?.authenticated === true;
      }
    } catch { /* Direct connections retain the manual token input. */ }
    const status = document.getElementById('auth-status');
    if (status) {
      status.className = 'chip ' + (state.local ? 'ok' : state.available ? 'warn' : 'muted');
      status.textContent = state.local ? '本机管理员已连接'
        : state.available ? '本机授权暂不可用' : '手动管理授权';
    }
    for (const id of ['admin-token','detail-token']) {
      const input = document.getElementById(id);
      if (input && state.available) {
        // The loopback gateway authenticates independently of browser autofill.
        input.disabled = true;
        input.value = '';
        input.closest('label').hidden = true;
      }
    }
    const help = document.getElementById('auth-help');
    if (help) help.textContent = state.local
      ? '已使用这台电脑保存的加密凭据自动授权，可以直接执行管理操作。'
      : state.available ? '本机授权暂不可用，请检查 DEV 连接；若令牌已变更，请更新本机加密凭据后重新连接。'
      : '浏览监测数据无需令牌。管理操作需要服务管理员授权，SSH 登录不会自动发放令牌。令牌仅保留在本页。';
    return state.local;
  })();
  globalThis.NmsAuth = {
    ready,
    get local() { return state.local; },
    get available() { return state.available; },
    async prepare(options, path = '') {
      const method = options.method?.toUpperCase() || 'GET';
      const readSettings = method === 'GET' &&
        ['/settings/write-limits','/interfaces/reference-history'].includes(path.split('?')[0]);
      if (!isMutation(method) && !readSettings) return options;
      await ready;
      if (state.available && !state.local) throw new Error('本机授权暂不可用，请检查连接或更新本机加密凭据。');
      if (!state.local) {
        if (Object.entries(options.headers || {}).some(([name,value]) =>
            name.toLowerCase() === 'x-admin-token' && /^\s*sk-/i.test(value))) {
          throw new Error('管理令牌框里填了模型密钥。请改填网页管理令牌，模型密钥只填在网管助手里。');
        }
        return options;
      }
      const headers = {...options.headers};
      for (const key of Object.keys(headers)) {
        if (['x-admin-token','x-nms-actor','x-nms-local-auth'].includes(key.toLowerCase())) delete headers[key];
      }
      headers['X-NMS-Local-Auth'] = '1';
      return {...options, headers};
    },
  };
})();
