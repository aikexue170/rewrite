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

  const CUSTOM_PROMPT_STORAGE_KEY = "rvn.custom_rewrite_v1";

  function initRewritePage(page) {
    const maxChars = Number(page.dataset.maxChars) || 20000;
    const maxInstructionChars = Number(page.dataset.maxInstructionChars) || 4000;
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

    const advancedToggleBtn = $("#advancedToggleBtn");
    const advancedToggleLabel = $("#advancedToggleLabel");
    const advancedModal = $("#advancedModal");
    const advancedCloseBtn = $("#advancedCloseBtn");
    const advancedDoneBtn = $("#advancedDoneBtn");
    const advancedStateBadge = $("#advancedStateBadge");
    const enableCustomPrompt = $("#enableCustomPrompt");
    const enableJevScore = $("#enableJevScore");
    const customPromptInput = $("#customPromptInput");
    const promptCharCount = $("#promptCharCount");
    const resetPromptBtn = $("#resetPromptBtn");

    let jumpBottomBtn = $("#jumpBottomBtn");
    if (!jumpBottomBtn && outputScroll && outputScroll.parentElement) {
      jumpBottomBtn = document.createElement("button");
      jumpBottomBtn.type = "button";
      jumpBottomBtn.id = "jumpBottomBtn";
      jumpBottomBtn.className = "btn btn-ghost btn-sm output-jump-btn";
      jumpBottomBtn.setAttribute("aria-label", "回到底部并继续跟随");
      jumpBottomBtn.textContent = "回到底部 ↓";
      jumpBottomBtn.hidden = true;
      outputScroll.parentElement.appendChild(jumpBottomBtn);
    }

    let streaming = false;
    let hasContentText = false;
    let currentRecordId = null;
    let historyItems = [];

    if (!source || !button) return;

    let instructionBundle = { default: "", models: {} };
    const rawInstNode = $("#defaultInstructionsData");
    if (rawInstNode && rawInstNode.textContent) {
      try {
        const parsed = JSON.parse(rawInstNode.textContent);
        if (parsed && typeof parsed === "object") instructionBundle = parsed;
      } catch (_err) { /* ignore malformed json */ }
    }

    function getDefaultInstruction() {
      const selected = modelSelect ? modelSelect.value : "";
      if (selected && instructionBundle.models && instructionBundle.models[selected]) {
        return String(instructionBundle.models[selected]);
      }
      return String(instructionBundle.default || "");
    }

    function isPromptModified() {
      if (!customPromptInput) return false;
      return customPromptInput.value !== getDefaultInstruction();
    }

    function isJevModified() {
      if (!enableJevScore) return false;
      return !enableJevScore.checked;
    }

    function isCustomActive() {
      if (!enableCustomPrompt || !enableCustomPrompt.checked) return false;
      return isPromptModified() || isJevModified();
    }

    function saveAdvancedDraft() {
      if (!customPromptInput || !enableCustomPrompt || !enableJevScore) return;
      try {
        if (!enableCustomPrompt.checked && !isPromptModified() && !isJevModified()) {
          window.localStorage.removeItem(CUSTOM_PROMPT_STORAGE_KEY);
          return;
        }
        window.localStorage.setItem(CUSTOM_PROMPT_STORAGE_KEY, JSON.stringify({
          enabled: Boolean(enableCustomPrompt.checked),
          useJev: Boolean(enableJevScore.checked),
          prompt: customPromptInput.value,
        }));
      } catch (_err) { /* privacy mode ignore */ }
    }

    function syncAdvancedUI() {
      if (!customPromptInput) return;
      const len = customPromptInput.value.length;
      if (promptCharCount) {
        promptCharCount.textContent = len.toLocaleString() + " / " + maxInstructionChars.toLocaleString();
        promptCharCount.classList.toggle("is-over", len > maxInstructionChars);
      }
      const active = isCustomActive();
      const switchedOn = Boolean(enableCustomPrompt && enableCustomPrompt.checked);
      if (advancedToggleBtn) advancedToggleBtn.classList.toggle("is-active", active);
      if (advancedToggleLabel) advancedToggleLabel.textContent = active ? "高级 · 已自定义" : "高级";
      if (advancedStateBadge) {
        if (active) {
          advancedStateBadge.textContent = "自定义生效中";
        } else if (switchedOn) {
          advancedStateBadge.textContent = "与官方默认一致";
        } else {
          advancedStateBadge.textContent = "官方默认";
        }
        advancedStateBadge.classList.toggle("is-active", active);
      }
    }

    function loadAdvancedDraft() {
      if (!customPromptInput) return;
      const fallbackPrompt = getDefaultInstruction();
      let restored = null;
      try {
        const raw = window.localStorage.getItem(CUSTOM_PROMPT_STORAGE_KEY);
        if (raw) restored = JSON.parse(raw);
      } catch (_err) { restored = null; }

      if (restored && typeof restored === "object" && typeof restored.prompt === "string" && restored.prompt.trim()) {
        customPromptInput.value = restored.prompt;
        if (enableJevScore) enableJevScore.checked = restored.useJev !== false;
        if (enableCustomPrompt) enableCustomPrompt.checked = Boolean(restored.enabled);
      } else {
        customPromptInput.value = fallbackPrompt;
        if (enableJevScore) enableJevScore.checked = true;
        if (enableCustomPrompt) enableCustomPrompt.checked = false;
      }
      syncAdvancedUI();
    }

    function openAdvancedModal() {
      if (!advancedModal) return;
      advancedModal.hidden = false;
      if (advancedToggleBtn) advancedToggleBtn.setAttribute("aria-expanded", "true");
      syncAdvancedUI();
      if (customPromptInput) customPromptInput.focus();
    }

    function closeAdvancedModal() {
      if (!advancedModal || advancedModal.hidden) return;
      advancedModal.hidden = true;
      if (advancedToggleBtn) {
        advancedToggleBtn.setAttribute("aria-expanded", "false");
        advancedToggleBtn.focus();
      }
    }

    function resetAdvancedToDefault() {
      if (!customPromptInput) return;
      customPromptInput.value = getDefaultInstruction();
      if (enableJevScore) enableJevScore.checked = true;
      if (enableCustomPrompt) enableCustomPrompt.checked = false;
      try {
        window.localStorage.removeItem(CUSTOM_PROMPT_STORAGE_KEY);
      } catch (_err) { /* ignore */ }
      syncAdvancedUI();
      toast("已恢复官方默认提示词");
    }

    const STICKY_BOTTOM_PX = 48;

    function createStickyScroller(el, onFollowChange) {
      let autoFollow = true;
      let lastKnownTop = 0;
      let rafId = 0;
      let touchY = null;
      let holdingScrollbar = false;

      function isNearBottom() {
        if (!el) return true;
        return el.scrollHeight - el.clientHeight - el.scrollTop <= STICKY_BOTTOM_PX;
      }

      function setFollowing(next) {
        const val = Boolean(next);
        if (autoFollow === val) return;
        autoFollow = val;
        if (!autoFollow && rafId) {
          window.cancelAnimationFrame(rafId);
          rafId = 0;
        }
        if (typeof onFollowChange === "function") onFollowChange(autoFollow);
      }

      function applyBottom() {
        if (!el) return;
        el.scrollTop = el.scrollHeight;
        lastKnownTop = el.scrollTop;
      }

      if (el) {
        el.addEventListener("wheel", (event) => {
          if (event.deltaY < 0) setFollowing(false);
        }, { passive: true });

        el.addEventListener("touchstart", (event) => {
          if (event.touches && event.touches.length === 1) {
            touchY = event.touches[0].clientY;
          }
        }, { passive: true });
        el.addEventListener("touchmove", (event) => {
          if (touchY === null || !event.touches || event.touches.length !== 1) return;
          const nextY = event.touches[0].clientY;
          const dy = nextY - touchY;
          touchY = nextY;
          if (dy > 3) setFollowing(false);
        }, { passive: true });
        el.addEventListener("touchend", () => { touchY = null; }, { passive: true });
        el.addEventListener("touchcancel", () => { touchY = null; }, { passive: true });

        el.addEventListener("pointerdown", (event) => {
          if (event.target === el && event.offsetX >= el.clientWidth) {
            holdingScrollbar = true;
          }
        });
        const clearHold = () => {
          if (!holdingScrollbar) return;
          holdingScrollbar = false;
          setFollowing(isNearBottom());
        };
        window.addEventListener("pointerup", clearHold, { passive: true });
        window.addEventListener("pointercancel", clearHold, { passive: true });

        el.addEventListener("scroll", () => {
          const currentTop = el.scrollTop;
          if (currentTop < lastKnownTop - 2) {
            lastKnownTop = currentTop;
            setFollowing(false);
            return;
          }
          lastKnownTop = currentTop;
          if (holdingScrollbar) {
            setFollowing(isNearBottom());
          } else if (!autoFollow && isNearBottom()) {
            setFollowing(true);
          }
        }, { passive: true });
      }

      return {
        isFollowing() {
          return autoFollow;
        },
        pause() {
          setFollowing(false);
        },
        follow() {
          if (!el || !autoFollow || holdingScrollbar) return;
          if (rafId) return;
          rafId = window.requestAnimationFrame(() => {
            rafId = 0;
            if (!autoFollow || holdingScrollbar) return;
            applyBottom();
          });
        },
        scrollToBottom() {
          if (rafId) {
            window.cancelAnimationFrame(rafId);
            rafId = 0;
          }
          setFollowing(true);
          applyBottom();
          if (typeof onFollowChange === "function") onFollowChange(true);
        },
        reset(follow = true) {
          if (rafId) {
            window.cancelAnimationFrame(rafId);
            rafId = 0;
          }
          lastKnownTop = el ? el.scrollTop : 0;
          autoFollow = Boolean(follow);
          if (typeof onFollowChange === "function") onFollowChange(autoFollow);
        },
      };
    }

    let outputScroller = null;
    let reasoningScroller = null;

    function syncJumpButton() {
      if (!jumpBottomBtn || !outputScroll || !outputScroller) return;
      const canScroll = outputScroll.scrollHeight > outputScroll.clientHeight + STICKY_BOTTOM_PX;
      jumpBottomBtn.hidden = !(streaming && !outputScroller.isFollowing() && canScroll);
    }

    outputScroller = createStickyScroller(outputScroll, () => {
      syncJumpButton();
    });
    reasoningScroller = createStickyScroller(reasoningPanel, (following) => {
      if (!following) outputScroller.pause();
    });

    if (jumpBottomBtn) {
      jumpBottomBtn.addEventListener("click", () => {
        if (contentBlock && contentBlock.hidden) {
          reasoningScroller.scrollToBottom();
        }
        outputScroller.scrollToBottom();
        syncJumpButton();
      });
    }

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

    function appendText(el, text) {
      if (!el || !text) return;
      el.appendChild(document.createTextNode(text));
    }

    function syncCopyButton() {
      if (copyButton) copyButton.disabled = !online || !hasContentText;
    }

    function appendReasoning(text) {
      showReasoning();
      appendText(reasoningPanel, text);
    }

    function appendContent(text) {
      showContent();
      appendText(contentPanel, text);
      if (!hasContentText && text && text.trim()) {
        hasContentText = true;
        syncCopyButton();
      }
    }

    function followOutput(includeReasoning = false) {
      if (includeReasoning) reasoningScroller.follow();
      outputScroller.follow();
      syncJumpButton();
    }

    function resetOutput() {
      reasoningPanel.textContent = "";
      contentPanel.textContent = "";
      hasContentText = false;
      reasoningBlock.hidden = true;
      contentBlock.hidden = true;
      outputEmpty.hidden = false;
      if (outputScroll) outputScroll.scrollTop = 0;
      if (reasoningPanel) reasoningPanel.scrollTop = 0;
      reasoningScroller.reset(true);
      outputScroller.reset(true);
      syncCopyButton();
      syncJumpButton();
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
          followOutput(true);
          if (status.textContent === "待开始") setStatus("生成中", "active");
          break;
        case "content":
          appendContent(event.text || "");
          followOutput(false);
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
          followOutput(true);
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
        syncJumpButton();
        return;
      }
      setStatus("完成", "");
      if (event.record && event.record.id) {
        currentRecordId = event.record.id;
        loadHistory();
      }
      followOutput(false);
      syncJumpButton();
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
      const payload = { text, save: Boolean(saveHistory && saveHistory.checked) };
      if (modelSelect && modelSelect.value) payload.model = modelSelect.value;
      if (enableCustomPrompt && enableCustomPrompt.checked && customPromptInput) {
        const customInst = customPromptInput.value;
        if (!customInst.trim()) {
          toast("自定义提示词不能为空，请填写或点击「复原默认」", true);
          openAdvancedModal();
          return;
        }
        if (customInst.length > maxInstructionChars) {
          toast("自定义提示词太长了：最多 " + maxInstructionChars.toLocaleString() + " 字", true);
          openAdvancedModal();
          return;
        }
        if (isPromptModified()) {
          payload.instruction = customInst;
        }
        if (isJevModified()) {
          payload.use_jev = false;
        }
      }

      resetOutput();
      streaming = true;
      syncButton();
      setStatus("连接中…", "active");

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
        syncJumpButton();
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
        hasContentText = Boolean((record.output || "").trim());
        syncCopyButton();
        setStatus("已载入历史记录 · " + formatTime(record.created_at), "");
        if (modelSelect && record.meta && record.meta.model) {
          const option = Array.from(modelSelect.options).find((item) => item.value === record.meta.model);
          if (option) modelSelect.value = record.meta.model;
        }
        renderHistory(historyItems);
        outputScroll.scrollTop = 0;
        outputScroller.reset(false);
        syncJumpButton();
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

    if (advancedToggleBtn) {
      advancedToggleBtn.addEventListener("click", () => {
        if (advancedModal && !advancedModal.hidden) closeAdvancedModal();
        else openAdvancedModal();
      });
    }
    if (advancedCloseBtn) advancedCloseBtn.addEventListener("click", closeAdvancedModal);
    if (advancedDoneBtn) advancedDoneBtn.addEventListener("click", closeAdvancedModal);
    if (advancedModal) {
      advancedModal.addEventListener("click", (event) => {
        if (event.target === advancedModal) closeAdvancedModal();
      });
    }
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && advancedModal && !advancedModal.hidden) {
        event.preventDefault();
        closeAdvancedModal();
      }
    });
    if (customPromptInput) {
      customPromptInput.addEventListener("input", () => {
        if (enableCustomPrompt && isPromptModified()) {
          enableCustomPrompt.checked = true;
        }
        syncAdvancedUI();
        saveAdvancedDraft();
      });
      customPromptInput.addEventListener("keydown", (event) => {
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
          event.preventDefault();
          closeAdvancedModal();
          startRewrite();
        }
      });
    }
    if (enableCustomPrompt) {
      enableCustomPrompt.addEventListener("change", () => {
        syncAdvancedUI();
        saveAdvancedDraft();
      });
    }
    if (enableJevScore) {
      enableJevScore.addEventListener("change", () => {
        if (enableCustomPrompt && isJevModified()) {
          enableCustomPrompt.checked = true;
        }
        syncAdvancedUI();
        saveAdvancedDraft();
      });
    }
    if (resetPromptBtn) {
      resetPromptBtn.addEventListener("click", resetAdvancedToDefault);
    }
    if (modelSelect) {
      let prevModelDefault = getDefaultInstruction();
      modelSelect.addEventListener("change", () => {
        const nextDefault = getDefaultInstruction();
        if (customPromptInput && (!enableCustomPrompt || !enableCustomPrompt.checked)
            && customPromptInput.value === prevModelDefault) {
          customPromptInput.value = nextDefault;
        }
        prevModelDefault = nextDefault;
        syncAdvancedUI();
      });
    }
    loadAdvancedDraft();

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
      hasContentText = Boolean(offlineHint.trim());
      syncCopyButton();
    }
    loadHistory();
  }


  const page = $("#rewritePage");
  if (page) initRewritePage(page);
})();
