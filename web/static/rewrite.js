/** 北棱改文站 · 前端改写台
 *
 * 改写台：输入 / SSE 流式渲染 / 历史记录（列表、载入、重命名、删除）。
 * 只在存在 #rewritePage 的页面初始化。
 */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const { toast, api, copyText, formatTime } = window.RVN;

  function initRewritePage(page) {
    const maxChars = Number(page.dataset.maxChars) || 20000;
    const online = page.dataset.rewriteOnline === "1";
    const offlineHint = page.dataset.offlineHint || "";

    const source = $("#sourceInput");
    const charCount = $("#charCount");
    const modelSelect = $("#modelSelect");
    const saveHistory = $("#saveHistory");
    const button = $("#rewriteBtn");
    const status = $("#rewriteStatus");
    const outputScroll = $("#outputScroll");
    const outputEmpty = $("#outputEmpty");
    const reasoningBlock = $("#reasoningBlock");
    const reasoningPanel = $("#reasoningPanel");
    const contentBlock = $("#contentBlock");
    const contentPanel = $("#contentPanel");
    const copyButton = $("#copyOutputBtn");
    const historyList = $("#historyList");
    const historyEmpty = $("#historyEmpty");
    const recordCount = $("#recordCount");

    let streaming = false;
    let currentRecordId = null;
    let historyItems = [];

    if (!source || !button) return;

    function syncButton() {
      const size = source.value.trim().length;
      button.disabled = streaming || !online || size === 0 || source.value.length > maxChars;
      button.textContent = streaming ? "改写中…" : "开始改写";
    }

    function updateCounter() {
      const length = source.value.length;
      charCount.textContent = length.toLocaleString() + " / " + maxChars.toLocaleString();
      charCount.classList.toggle("is-over", length > maxChars);
      syncButton();
    }

    function setStatus(text, tone) {
      status.textContent = text;
      status.classList.toggle("is-active", tone === "active");
      status.classList.toggle("is-error", tone === "error");
    }

    function showReasoning() {
      outputEmpty.hidden = true;
      reasoningBlock.hidden = false;
    }

    function showContent() {
      outputEmpty.hidden = true;
      contentBlock.hidden = false;
    }

    function syncCopyButton() {
      if (copyButton) copyButton.disabled = !online || !contentPanel.textContent.trim();
    }

    function appendReasoning(text) {
      showReasoning();
      reasoningPanel.textContent += text;
    }

    function scrollOutput() {
      outputScroll.scrollTop = outputScroll.scrollHeight;
    }

    function resetOutput() {
      reasoningPanel.textContent = "";
      contentPanel.textContent = "";
      reasoningBlock.hidden = true;
      contentBlock.hidden = true;
      outputEmpty.hidden = false;
      syncCopyButton();
    }

    const STAGE_LABELS = {
      "cloud:start": "云端模型生成中",
      "cloud:done": "云端正文完成，准备改写",
      "cloud:error": "云端模型出错",
      "locate:start": "定位正文中",
      "locate:done": "正文定位完成",
      "jev:start": "JEV 逐句打分中",
      "jev:done": "打分完成",
      "rewrite:start": "改文模型改写中",
      "rewrite:done": "改写完成",
      "rewrite:skip": "检测到前端结构，跳过改写",
    };

    function handleEvent(event) {
      switch (event.kind) {
        case "reasoning":
          appendReasoning(event.text || "");
          scrollOutput();
          if (status.textContent === "待开始") setStatus("生成中", "active");
          break;
        case "content":
          showContent();
          contentPanel.textContent += event.text || "";
          syncCopyButton();
          scrollOutput();
          break;
        case "stage":
          setStatus(STAGE_LABELS[event.text] || event.text || "处理中", "active");
          break;
        case "stats":
          // stats 只作为数据点，done 事件里也带一份
          break;
        case "error":
          setStatus("出错", "error");
          appendReasoning("\n\n〔" + (event.message || "改写失败") + "〕");
          scrollOutput();
          break;
        case "done":
          finishRun(event);
          break;
        default:
          break;
      }
    }

    function finishRun(event) {
      streaming = false;
      syncButton();
      if (event.ok === false) {
        setStatus("出错", "error");
        return;
      }
      setStatus("完成", "");
      if (event.record && event.record.id) {
        currentRecordId = event.record.id;
        loadHistory();
      }
      scrollOutput();
    }

    async function startRewrite() {
      if (streaming) return;
      if (!online) {
        // 模型全离线：按钮本来就是禁用的，Ctrl+Enter 也拦下来，别白跑一次请求
        toast(offlineHint || "改写模型均不在线", true);
        return;
      }
      const text = source.value;
      if (!text.trim()) {
        toast("先贴一段要改的文本", true);
        return;
      }
      if (text.length > maxChars) {
        toast("太长了：单次最多 " + maxChars.toLocaleString() + " 字", true);
        return;
      }
      resetOutput();
      streaming = true;
      syncButton();
      setStatus("连接中…", "active");

      const payload = { text, save: Boolean(saveHistory && saveHistory.checked) };
      if (modelSelect && modelSelect.value) payload.model = modelSelect.value;

      try {
        const response = await fetch("/api/rewrite", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (!response.ok) {
          let message = "请求失败（" + response.status + "）";
          try {
            const data = await response.json();
            const detail = data && data.error;
            message = typeof detail === "string" ? detail : (detail && detail.message) || message;
          } catch (_error) { /* ignore */ }
          throw new Error(message);
        }
        if (!response.body) throw new Error("当前浏览器不支持流式读取");

        const reader = response.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        for (;;) {
          const chunk = await reader.read();
          if (chunk.done) break;
          buffer += decoder.decode(chunk.value, { stream: true });
          let index = buffer.indexOf("\n\n");
          while (index >= 0) {
            const block = buffer.slice(0, index);
            buffer = buffer.slice(index + 2);
            handleSseBlock(block);
            index = buffer.indexOf("\n\n");
          }
        }
        buffer += decoder.decode();
        if (buffer.trim()) handleSseBlock(buffer);
      } catch (error) {
        setStatus("出错", "error");
        appendReasoning("\n\n〔" + error.message + "〕");
        toast(error.message, true);
      } finally {
        streaming = false;
        syncButton();
      }
    }

    function handleSseBlock(block) {
      for (const line of block.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const raw = line.slice(5).trim();
        if (!raw) continue;
        let event;
        try { event = JSON.parse(raw); } catch (_error) { continue; }
        if (event && typeof event === "object") handleEvent(event);
      }
    }

    /* ---- 历史记录 ---- */

    function renderHistory(records) {
      historyItems = records || [];
      historyList.innerHTML = "";
      recordCount.textContent = historyItems.length ? historyItems.length + " 条" : "";
      historyEmpty.classList.toggle("is-visible", historyItems.length === 0);
      for (const record of historyItems) {
        historyList.appendChild(buildHistoryItem(record));
      }
    }

    function buildHistoryItem(record) {
      const item = document.createElement("div");
      item.className = "history-item" + (record.id === currentRecordId ? " is-current" : "");
      item.dataset.recordId = record.id;

      const title = document.createElement("button");
      title.type = "button";
      title.className = "history-title";
      title.textContent = record.title || "未命名记录";
      title.addEventListener("click", () => loadRecord(record.id));
      item.appendChild(title);

      const meta = document.createElement("div");
      meta.className = "history-meta";
      meta.textContent = formatTime(record.created_at) + " · 原文 " + record.input_chars
        + " 字 → 改写 " + record.output_chars + " 字";
      item.appendChild(meta);

      const actions = document.createElement("div");
      actions.className = "history-actions";
      actions.appendChild(makeAction("载入", () => loadRecord(record.id)));
      actions.appendChild(makeAction("重命名", () => renameRecord(record)));
      actions.appendChild(makeAction("删除", () => deleteRecord(record)));
      item.appendChild(actions);
      return item;
    }

    function makeAction(label, handler) {
      const buttonNode = document.createElement("button");
      buttonNode.type = "button";
      buttonNode.className = "btn btn-ghost";
      buttonNode.textContent = label;
      buttonNode.addEventListener("click", handler);
      return buttonNode;
    }

    async function loadHistory() {
      try {
        const data = await api("/api/records");
        renderHistory(data.records || []);
      } catch (error) {
        toast("历史记录加载失败：" + error.message, true);
      }
    }

    async function loadRecord(recordId) {
      try {
        const data = await api("/api/records/" + encodeURIComponent(recordId));
        const record = data.record || {};
        currentRecordId = record.id || recordId;
        source.value = record.input || "";
        updateCounter();
        reasoningPanel.textContent = "";
        reasoningBlock.hidden = true;
        showContent();
        contentPanel.textContent = record.output || "";
        syncCopyButton();
        setStatus("已载入历史记录 · " + formatTime(record.created_at), "");
        if (modelSelect && record.meta && record.meta.model) {
          const option = Array.from(modelSelect.options).find((item) => item.value === record.meta.model);
          if (option) modelSelect.value = record.meta.model;
        }
        renderHistory(historyItems);
        outputScroll.scrollTop = 0;
      } catch (error) {
        toast(error.message, true);
      }
    }

    async function renameRecord(record) {
      const title = window.prompt("重命名这条记录", record.title || "");
      if (title === null) return;
      const clean = title.trim();
      if (!clean) { toast("标题不能为空", true); return; }
      try {
        await api("/api/records/" + encodeURIComponent(record.id) + "/rename", {
          method: "POST",
          body: JSON.stringify({ title: clean }),
        });
        toast("已重命名");
        await loadHistory();
      } catch (error) {
        toast(error.message, true);
      }
    }

    async function deleteRecord(record) {
      if (!window.confirm("删除这条历史记录？正文会从站点删除，无法恢复。")) return;
      try {
        await api("/api/records/" + encodeURIComponent(record.id) + "/delete", {
          method: "POST",
        });
        if (currentRecordId === record.id) {
          currentRecordId = null;
          resetOutput();
          setStatus("待开始", "");
        }
        toast("已删除");
        await loadHistory();
      } catch (error) {
        toast(error.message, true);
      }
    }

    /* ---- 事件绑定 ---- */

    source.addEventListener("input", updateCounter);
    source.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        event.preventDefault();
        startRewrite();
      }
    });
    button.addEventListener("click", startRewrite);
    if (copyButton) {
      copyButton.addEventListener("click", () => {
        const text = contentPanel.textContent.trim();
        if (text) copyText(text);
      });
    }
    updateCounter();
    syncCopyButton();
    if (!online && offlineHint) {
      // 离线：直接在「改写正文」区展示提示（不发请求、不落库）
      showContent();
      contentPanel.textContent = offlineHint;
      syncCopyButton();
    }
    loadHistory();
  }


  const page = $("#rewritePage");
  if (page) initRewritePage(page);
})();
