/* 设置 / API 页逻辑（单用户本地版）：云端配置保存/测试 + 正则/locate 模式切换 */
(() => {
  "use strict";

  const { $, toast, api } = window.RVN || {};
  if (!$ || !api) return;

  const cloudForm = $("#cloudForm");
  const cloudBaseUrl = $("#cloudBaseUrl");
  const cloudApiKey = $("#cloudApiKey");
  const cloudModel = $("#cloudModel");
  const cloudModels = $("#cloudModels");
  const cloudSaveBtn = $("#cloudSaveBtn");
  const cloudTestBtn = $("#cloudTestBtn");
  const cloudClearBtn = $("#cloudClearBtn");
  const cloudMessage = $("#cloudMessage");
  const cloudStatusBadge = $("#cloudStatusBadge");

  if (cloudForm) {
    cloudForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (cloudSaveBtn) cloudSaveBtn.disabled = true;
      if (cloudMessage) cloudMessage.textContent = "保存中…";
      try {
        const data = await api("/api/cloud-key", {
          method: "POST",
          body: JSON.stringify({
            base_url: (cloudBaseUrl && cloudBaseUrl.value || "").trim(),
            api_key: (cloudApiKey && cloudApiKey.value || "").trim(),
            model: (cloudModel && cloudModel.value || "").trim(),
            models: (cloudModels && cloudModels.value || "").trim(),
          }),
        });
        if (cloudApiKey) cloudApiKey.value = "";
        if (cloudStatusBadge) {
          cloudStatusBadge.textContent = "已配置（" + (data.masked || "••••") + "）";
        }
        if (cloudMessage) cloudMessage.textContent = "已保存到 config.local.json 并生效。";
        toast("云端配置已保存");
      } catch (error) {
        if (cloudMessage) cloudMessage.textContent = error.message;
        toast(error.message, true);
      } finally {
        if (cloudSaveBtn) cloudSaveBtn.disabled = false;
      }
    });
  }

  if (cloudTestBtn) {
    cloudTestBtn.addEventListener("click", async () => {
      cloudTestBtn.disabled = true;
      if (cloudMessage) cloudMessage.textContent = "正在测试连接…";
      try {
        const data = await api("/api/cloud-key/test", {
          method: "POST",
          body: JSON.stringify({
            base_url: (cloudBaseUrl && cloudBaseUrl.value || "").trim(),
            api_key: (cloudApiKey && cloudApiKey.value || "").trim(),
            models: (cloudModels && cloudModels.value || "").trim(),
          }),
        });
        const list = (data.models || []).slice(0, 8).join("、");
        const extra = (data.models || []).length > 8
          ? " 等共 " + data.models.length + " 个模型"
          : "";
        const warn = data.warning ? "（" + data.warning + "）" : "";
        if (cloudMessage) {
          cloudMessage.textContent = "连接成功：" + (list || "可用") + extra + warn;
        }
        toast("云端连接测试成功");
      } catch (error) {
        if (cloudMessage) cloudMessage.textContent = error.message;
        toast(error.message, true);
      } finally {
        cloudTestBtn.disabled = false;
      }
    });
  }

  if (cloudClearBtn) {
    cloudClearBtn.addEventListener("click", async () => {
      if (!window.confirm("确定清除已保存的云端 API Key？")) return;
      cloudClearBtn.disabled = true;
      try {
        await api("/api/cloud-key", { method: "DELETE" });
        if (cloudStatusBadge) cloudStatusBadge.textContent = "未配置 API Key";
        if (cloudMessage) cloudMessage.textContent = "已清除 API Key。";
        toast("已清除云端 Key");
      } catch (error) {
        toast(error.message, true);
      } finally {
        cloudClearBtn.disabled = false;
      }
    });
  }

  const locateForm = $("#locateForm");
  const locateEnabled = $("#locateEnabled");
  const locateBaseUrl = $("#locateBaseUrl");
  const locateFallback = $("#locateFallback");
  const locateSaveBtn = $("#locateSaveBtn");
  const locateMessage = $("#locateMessage");
  const locateModeBadge = $("#locateModeBadge");

  if (locateForm) {
    locateForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (locateSaveBtn) locateSaveBtn.disabled = true;
      if (locateMessage) locateMessage.textContent = "保存中…";
      try {
        const enabled = Boolean(locateEnabled && locateEnabled.checked);
        const data = await api("/api/locate-settings", {
          method: "POST",
          body: JSON.stringify({
            enabled,
            base_url: (locateBaseUrl && locateBaseUrl.value || "").trim(),
            fallback_to_regex: Boolean(locateFallback && locateFallback.checked),
          }),
        });
        if (locateModeBadge) {
          locateModeBadge.textContent = data.enabled ? "当前：Locate 模型" : "当前：默认正则切分";
        }
        if (locateMessage) {
          locateMessage.textContent = data.enabled
            ? ("已切换为 Locate 模式 · 探活：" + (data.service_ok ? "在线" : "离线")
               + (data.detail ? "（" + data.detail + "）" : ""))
            : "已切换为默认正则切分模式。";
        }
        toast("正文切分配置已保存");
      } catch (error) {
        if (locateMessage) locateMessage.textContent = error.message;
        toast(error.message, true);
      } finally {
        if (locateSaveBtn) locateSaveBtn.disabled = false;
      }
    });
  }
})();
