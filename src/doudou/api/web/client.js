"use strict";

window.DoudouApi = {
  root(baseUrl, basePath) {
    const root = baseUrl.trim().replace(/\/+$/, "") || location.origin;
    return /\/api\/v\d+$/i.test(root) ? root : `${root}${basePath}`;
  },

  headers(token, json = false) {
    const headers = {};
    if (token.trim()) headers.Authorization = `Bearer ${token.trim()}`;
    if (json) headers["Content-Type"] = "application/json";
    return headers;
  },

  async request(root, token, path, options = {}) {
    const response = await fetch(`${root}${path}`, {
      ...options,
      headers: { ...this.headers(token, Boolean(options.body)), ...(options.headers || {}) },
    });
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try {
        const body = await response.json();
        if (body && body.error && body.error.message) message = body.error.message;
      } catch (_) { /* 非 JSON 错误体，保留状态码 */ }
      if (response.status === 401) message = "访问令牌无效或未填写（点右上角「设置」）";
      throw new Error(message);
    }
    return response;
  },
};
