/** 北棱改文站 · 前端核心
 *
 * 所有页面共用：toast / api / 复制 / 时间工具、移动端菜单、通用复制按钮。
 * 页面脚本从 `window.RVN` 取这些工具；本文件由 base.html 统一加载。
 */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  let toastTimer = null;

  function toast(message, isError = false) {
    const node = $("#toast");
    if (!node) return;
    node.textContent = String(message || "");
    node.classList.toggle("is-error", Boolean(isError));
    node.hidden = false;
    if (toastTimer) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => { node.hidden = true; }, 3600);
  }

  async function api(url, options = {}) {
    const response = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    let data = {};
    try { data = await response.json(); } catch (_error) { /* 非 JSON 响应 */ }
    if (!response.ok) {
      const detail = data && data.error;
      const message = typeof detail === "string"
        ? detail
        : (detail && detail.message) || "请求失败（" + response.status + "）";
      throw new Error(message);
    }
    return data;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制到剪贴板");
      return;
    } catch (_error) { /* 非安全上下文 / 无权限时走兜底 */ }
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    try {
      document.execCommand("copy");
      toast("已复制到剪贴板");
    } catch (_error) {
      toast("复制失败，请手动选择文本", true);
    } finally {
      area.remove();
    }
  }

  function formatTime(epochSeconds) {
    const date = new Date((Number(epochSeconds) || 0) * 1000);
    if (Number.isNaN(date.getTime())) return "—";
    const pad = (value) => String(value).padStart(2, "0");
    return pad(date.getMonth() + 1) + "-" + pad(date.getDate())
      + " " + pad(date.getHours()) + ":" + pad(date.getMinutes());
  }

  function initShell() {
    const sidebar = $("#sidebar");
    if (!sidebar) return;
    const menuButton = $("#mobileMenuBtn");
    const closeButton = $("#mobileClose");
    const overlay = $("#mobileOverlay");
    const canCollapse = () => window.matchMedia("(max-width: 900px)").matches;

    function setOpen(open) {
      sidebar.classList.toggle("is-open", open);
      document.body.classList.toggle("menu-open", open);
      if (menuButton) menuButton.setAttribute("aria-expanded", open ? "true" : "false");
      if (overlay) overlay.hidden = !open;
    }

    if (menuButton) menuButton.addEventListener("click", () => setOpen(true));
    if (closeButton) closeButton.addEventListener("click", () => setOpen(false));
    if (overlay) overlay.addEventListener("click", () => setOpen(false));
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && canCollapse()) setOpen(false);
    });
    for (const link of $$(".side-link", sidebar)) {
      link.addEventListener("click", () => { if (canCollapse()) setOpen(false); });
    }
    window.addEventListener("resize", () => {
      if (!canCollapse()) setOpen(false);
    });
  }

  function initCopyButtons() {
    for (const button of $$("[data-copy]")) {
      button.addEventListener("click", () => copyText(button.dataset.copy || ""));
    }
    // 长文本（如 INSTRUCTION 模板）放在元素里，按钮用 data-copy-target 指过去
    for (const button of $$("[data-copy-target]")) {
      button.addEventListener("click", () => {
        const source = $(button.dataset.copyTarget || "");
        copyText(source ? source.textContent : "");
      });
    }
  }

  window.RVN = Object.freeze({
    $, $$, toast, api, copyText, formatTime,
  });

  initShell();
  initCopyButtons();
})();
