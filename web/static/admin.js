/* 管理后台 · 运行状态面板（独立于 core.js，只在本页加载）
 *
 * 每 10s 拉一次 /api/admin/status，渲染队列 / 节点 / JEV / 正文定位 / 数据库状态。
 */
(() => {
  "use strict";

  const panel = document.querySelector("#adminStatus");
  if (!panel) return;

  const grid = document.querySelector("#adminStatusGrid");
  const note = document.querySelector("#adminStatusNote");
  const updated = document.querySelector("#adminStatusUpdated");

  const api = async (url, options = {}) => {
    const response = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    let data = {};
    try { data = await response.json(); } catch (_error) { /* 非 JSON 响应 */ }
    if (!response.ok) {
      const message = (data && data.error && data.error.message)
        || ("请求失败（" + response.status + "）");
      throw new Error(message);
    }
    return data;
  };

  const fmtUptime = (value) => {
    const seconds = Number(value) || 0;
    if (seconds < 60) return Math.round(seconds) + "s";
    if (seconds < 3600) return Math.round(seconds / 60) + " 分钟";
    if (seconds < 86400) return (seconds / 3600).toFixed(1) + " 小时";
    return (seconds / 86400).toFixed(1) + " 天";
  };

  const card = (label, value, tone) =>
    '<div class="admin-stat' + (tone ? " is-" + tone : "") + '">'
    + "<b>" + value + "</b><span>" + label + "</span></div>";

  function render(data) {
    const queue = data.queue || {};
    const jev = data.jev || {};
    const locate = data.locate || {};
    const embed = data.embed || {};
    const rerank = data.rerank || {};
    const database = data.database || {};
    const nodes = data.nodes || [];
    const models = data.rewrite_models || [];

    const locateLabel = locate.enabled
      ? (locate.ok ? "Locate 正常" : "Locate 异常")
      : "默认正则";
    const locateTone = locate.enabled ? (locate.ok ? "ok" : "bad") : "ok";

    if (grid) {
      const cards = [
        card("运行时长", fmtUptime(data.uptime_s)),
        card("改写槽位", (queue.active || 0) + " / " + (queue.concurrency || "-"),
             queue.active ? "busy" : "ok"),
        card("排队", queue.waiting || 0, queue.waiting ? "busy" : ""),
        card("在线模型", models.join("、") || "无", models.length ? "ok" : "bad"),
        card("JEV 打分", jev.ok ? "正常" : "异常", jev.ok ? "ok" : "bad"),
        card("正文切分", locateLabel, locateTone),
      ];
      if (embed.enabled) {
        cards.push(card("向量嵌入", embed.ok ? (embed.model || "正常") : "异常",
                        embed.ok ? "ok" : "bad"));
      }
      if (rerank.enabled) {
        cards.push(card("语义重排", rerank.ok ? (rerank.model || "正常") : "异常",
                        rerank.ok ? "ok" : "bad"));
      }
      cards.push(
        card("请求日志", (database.request_logs == null ? "-" : database.request_logs) + " 条"),
        card("数据库", database.size_human || "-"),
        card("近 1 小时错误", database.errors_last_hour == null ? "-" : database.errors_last_hour,
             database.errors_last_hour ? "bad" : "ok"),
      );
      grid.innerHTML = cards.join("");
    }

    const nodeText = nodes.length
      ? nodes.map((item) => item.name
          + (item.online ? "（在线 " + item.free + "/" + item.slots + "）" : "（离线）"))
        .join(" · ")
      : "未配置节点";
    if (note) {
      note.textContent = "节点：" + nodeText
        + (jev.detail ? " · JEV：" + jev.detail : "")
        + (locate.detail ? " · 定位：" + locate.detail : "")
        + (embed.enabled && embed.detail ? " · 嵌入：" + embed.detail : "")
        + (rerank.enabled && rerank.detail ? " · 重排：" + rerank.detail : "");
    }
    if (updated) updated.textContent = "更新于 " + new Date().toLocaleTimeString();
  }

  async function refresh() {
    try {
      render(await api("/api/admin/status"));
    } catch (error) {
      if (updated) updated.textContent = "状态获取失败：" + error.message;
    }
  }

  refresh();
  window.setInterval(refresh, 10000);
})();
