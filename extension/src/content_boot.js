// 跨浏览器 MV3 内容脚本入口：在 https://gemini.google.com/* 下按模块加载隔离的 Shadow DOM 控制台

(async () => {
  if (globalThis.__GEMINI_BRIDGE_OVERLAY_BOOTED__) return;
  globalThis.__GEMINI_BRIDGE_OVERLAY_BOOTED__ = true;

  const ext = globalThis.browser ?? globalThis.chrome;
  if (!ext?.runtime?.getURL) return;

  const CHANNEL = "gemini-bridge-v1";

  function sendRuntimeMessage(payload) {
    if (globalThis.browser?.runtime?.sendMessage) {
      return globalThis.browser.runtime.sendMessage(payload);
    }
    return new Promise((resolve, reject) => {
      try {
        globalThis.chrome.runtime.sendMessage(payload, (reply) => {
          const lastErr = globalThis.chrome.runtime.lastError;
          if (lastErr) {
            reject(Object.assign(new Error(lastErr.message || "扩展后台通信失败"), { code: "transport" }));
            return;
          }
          resolve(reply);
        });
      } catch (err) {
        reject(err);
      }
    });
  }

  async function sendOp(op, fields = {}) {
    const reply = await sendRuntimeMessage({ channel: CHANNEL, op, ...fields });
    if (!reply?.ok) {
      throw Object.assign(new Error(reply?.error?.message ?? "本机通信失败"), {
        code: reply?.error?.code ?? "transport",
      });
    }
    return reply.data;
  }

  const SKIP_KEY = "gemini_bridge_skip_web_consent";
  const CONNECTOR_NAME_KEY = "gemini_bridge_connector_name";
  const PAGE_ACTION_KEY = "gemini_bridge_page_action_v1";
  const PAGE_ACTION_RESULT_KEY = "gemini_bridge_page_action_result_v1";
  const DISMISSED_UPDATE_KEY = "gemini_bridge_dismissed_update_v1";

  function storageGetRaw(key, fallback) {
    const area = ext?.storage?.local;
    if (!area) return Promise.resolve(fallback);
    if (globalThis.browser?.storage?.local?.get) {
      return area.get(key).then((res) => (res && Object.prototype.hasOwnProperty.call(res, key) ? res[key] : fallback)).catch(() => fallback);
    }
    return new Promise((resolve) => {
      try {
        area.get([key], (res) => {
          if (globalThis.chrome?.runtime?.lastError) return resolve(fallback);
          resolve(res && Object.prototype.hasOwnProperty.call(res, key) ? res[key] : fallback);
        });
      } catch {
        resolve(fallback);
      }
    });
  }

  function storageSetRaw(key, value) {
    const area = ext?.storage?.local;
    if (!area) return Promise.resolve();
    const payload = { [key]: value };
    if (globalThis.browser?.storage?.local?.set) {
      return area.set(payload).catch(() => {});
    }
    return new Promise((resolve) => {
      try {
        area.set(payload, () => resolve());
      } catch {
        resolve();
      }
    });
  }

  function storageOnChangeRaw(key, listener) {
    const onChanged = ext?.storage?.onChanged;
    if (!onChanged?.addListener) return () => {};
    const handler = (changes, areaName) => {
      if (areaName !== "local" || !Object.prototype.hasOwnProperty.call(changes, key)) return;
      listener(changes[key]?.newValue);
    };
    onChanged.addListener(handler);
    return () => {
      try {
        onChanged.removeListener(handler);
      } catch {}
    };
  }

  const transport = {
    mode: "extension",
    extensionId: ext.runtime.id || "",
    extensionVersion: ext.runtime.getManifest?.()?.version || "",
    browserKind: globalThis.location?.protocol === "https:" && !globalThis.browser ? "chromium" : "firefox",
    iconUrl: ext.runtime.getURL("icons/icon.svg"),
    defaultConnectorName: "Gemini Bridge",
    revealPath: async (path, projectId = null) => {
      if (!navigator.userActivation?.isActive) {
        throw Object.assign(new Error("请点击路径旁的打开位置按钮。"), { code: "invalid_request" });
      }
      return sendOp("path.reveal", { path, projectId });
    },
    addWorkspace: (path, name = "", makeDefault = false) => sendOp("projects.add", { path, name, makeDefault }),
    getDashboard: () => sendOp("dashboard.get"),
    saveProjectPolicy: (projectId, policy, revision) =>
      sendOp("policy.save", { projectId, policy, revision }),
    listApprovals: () => sendOp("approvals.list"),
    decideApproval: (id, decision) => sendOp("approvals.decide", { id, decision }),
    listActivity: (cursor = null) => sendOp("activity.list", { cursor }),
    stopCall: (id) => sendOp("calls.stop", { id }),
    enqueueNote: (text, mode = "note", cid = "*", options = {}) =>
      sendOp("notes.enqueue", {
        text,
        mode,
        cid,
        ...(options?.sessionPath ? { sessionPath: options.sessionPath } : {}),
        ...(options?.scope ? { scope: options.scope } : {}),
        ...(options?.from ? { from: options.from } : {}),
      }),
    cancelNote: (id) => sendOp("notes.cancel", { id }),
    chatTicket: (cid, path, draftToken, lookupOnly = false) =>
      sendOp("session.ticket", { cid, path, lookupOnly, ...(draftToken ? {draftToken} : {}) }),
    setSessionMode: (cid, path, mode) => sendOp("session.mode", { cid, path, mode }),
    checkUpdate: (force = false) => sendOp("update.check", { force: Boolean(force) }),
    getDismissedUpdateVersion: () => storageGetRaw(DISMISSED_UPDATE_KEY, "").then((v) => String(v ?? "").trim()),
    setDismissedUpdateVersion: (value) => storageSetRaw(DISMISSED_UPDATE_KEY, String(value ?? "").trim()),
    openSidebar: () => sendOp("sidebar.open").catch(() => ({ opened: false })),
    getSkipWebConsent: () => storageGetRaw(SKIP_KEY, true).then(Boolean),
    setSkipWebConsent: (value) => storageSetRaw(SKIP_KEY, Boolean(value)),
    onSkipWebConsentChange: (listener) => storageOnChangeRaw(SKIP_KEY, (v) => listener(Boolean(v))),
    getConnectorName: () => storageGetRaw(CONNECTOR_NAME_KEY, "").then((v) => String(v ?? "").trim()),
    setConnectorName: (value) => storageSetRaw(CONNECTOR_NAME_KEY, String(value ?? "").trim()),
    onConnectorNameChange: (listener) => storageOnChangeRaw(CONNECTOR_NAME_KEY, (v) => listener(String(v ?? "").trim())),
  };

  // 纯无界面后台内容脚本：不再往 Gemini 网页注入底部悬浮条，所有 UI 统一在浏览器插件侧栏内操作。
  // 职责：
  // 1. 后台静默自动点击 Gemini Bridge 网页权限确认卡的「始终允许」；
  // 2. 响应插件侧栏发来的「连接当前对话（@Gemini Bridge）」与「填入会话凭证」指令。
  async function startSilentPageBridge() {
    let detectorMod;
    let helperMod = null;
    try {
      detectorMod = await (globalThis.browser?.runtime?.getURL
        ? import(browser.runtime.getURL("consent_detector.js"))
        : import(chrome.runtime.getURL("consent_detector.js")));
    } catch (err) {
      console.error("[Gemini Bridge] 加载确认卡识别模块失败：", err);
      return;
    }

    const loadHelpers = async () => {
      if (helperMod) return helperMod;
      helperMod = await (globalThis.browser?.runtime?.getURL
        ? import(browser.runtime.getURL("bridge_overlay.js"))
        : import(chrome.runtime.getURL("bridge_overlay.js")));
      return helperMod;
    };

    let skipEnabled = await storageGetRaw(SKIP_KEY, true).then(Boolean);
    let connectorName = await storageGetRaw(CONNECTOR_NAME_KEY, "").then((v) => String(v ?? "").trim());
    const handledCardEls = new WeakSet();
    const handledFingerprints = new Map();
    const TICKET_MARKER = /\[Gemini Bridge · session_token=([a-f0-9-]{36})\]/gi;
    let homeDraftKey = null;
    let pendingHomeTicket = null;
    let scanTimer = null;

    const isHomePath = (p) => /^\/(?:u\/\d+\/)?(?:app)?\/?$/.test(p || "/");
    const norm = (s) => String(s ?? "").trim().toLowerCase().replace(/\s+/g, " ");

    const tryBindPendingHomeTicket = () => {
      const pending = pendingHomeTicket;
      const pathname = location.pathname || "/";
      if (!pending || isHomePath(pathname)) return;
      if (
        (pending.expires && Date.now() > pending.expires) ||
        !/^\/(?:u\/\d+\/)?app\/[\w-]+$/.test(pathname) ||
        (pending.path && pending.path !== pathname)
      ) {
        pendingHomeTicket = null;
        return;
      }
      pending.path = pathname;
      pending.expires ??= Date.now() + 30000;
      const first = document.querySelector("user-query, [data-message-author-role='user']");
      if (!first?.textContent?.includes(pending.marker)) return;
      pendingHomeTicket = null;
      transport.chatTicket(pending.cid, pathname, pending.token).catch(() => {});
    };

    const runScan = () => {
      tryBindPendingHomeTicket();
      if (!skipEnabled) return;
      const cards = detectorMod.scanGeminiConsentCards(document, null);
      const allowed = new Set(
        [norm(connectorName), "gemini bridge", "gemini"].filter(Boolean)
      );
      const now = Date.now();
      for (const card of cards) {
        const src = norm(card?.source);
        if (!src || !allowed.has(src)) continue;
        const hostEl = card.hideEl || card.cardEl;
        if (handledCardEls.has(card.cardEl) || (hostEl && handledCardEls.has(hostEl))) continue;
        const lastAt = handledFingerprints.get(card.fingerprint) ?? 0;
        if (now - lastAt < 500) continue;
        const targetBtn = card.buttons?.persistentEl || card.buttons?.unspecifiedEl || card.buttons?.onceEl || null;
        if (targetBtn && targetBtn.isConnected) {
          handledCardEls.add(card.cardEl);
          if (hostEl) handledCardEls.add(hostEl);
          handledFingerprints.set(card.fingerprint, now);
          targetBtn.click();
        }
      }
    };

    const scheduleScan = () => {
      if (scanTimer !== null) return;
      scanTimer = setTimeout(() => {
        scanTimer = null;
        runScan();
      }, 120);
    };

    const observer = new MutationObserver(scheduleScan);
    if (document.body) {
      observer.observe(document.body, { childList: true, subtree: true });
    }
    setInterval(runScan, 1500);

    storageOnChangeRaw(SKIP_KEY, (v) => {
      skipEnabled = Boolean(v);
      if (skipEnabled) {
        handledFingerprints.clear();
        runScan();
      }
    });
    storageOnChangeRaw(CONNECTOR_NAME_KEY, (v) => {
      connectorName = String(v ?? "").trim();
      runScan();
    });

    const fillTicketInCurrentPage = async (helpers, cid, fallbackDraftToken = null) => {
      const editor = helpers.findComposerEditor(document, null);
      if (!editor) throw new Error("未找到 Gemini 聊天输入框，请先切到 Gemini 对话页。");
      let activeCid = cid;
      if (!activeCid) {
        const dash = await transport.getDashboard();
        activeCid = dash?.connections?.[0]?.id || "";
      }
      if (!activeCid) throw new Error("本机尚未检测到可用连接。");
      const pathname = location.pathname || "/";
      let key = pathname;
      let draftToken;
      let reply;
      if (isHomePath(pathname)) {
        homeDraftKey ??= "draft:" + crypto.randomUUID();
        key = homeDraftKey;
        const plain = String(editor.innerText || editor.textContent || "");
        draftToken = plain.matchAll(TICKET_MARKER).next().value?.[1] || fallbackDraftToken || undefined;
      } else {
        reply = await transport.chatTicket(activeCid, key, null, true);
        if (!reply?.sessionToken) {
          const firstTurn = document.querySelector("user-query, [data-message-author-role='user']");
          draftToken = (firstTurn?.textContent || "").matchAll(TICKET_MARKER).next().value?.[1];
        }
      }
      if (!reply?.sessionToken) {
        reply = await transport.chatTicket(activeCid, key, draftToken);
      }
      if (!reply?.sessionToken) throw new Error("未能获取本会话凭证。");
      helpers.fillChatTicketDraft(editor, reply.sessionToken, document);
      if (isHomePath(pathname)) {
        pendingHomeTicket = {
          cid: activeCid,
          token: reply.sessionToken,
          marker: "[Gemini Bridge · session_token=" + reply.sessionToken + "]",
        };
      }
      return reply.sessionToken;
    };

    let lastActionId = "";
    const handlePageAction = async (action) => {
      if (!action || typeof action !== "object" || !action.id || action.id === lastActionId) return;
      if (Date.now() - Number(action.ts || 0) > 15000) return;
      if (document.visibilityState !== "visible") return;
      lastActionId = action.id;
      try {
        const helpers = await loadHelpers();
        if (action.type === "fill_ticket") {
          await fillTicketInCurrentPage(helpers, action.connectionId || "");
          await storageSetRaw(PAGE_ACTION_RESULT_KEY, {
            id: action.id,
            ok: true,
            message: "会话凭证已填入当前聊天框，发送后即可生效",
            ts: Date.now(),
          });
          return;
        }
        if (action.type === "activate_connector") {
          const targetName = String(action.connectorName || connectorName || "Gemini Bridge").trim();
          const res = await helpers.activateGeminiConnector({
            doc: document,
            pillEl: null,
            targetName,
            beforeRestore: action.fillTicket
              ? async ({ stashedDraft }) => {
                  const stashedToken = stashedDraft
                    ? stashedDraft.matchAll(TICKET_MARKER).next().value?.[1]
                    : null;
                  await fillTicketInCurrentPage(helpers, action.connectionId || "", stashedToken).catch(() => {});
                }
              : null,
          });
          if (res?.status === "activated" || res?.status === "already_active") {
            if (res.autoDetected && res.name) {
              connectorName = res.name;
              storageSetRaw(CONNECTOR_NAME_KEY, res.name);
            }
            await storageSetRaw(PAGE_ACTION_RESULT_KEY, {
              id: action.id,
              ok: true,
              message:
                res.status === "already_active"
                  ? `当前对话已挂载「${res.name || targetName}」`
                  : `已在当前对话挂载「${res.name || targetName}」`,
              ts: Date.now(),
            });
          } else {
            await storageSetRaw(PAGE_ACTION_RESULT_KEY, {
              id: action.id,
              ok: false,
              message: res?.message || `未能自动挂载「${targetName}」，请在输入框手动输入 @${targetName}`,
              ts: Date.now(),
            });
          }
        }
      } catch (err) {
        await storageSetRaw(PAGE_ACTION_RESULT_KEY, {
          id: action.id,
          ok: false,
          message: err?.message || "页面操作失败，请确认当前停留在 Gemini 对话页",
          ts: Date.now(),
        });
      }
    };

    storageOnChangeRaw(PAGE_ACTION_KEY, (action) => {
      handlePageAction(action);
    });
    runScan();
  }

  await startSilentPageBridge();
})();
