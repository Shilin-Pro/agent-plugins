/**
 * 统一 API 网关 - JavaScript 客户端（浏览器 / Node 通用）
 *
 * 封装：统一信封解包（成功返回 data，失败抛 ApiError）、API Key / Cookie 双鉴权、
 * trace_id 透传、超时与可重投错误重试。零依赖，浏览器与 Node 18+ 都能跑。
 *
 * 浏览器用法：
 *   const api = new GatewayClient({ apiKey: 'dw_analyst_2026_demo' });
 *   const data = await api.chat('上个月各城市订单数');
 *
 * 注意：浏览器里直接写死 API Key 有泄露风险，生产应由后端下发短期票据。
 *       内网演示或桌面套壳（Electron/Tauri）里用 API Key 是可以接受的。
 */
export class ApiError extends Error {
  constructor(code, message, traceId, httpStatus, data) {
    super(`[${code}] ${message}`);
    this.name = 'ApiError';
    this.code = code;
    this.traceId = traceId || '';
    this.httpStatus = httpStatus || 0;
    this.data = data;
  }
}

export class GatewayClient {
  constructor({
    baseUrl = 'http://127.0.0.1:8900',
    apiKey = null,
    timeout = 30000,
    retries = 0,
  } = {}) {
    this.base = baseUrl.replace(/\/$/, '');
    this.apiKey = apiKey;
    this.timeout = timeout;
    this.retries = retries;
    this.lastTraceId = null;
  }

  async request(method, path, { body, params, apiKey = true } = {}) {
    let url = this.base + path;
    if (params) {
      const qs = new URLSearchParams(
        Object.entries(params).filter(([, v]) => v !== undefined && v !== null)
      ).toString();
      if (qs) url += '?' + qs;
    }
    const headers = {
      'Content-Type': 'application/json; charset=utf-8',
      'X-Trace-Id': Math.random().toString(16).slice(2, 18),
    };
    if (apiKey && this.apiKey) headers['X-API-Key'] = this.apiKey;

    let lastErr = null;
    for (let attempt = 0; attempt <= this.retries; attempt++) {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), this.timeout);
      let resp, payload;
      try {
        resp = await fetch(url, {
          method,
          headers,
          body: body === undefined ? undefined : JSON.stringify(body),
          signal: ctrl.signal,
          credentials: 'include',
        });
        payload = await resp.json();
      } catch (e) {
        clearTimeout(timer);
        if (attempt < this.retries) {
          await new Promise(r => setTimeout(r, 300 * (attempt + 1)));
          continue;
        }
        throw new ApiError(50201, 'network error: ' + e.message, '');
      } finally {
        clearTimeout(timer);
      }

      const code = payload.code ?? 50001;
      this.lastTraceId = payload.trace_id;
      if (code === 0) return payload.data;

      const err = new ApiError(code, payload.message || 'error',
                               payload.trace_id, resp.status, payload.data);
      if ([50201, 50401].includes(code) && attempt < this.retries) {
        lastErr = err;
        await new Promise(r => setTimeout(r, 300 * (attempt + 1)));
        continue;
      }
      throw err;
    }
    throw lastErr || new ApiError(50001, 'request failed', '');
  }

  get(path, params, apiKey = true) {
    return this.request('GET', path, { params, apiKey });
  }
  post(path, body, apiKey = true) {
    return this.request('POST', path, { body, apiKey });
  }

  // 平台能力
  health() { return this.get('/api/v1/health', null, false); }
  role() { return this.get('/api/v1/platform/api/role'); }
  chat(text, sessionId) {
    return this.post('/api/v1/platform/api/chat', { text, session_id: sessionId });
  }
  sessions() { return this.get('/api/v1/platform/api/sessions'); }
  audit() { return this.get('/api/v1/platform/api/audit'); }
  kbLookup(q) { return this.get('/api/v1/platform/api/kb/lookup', { q }); }
  statsSummary(days = 30) {
    return this.get('/api/v1/platform/api/stats/summary', { days });
  }

  // 商品流转能力
  pushEvent(event) { return this.post('/api/v1/stock/events', event); }
  stockStats(minutes = 60) { return this.get('/api/v1/stock/stats', { minutes }); }
  stockLatency(minutes = 60) { return this.get('/api/v1/stock/latency', { minutes }); }
  deadletter() { return this.get('/api/v1/stock/deadletter'); }
  stockSummary() { return this.get('/api/v1/stock/stock'); }
  replay(eventId) { return this.post('/api/v1/stock/replay', { event_id: eventId }); }
}

// CommonJS 环境也导出一份
if (typeof module !== 'undefined' && module.exports) {
  module.exports = { GatewayClient, ApiError };
}
