/* 管理后台 · 运行状态面板（独立于 core.js，只在本页加载）
 *
 * 每 10s 拉一次 /api/admin/status，渲染队列 / 节点 / JEV / 正文定位 / 数据库 / 备份；
 * 两个按钮：维护模式开关、优雅重启（先 drain 再 SIGTERM 由 systemd 拉起）。
 */
(() => {
  "use strict";

  const panel = document.querySelector("#adminStatus");
  if (!panel) return;

  const grid = document.querySelector("#adminStatusGrid");
  const note = document.querySelector("#adminStatusNote");
  const updated = document.querySelector("#adminStatusUpdated");
  const backupBtn = document.querySelector("#adminBackupBtn");
  const maintenanceBtn = document.querySelector("#adminMaintenanceBtn");
  const restartBtn = document.querySelector("#adminRestartBtn");
  let snapshot = null;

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
    snapshot = data;
    const queue = data.queue || {};
    const jev = data.jev || {};
    const locate = data.locate || {};
    const database = data.database || {};
    const backup = data.backup;
    const draining = Boolean(data.draining && data.draining.draining);
    const nodes = data.nodes || [];
    const models = data.rewrite_models || [];

    const locateLabel = locate.enabled
      ? (locate.ok ? "Locate 正常" : "Locate 异常")
      : "默认正则";
    const locateTone = locate.enabled ? (locate.ok ? "ok" : "bad") : "ok";

    if (grid) {
      grid.innerHTML = [
        card("运行时长", fmtUptime(data.uptime_s)),
        card("改写槽位", (queue.active || 0) + " / " + (queue.concurrency || "-"),
             queue.active ? "busy" : "ok"),
        card("排队", queue.waiting || 0, queue.waiting ? "busy" : ""),
        card("在线模型", models.join("、") || "无", models.length ? "ok" : "bad"),
        card("JEV 打分", jev.ok ? "正常" : "异常", jev.ok ? "ok" : "bad"),
        card("正文切分", locateLabel, locateTone),
        card("请求日志", (database.request_logs == null ? "-" : database.request_logs) + " 条"),
        card("数据库", database.size_human || "-"),
        card("近 1 小时错误", database.errors_last_hour == null ? "-" : database.errors_last_hour,
             database.errors_last_hour ? "bad" : "ok"),
      ].join("");
    }

    const nodeText = nodes.length
      ? nodes.map((item) => item.name
          + (item.online ? "（在线 " + item.free + "/" + item.slots + "）" : "（离线）"))
        .join(" · ")
      : "未配置节点";
    const modeText = draining
      ? "维护中（" + (data.draining.reason || "manual") + "，"
        + Math.round(data.draining.seconds || 0) + "s）"
      : "正常";
    if (note) {
      note.textContent = "节点：" + nodeText + " · 模式：" + modeText
        + (jev.detail ? " · JEV：" + jev.detail : "")
        + (locate.detail ? " · 定位：" + locate.detail : "")
        + (backup && backup.last_error ? " · 备份错误：" + backup.last_error : "");
    }
    if (updated) updated.textContent = "更新于 " + new Date().toLocaleTimeString();
    if (maintenanceBtn) {
      maintenanceBtn.textContent = draining ? "退出维护模式" : "进入维护模式";
      maintenanceBtn.dataset.draining = draining ? "1" : "0";
    }
  }

  async function refresh() {
    try {
      render(await api("/api/admin/status"));
    } catch (error) {
      if (updated) updated.textContent = "状态获取失败：" + error.message;
    }
  }

  if (backupBtn) {
    backupBtn.addEventListener("click", async () => {
      backupBtn.disabled = true;
      if (updated) updated.textContent = "备份中…";
      try {
        const data = await api("/api/admin/backup", { method: "POST", body: "{}" });
        const size = ((data.bytes || 0) / 1024 / 1024).toFixed(1);
        if (updated) {
          updated.textContent = "备份完成：" + size + " MB，用时 " + data.seconds + "s";
        }
        await refresh();
      } catch (error) {
        if (updated) updated.textContent = "备份失败：" + error.message;
      } finally {
        backupBtn.disabled = false;
      }
    });
  }

  if (maintenanceBtn) {
    maintenanceBtn.addEventListener("click", async () => {
      const enable = maintenanceBtn.dataset.draining !== "1";
      maintenanceBtn.disabled = true;
      try {
        await api("/api/admin/maintenance", {
          method: "POST",
          body: JSON.stringify({ enabled: enable }),
        });
        await refresh();
      } catch (error) {
        if (updated) updated.textContent = error.message;
      } finally {
        maintenanceBtn.disabled = false;
      }
    });
  }

  if (restartBtn) {
    restartBtn.addEventListener("click", async () => {
      const ok = window.confirm(
        "确定现在优雅重启站点？\n\n"
        + "会先进入维护模式、等改写队列清空，然后重启进程（约 5–10 秒不可用）。");
      if (!ok) return;
      restartBtn.disabled = true;
      try {
        const data = await api("/api/admin/restart", { method: "POST", body: "{}" });
        if (updated) {
          updated.textContent = "队列已清空（等待 " + data.waited_s + "s），"
            + data.restart_in_s + "s 后重启…";
        }
        if (note) note.textContent = "进程重启后本页会自动恢复；若 30 秒后仍打不开，请到服务器看 systemd 状态。";
      } catch (error) {
        if (updated) updated.textContent = error.message;
        restartBtn.disabled = false;
      }
    });
  }

  refresh();
  window.setInterval(refresh, 10000);
})();
