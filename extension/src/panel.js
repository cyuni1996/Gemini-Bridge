// Gemini Bridge 侧栏主控逻辑（Firefox sidebar_action 与 Chrome/Edge sidePanel 通用）

import {
  IS_DESKTOP,
  IS_LIVE,
  approveLink,
  cancelNote,
  copyDesktopText,
  decideApproval,
  enqueueNote,
  getDashboard,
  getDesktopInfo,
  getPreviewScenario,
  getPreviewScenarios,
  listActivity,
  listApprovals,
  openSkillFolder,
  pickFolderAndAdd,
  restartDesktopService,
  restartLocalService,
  rotateSecretUrl,
  saveProjectPolicy,
  setAlwaysOnTop,
  setPreviewScenario,
  startDesktopService,
  startLocalService,
  stopCall,
  stopDesktopService,
  stopLocalService,
} from "./client.js";
import {
  formatRemaining,
  renderActivityPanel,
  renderApprovalsPanel,
  renderOverviewPanel,
  renderStatusDock,
} from "./renderers.js";

const $ = (id) => document.getElementById(id);

const TABS = ["overview", "approvals", "activity"];
const THEME_CYCLE = ["auto", "light", "dark"];
const THEME_LABELS = { auto: "自动", light: "浅色", dark: "深色" };

const state = {
  activeTab: "overview",
  theme: "auto",
  loading: false,
  transportError: null,
  transportCode: null,
  dashboard: null,

  approvals: [],
  approvalsUnsupported: false,
  approvalsError: null,
  approvalFilter: "pending",
  decidingIds: new Set(),
  allowChoiceById: new Map(),
  allowMenuItemId: null,

  activities: [],
  activityNextCursor: null,
  activityUnsupported: false,
  activityError: null,
  loadingMoreActivity: false,
  expandedActivityIds: new Set(),

  selectedConnectionId: "",
  selectedProjectId: "",
  overviewEditingProjectId: null,
  skipWebConsent: true,
  pageActionBusy: false,
  serviceActionBusy: false,
  serviceActionLabel: "",
  serviceOptions: {
    mode: "tunnel",
    authMode: "secret-url",
    origin: "",
    tunnelToken: "",
    port: "",
  },
  moreSettingsOpen: false,
  riskConfirm: null,
  policyDraft: null,
  policyBaseline: null,
  policyRevision: 0,
  policyDirty: false,
  policySaveState: "idle",
  policySaveMessage: "",
  policySaveCode: null,

  noteDraft: "",
  noteMode: "note",
  noteCid: "*",
  noteSubmitting: false,
  cancellingNoteIds: new Set(),

  desktopInfo: null,
  alwaysOnTop: false,
  desktopBarCollapsed: false,
  desktopFormInitialized: false,
  desktopFormDirty: false,
  desktopForm: {
    mode: "tunnel",
    authMode: "oauth",
    origin: "",
    tunnelToken: "",
    port: "",
  },
  desktopServiceBusy: false,
};

let pollTimer = null;
let liveSyncTimer = null;
let countdownTimer = null;
let toastTimer = null;

function showToast(message, tone = "info") {
  const toast = $("toast");
  toast.textContent = message;
  toast.dataset.tone = tone;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 3200);
}

function applyTheme(theme) {
  state.theme = theme;
  if (theme === "auto") {
    document.documentElement.removeAttribute("data-theme");
  } else {
    document.documentElement.setAttribute("data-theme", theme);
  }
  const label = THEME_LABELS[theme] ?? "自动";
  const btn = $("theme-toggle");
  if (btn) {
    btn.title = `切换深浅色主题（当前：${label}）`;
    btn.setAttribute("aria-label", `切换深浅色主题，当前${label}`);
  }
  const icon = $("theme-icon");
  if (icon) {
    icon.replaceChildren();
    const ns = "http://www.w3.org/2000/svg";
    const add = (tag, attrs) => {
      const node = document.createElementNS(ns, tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
      icon.append(node);
    };
    if (theme === "dark") {
      add("path", { d: "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z" });
    } else if (theme === "light") {
      add("circle", { cx: "12", cy: "12", r: "4" });
      add("path", {
        d: "M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41",
      });
    } else {
      add("circle", { cx: "12", cy: "12", r: "8" });
      add("path", { d: "M12 4a8 8 0 0 1 0 16Z", fill: "currentColor", stroke: "none" });
    }
  }
  try {
    localStorage.setItem("gemini_bridge_theme", theme);
  } catch {}
}

function sanitizeCommandPrefixes(list) {
  if (!Array.isArray(list)) return [];
  const seen = new Set();
  const out = [];
  for (const item of list) {
    if (typeof item !== "string") continue;
    const cleaned = item.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    out.push(cleaned);
  }
  return out;
}

function supportsCommandPolicy(dash, raw = null) {
  return Boolean(
    dash?.capabilities?.command ||
      (raw && typeof raw === "object" && Object.prototype.hasOwnProperty.call(raw, "command"))
  );
}

function defaultPolicy(connectionId, project, installedPlugins = [], withCommand = false) {
  const tasks = {};
  for (const name of project?.tasks ?? []) {
    tasks[name] = "deny";
  }
  const plugins = {};
  for (const pl of installedPlugins) {
    if (pl?.permissionKey) plugins[pl.permissionKey] = "deny";
  }
  const base = {
    connectionId,
    read: "deny",
    write: "deny",
    delete: "deny",
    push: "deny",
    power: "deny",
    tasks,
    plugins,
  };
  if (withCommand) {
    base.command = "deny";
    base.commandAllowPrefixes = [];
  }
  return base;
}

function normalizePolicy(raw, connectionId, project, installedPlugins = [], withCommand = false) {
  const includeCommand = withCommand || Boolean(raw && Object.prototype.hasOwnProperty.call(raw, "command"));
  const base = defaultPolicy(connectionId, project, installedPlugins, includeCommand);
  if (!raw) return base;
  const pick = (v) => (v === "allow" || v === "ask" || v === "deny" ? v : "deny");
  const allowedTasks = new Set(project?.tasks ?? []);
  const tasks = { ...base.tasks };
  if (raw.tasks && typeof raw.tasks === "object") {
    for (const [k, v] of Object.entries(raw.tasks)) {
      if (allowedTasks.has(k)) tasks[k] = pick(v);
    }
  }
  const allowedPlugins = new Set(installedPlugins.map((pl) => pl?.permissionKey).filter(Boolean));
  const plugins = { ...base.plugins };
  if (raw.plugins && typeof raw.plugins === "object") {
    for (const [k, v] of Object.entries(raw.plugins)) {
      if (allowedPlugins.has(k)) plugins[k] = pick(v);
    }
  }
  const normalized = {
    connectionId: raw.connectionId || connectionId,
    read: pick(raw.read),
    write: pick(raw.write),
    delete: pick(raw.delete),
    push: pick(raw.push),
    power: pick(raw.power),
    tasks,
    plugins,
  };
  if (includeCommand) {
    normalized.command = pick(raw.command);
    normalized.commandAllowPrefixes = sanitizeCommandPrefixes(raw.commandAllowPrefixes);
  }
  return normalized;
}

function syncPolicySelection(forceResetDraft = false) {
  const dash = state.dashboard;
  if (!dash) return;
  const installedPlugins = Array.isArray(dash.plugins) ? dash.plugins : [];

  if (dash.connections.length === 0) {
    state.selectedConnectionId = dash.enforcement === "active" ? "" : "preview";
  } else if (!dash.connections.some((c) => c.id === state.selectedConnectionId)) {
    state.selectedConnectionId = dash.connections[0].id;
  }

  if (dash.projects.length === 0) {
    state.selectedProjectId = "";
    state.policyDraft = null;
    state.policyBaseline = null;
    state.policyRevision = 0;
    state.policyDirty = false;
    return;
  }

  if (!dash.projects.some((p) => p.id === state.selectedProjectId)) {
    const defProj = dash.projects.find((p) => p.isDefault) ?? dash.projects[0];
    state.selectedProjectId = defProj.id;
  }

  const project = dash.projects.find((p) => p.id === state.selectedProjectId);
  const matched = dash.policies.find(
    (entry) =>
      entry.projectId === state.selectedProjectId &&
      entry.policy?.connectionId === state.selectedConnectionId
  );

  const withCommand = supportsCommandPolicy(dash, matched?.policy);
  const serverPolicy = normalizePolicy(matched?.policy, state.selectedConnectionId, project, installedPlugins, withCommand);
  const serverRevision = matched?.revision ?? 0;

  if (forceResetDraft || !state.policyDirty || !state.policyDraft) {
    state.policyBaseline = JSON.stringify(serverPolicy);
    state.policyDraft = JSON.parse(state.policyBaseline);
    state.policyRevision = serverRevision;
    state.policyDirty = false;
    if (state.policySaveState === "error") {
      state.policySaveState = "idle";
      state.policySaveMessage = "";
      state.policySaveCode = null;
    }
  }
}

function updateDirtyFlag() {
  state.policyDirty = JSON.stringify(state.policyDraft) !== state.policyBaseline;
}

function updateHeaderAndBanners() {
  const pill = $("service-pill");
  const label = $("service-label");
  const banner = $("global-banner");
  const callout = $("pending-callout");
  const badge = $("badge-approvals");

  if (state.transportError) {
    pill.dataset.state = "error";
    label.textContent = "未连接";
    banner.hidden = true;
    callout.hidden = true;
    badge.hidden = true;
    return;
  }

  if (!state.dashboard) {
    pill.dataset.state = "loading";
    label.textContent = "检测中";
    banner.hidden = true;
    callout.hidden = true;
    badge.hidden = true;
    return;
  }

  const ready = state.dashboard.service?.state === "ready";
  pill.dataset.state = ready ? "ready" : "offline";
  label.textContent = ready ? "在线" : "离线";

  if (!ready) {
    banner.hidden = true;
  } else if (state.dashboard.enforcement === "not_installed") {
    banner.dataset.tone = "warn";
    banner.textContent = "本机权限拦截尚未接入，当前仅只读展示。";
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }

  const livePending = state.approvalsUnsupported
    ? state.dashboard.pendingCount
    : state.approvals.filter((x) => x.status === "pending").length;
  const liveRunning = state.approvals.filter((x) => x.status === "running").length;

  if (livePending > 0) {
    badge.textContent = String(livePending);
    badge.hidden = false;
  } else {
    badge.hidden = true;
  }

  if (livePending > 0 && state.activeTab !== "approvals") {
    $("pending-callout-text").textContent = `有 ${livePending} 项操作正在等待本机确认`;
    callout.hidden = false;
  } else if (liveRunning > 0 && state.activeTab !== "approvals") {
    $("pending-callout-text").textContent = `有 ${liveRunning} 项已放行操作正在执行中`;
    callout.hidden = false;
  } else {
    callout.hidden = true;
  }
}

function setActiveTab(tabName, moveFocus = false) {
  if (!TABS.includes(tabName)) return;
  const prevTab = state.activeTab;
  state.activeTab = tabName;
  if (prevTab !== tabName) {
    state.overviewEditingProjectId = null;
    state.moreSettingsOpen = false;
    state.riskConfirm = null;
  } else if (tabName === "overview" && state.overviewEditingProjectId) {
    state.overviewEditingProjectId = null;
    state.moreSettingsOpen = false;
    state.riskConfirm = null;
  }
  for (const name of TABS) {
    const btn = $(`tab-${name}`);
    const panel = $(`panel-${name}`);
    const active = name === tabName;
    if (btn) {
      btn.setAttribute("aria-selected", String(active));
      btn.tabIndex = active ? 0 : -1;
      if (active && moveFocus) btn.focus();
    }
    if (panel) panel.hidden = !active;
  }
  if (tabName === "overview") {
    renderOverviewPanel($("panel-overview"), state, handlers);
  }
  updateHeaderAndBanners();
}

function ensureRunningPoll() {
  const hasRunning = state.approvals.some((item) => item.status === "running");
  if (hasRunning && !pollTimer) {
    pollTimer = setInterval(async () => {
      try {
        const [appRes, actRes, dash] = await Promise.all([
          listApprovals(),
          listActivity(null),
          getDashboard(),
        ]);
        state.dashboard = dash;
        state.approvals = appRes.items;
        state.approvalsUnsupported = Boolean(appRes.unsupported);
        state.activities = actRes.items;
        state.activityNextCursor = actRes.nextCursor;
        state.activityUnsupported = Boolean(actRes.unsupported);
        syncPolicySelection(false);
        renderAll();
        if (!state.approvals.some((item) => item.status === "running")) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
      } catch {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }, 1200);
  } else if (!hasRunning && pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function startCountdownTicker() {
  if (countdownTimer) return;
  countdownTimer = setInterval(() => {
    const nodes = document.querySelectorAll("[data-countdown-for]");
    for (const node of nodes) {
      const expiresAt = node.getAttribute("data-expires-at");
      if (expiresAt) node.textContent = formatRemaining(expiresAt);
    }
  }, 1000);
}

const handlers = {
  onFilterApprovals(filter) {
    state.approvalFilter = filter;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  onToggleAllowMenu(id) {
    state.allowMenuItemId = state.allowMenuItemId === id ? null : id;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  onPickAllowOption(id, decision) {
    state.allowChoiceById.set(id, decision);
    state.allowMenuItemId = null;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  async onDecideApproval(id, decision) {
    if (state.decidingIds.has(id)) return;
    state.allowMenuItemId = null;
    state.decidingIds.add(id);
    renderApprovalsPanel($("panel-approvals"), state, handlers);
    try {
      const updated = await decideApproval(id, decision);
      const idx = state.approvals.findIndex((item) => item.id === id);
      if (idx >= 0 && updated) state.approvals[idx] = updated;

      const [dash, appRes, actRes] = await Promise.all([
        getDashboard(),
        listApprovals().catch((err) => ({ items: state.approvals, error: err })),
        listActivity(null).catch((err) => ({ items: state.activities, nextCursor: state.activityNextCursor, error: err })),
      ]);
      state.dashboard = dash;
      if (Array.isArray(appRes.items)) state.approvals = appRes.items;
      state.activities = actRes.items ?? [];
      state.activityNextCursor = actRes.nextCursor ?? null;
      syncPolicySelection(decision === "allow_all" || decision === "allow_similar");
      renderAll();
      ensureRunningPoll();
    } catch (error) {
      if (error?.code === "already_decided" || error?.code === "revision_conflict") {
        showToast(error?.message || "该审批或项目权限已更新，正在刷新最新状态", "error");
        await refreshAll(false);
      } else {
        showToast(error?.message || "提交审批决议失败", "error");
      }
    } finally {
      state.decidingIds.delete(id);
      renderApprovalsPanel($("panel-approvals"), state, handlers);
    }
  },

  onSelectConnection(connectionId) {
    state.selectedConnectionId = connectionId;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    syncPolicySelection(true);
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onSelectProject(projectId) {
    state.selectedProjectId = projectId;
    if (state.overviewEditingProjectId) state.overviewEditingProjectId = projectId;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    syncPolicySelection(true);
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onOpenProjectPermissions(projectId) {
    state.selectedProjectId = projectId;
    state.overviewEditingProjectId = projectId;
    state.moreSettingsOpen = false;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    syncPolicySelection(true);
    if (state.activeTab !== "overview") {
      setActiveTab("overview");
      state.overviewEditingProjectId = projectId;
    }
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onCloseProjectPermissions() {
    state.overviewEditingProjectId = null;
    state.moreSettingsOpen = false;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onToggleSkipWebConsent() {
    state.skipWebConsent = !state.skipWebConsent;
    writeExtStorage("gemini_bridge_skip_web_consent", state.skipWebConsent);
    renderOverviewPanel($("panel-overview"), state, handlers);
    showToast(state.skipWebConsent ? "已开启自动跳过网页权限确认卡" : "已关闭自动跳过网页权限确认卡");
  },

  onActivatePageConnector() {
    dispatchPageAction("activate_connector", {
      connectionId: state.selectedConnectionId || state.dashboard?.connections?.[0]?.id || "",
      fillTicket: Boolean(state.dashboard?.capabilities?.sessionTickets),
    });
  },

  onFillPageTicket() {
    dispatchPageAction("fill_ticket", {
      connectionId: state.selectedConnectionId || state.dashboard?.connections?.[0]?.id || "",
    });
  },

  onUpdateServiceOption(field, value) {
    if (!state.serviceOptions || !(field in state.serviceOptions)) return;
    state.serviceOptions[field] = String(value ?? "");
  },

  async onCopyMcpUrl(url) {
    const text = String(url ?? "").trim();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast("已复制 MCP 网址，可直接粘贴到 Gemini MCP 设置");
    } catch {
      showToast("复制失败，请手动选中上方网址复制", "error");
    }
  },

  async onStartLocalService() {
    if (state.serviceActionBusy) return;
    state.serviceActionBusy = true;
    state.serviceActionLabel = "正在启动本机服务与隧道…";
    renderStatusDock($("status-dock"), state, handlers);
    renderOverviewPanel($("panel-overview"), state, handlers);
    try {
      const res = await startLocalService(state.serviceOptions);
      if (res?.alreadyRunning) {
        showToast("本机服务已在运行中");
        await refreshAll(true);
      } else {
        showToast("正在后台启动隧道，请稍候几秒…");
        await waitForServiceState("ready", 22000);
      }
    } catch (err) {
      showToast(err?.message || "启动本机服务失败", "error");
    } finally {
      state.serviceActionBusy = false;
      state.serviceActionLabel = "";
      renderStatusDock($("status-dock"), state, handlers);
      renderOverviewPanel($("panel-overview"), state, handlers);
    }
  },

  async onStopLocalService() {
    if (state.serviceActionBusy) return;
    state.serviceActionBusy = true;
    state.serviceActionLabel = "正在停止本机服务…";
    renderStatusDock($("status-dock"), state, handlers);
    renderOverviewPanel($("panel-overview"), state, handlers);
    try {
      await stopLocalService();
      showToast("已停止本机服务");
      await waitForServiceState("offline", 6000);
    } catch (err) {
      showToast(err?.message || "停止本机服务失败", "error");
    } finally {
      state.serviceActionBusy = false;
      state.serviceActionLabel = "";
      renderStatusDock($("status-dock"), state, handlers);
      renderOverviewPanel($("panel-overview"), state, handlers);
    }
  },

  async onRestartLocalService() {
    if (state.serviceActionBusy) return;
    state.serviceActionBusy = true;
    state.serviceActionLabel = "正在重启本机服务与隧道…";
    renderStatusDock($("status-dock"), state, handlers);
    renderOverviewPanel($("panel-overview"), state, handlers);
    try {
      await restartLocalService(state.serviceOptions);
      showToast("正在重启服务，新隧道生成后会自动显示");
      await waitForServiceState("ready", 24000);
    } catch (err) {
      showToast(err?.message || "重启本机服务失败", "error");
    } finally {
      state.serviceActionBusy = false;
      state.serviceActionLabel = "";
      renderStatusDock($("status-dock"), state, handlers);
      renderOverviewPanel($("panel-overview"), state, handlers);
    }
  },

  onChangePolicyField(field, value, refocus) {
    if (!state.policyDraft) return;
    state.policyDraft[field] = value;
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderOverviewPanel($("panel-overview"), state, handlers);
    if (refocus) focusCheckedRadio(field);
  },

  onChangeTaskPolicy(taskName, value, refocus) {
    if (!state.policyDraft) return;
    state.policyDraft.tasks = { ...(state.policyDraft.tasks ?? {}), [taskName]: value };
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderOverviewPanel($("panel-overview"), state, handlers);
    if (refocus) focusCheckedRadio(taskName);
  },

  onChangePluginPolicy(permissionKey, value, refocus) {
    if (!state.policyDraft) return;
    state.policyDraft.plugins = { ...(state.policyDraft.plugins ?? {}), [permissionKey]: value };
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderOverviewPanel($("panel-overview"), state, handlers);
    if (refocus) {
      const pl = (state.dashboard?.plugins ?? []).find((x) => x.permissionKey === permissionKey);
      focusCheckedRadio(pl?.name || permissionKey);
    }
  },

  onRemoveCommandPrefix(prefix) {
    if (!state.policyDraft) return;
    state.policyDraft.commandAllowPrefixes = sanitizeCommandPrefixes(
      (state.policyDraft.commandAllowPrefixes ?? []).filter((p) => p !== prefix)
    );
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onToggleMoreSettings() {
    state.moreSettingsOpen = !state.moreSettingsOpen;
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onRequestAutoAll() {
    state.riskConfirm = { checked: false };
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onCancelRiskConfirm() {
    state.riskConfirm = null;
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onToggleRiskChecked(checked) {
    if (!state.riskConfirm) return;
    state.riskConfirm.checked = Boolean(checked);
  },

  async onConfirmAutoAll() {
    if (!state.riskConfirm?.checked) return;
    state.riskConfirm = null;
    const dash = state.dashboard;
    if (!dash || !state.selectedProjectId) return;
    const project = dash.projects.find((p) => p.id === state.selectedProjectId);
    const tasks = {};
    for (const t of project?.tasks ?? []) tasks[t] = "allow";
    const plugins = {};
    for (const pl of dash.plugins ?? []) {
      if (pl?.permissionKey) plugins[pl.permissionKey] = "allow";
    }
    const withCommand = supportsCommandPolicy(dash, state.policyDraft);
    state.policyDraft = {
      connectionId: state.selectedConnectionId,
      read: "allow",
      write: "allow",
      delete: "allow",
      push: "allow",
      power: "allow",
      ...(withCommand ? { command: "allow", commandAllowPrefixes: [] } : {}),
      tasks,
      plugins,
    };
    updateDirtyFlag();
    if (dash.enforcement !== "active") {
      showToast("预览：已切换为完全放开");
      renderOverviewPanel($("panel-overview"), state, handlers);
      return;
    }
    await handlers.onSavePolicy();
  },

  async onApplyApproveMode() {
    const dash = state.dashboard;
    if (!dash || !state.selectedProjectId) return;
    const project = dash.projects.find((p) => p.id === state.selectedProjectId);
    const tasks = {};
    for (const t of project?.tasks ?? []) tasks[t] = "ask";
    const plugins = {};
    for (const pl of dash.plugins ?? []) {
      if (pl?.permissionKey) plugins[pl.permissionKey] = "ask";
    }
    const withCommand = supportsCommandPolicy(dash, state.policyDraft);
    state.policyDraft = {
      connectionId: state.selectedConnectionId,
      read: "allow",
      write: "ask",
      delete: "ask",
      push: "ask",
      power: "ask",
      ...(withCommand ? { command: "ask", commandAllowPrefixes: [] } : {}),
      tasks,
      plugins,
    };
    updateDirtyFlag();
    if (dash.enforcement !== "active") {
      renderOverviewPanel($("panel-overview"), state, handlers);
      return;
    }
    await handlers.onSavePolicy();
  },

  onResetPolicyDraft() {
    if (!state.policyBaseline) return;
    state.policyDraft = JSON.parse(state.policyBaseline);
    state.policyDirty = false;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  async onSavePolicy() {
    if (!state.policyDraft || !state.selectedProjectId) return;
    state.policySaveState = "saving";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    renderOverviewPanel($("panel-overview"), state, handlers);

    try {
      const saved = await saveProjectPolicy(
        state.selectedProjectId,
        state.policyDraft,
        state.policyRevision
      );
      state.policyRevision = saved?.revision ?? state.policyRevision + 1;
      const savedPolicy = saved?.policy ?? state.policyDraft;
      state.policyBaseline = JSON.stringify(savedPolicy);
      state.policyDraft = JSON.parse(state.policyBaseline);
      state.policyDirty = false;
      state.policySaveState = "saved";

      const [dash, appRes, actRes] = await Promise.all([
        getDashboard(),
        listApprovals().catch((err) => ({ items: state.approvals, error: err })),
        listActivity(null).catch((err) => ({ items: state.activities, nextCursor: state.activityNextCursor, error: err })),
      ]);
      state.dashboard = dash;
      state.approvals = appRes.items ?? [];
      state.approvalsError = appRes.error ? (appRes.error.message || "拉取审批失败") : null;
      state.activities = actRes.items ?? [];
      state.activityNextCursor = actRes.nextCursor ?? null;
      state.activityError = actRes.error ? (actRes.error.message || "拉取活动记录失败") : null;
      syncPolicySelection(true);
      state.policySaveState = "saved";
      renderAll();
    } catch (error) {
      state.policySaveState = "error";
      state.policySaveCode = error?.code ?? null;
      if (error?.code === "revision_conflict") {
        state.policySaveMessage = "保存失败：该项目的权限版本已更新，请先重新加载最新配置后再改。";
      } else {
        state.policySaveMessage = `保存失败：${error?.message || "未知错误"}`;
      }
      renderOverviewPanel($("panel-overview"), state, handlers);
      showToast(state.policySaveMessage, "error");
    }
  },

  onToggleActivityLog(id, isOpen) {
    if (isOpen) state.expandedActivityIds.add(id);
    else state.expandedActivityIds.delete(id);
  },

  async onLoadMoreActivity() {
    if (!state.activityNextCursor || state.loadingMoreActivity) return;
    state.loadingMoreActivity = true;
    renderActivityPanel($("panel-activity"), state, handlers);
    try {
      const res = await listActivity(state.activityNextCursor);
      const seen = new Set(state.activities.map((a) => a.id));
      for (const item of res.items) {
        if (!seen.has(item.id)) state.activities.push(item);
      }
      state.activityNextCursor = res.nextCursor;
    } catch (error) {
      showToast(error?.message || "加载更多活动记录失败", "error");
    } finally {
      state.loadingMoreActivity = false;
      renderActivityPanel($("panel-activity"), state, handlers);
    }
  },

  onRefreshAll() {
    refreshAll(true);
  },

  onNoteDraftChange(text) {
    state.noteDraft = text;
  },

  onNoteModeChange(mode) {
    state.noteMode = mode === "steer" ? "steer" : "note";
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  onNoteCidChange(cid) {
    state.noteCid = cid || "*";
  },

  async onEnqueueNote() {
    const text = (state.noteDraft ?? "").trim();
    if (!text || state.noteSubmitting) return;
    state.noteSubmitting = true;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
    try {
      await enqueueNote(text, state.noteMode, state.noteCid || "*");
      state.noteDraft = "";
      showToast(state.noteMode === "steer" ? "已发送转向指令，将在下一步操作前送达" : "已加入补充队列，将随下一次工具结果送达");
      await refreshAll(false, true);
    } catch (error) {
      showToast(error?.message || "发送插话失败", "error");
    } finally {
      state.noteSubmitting = false;
      renderAll();
    }
  },

  async onCancelNote(noteId) {
    if (!noteId || state.cancellingNoteIds.has(noteId)) return;
    state.cancellingNoteIds.add(noteId);
    renderApprovalsPanel($("panel-approvals"), state, handlers);
    try {
      const res = await cancelNote(noteId);
      if (res?.note) {
        showToast("已撤回插话");
      } else {
        showToast("该条插话已送达或已失效");
      }
      await refreshAll(false, true);
    } catch (error) {
      showToast(error?.message || "撤回插话失败", "error");
    } finally {
      state.cancellingNoteIds.delete(noteId);
      renderAll();
    }
  },
};

function focusCheckedRadio(key) {
  const labelMap = {
    read: "读取文件与代码搜索 权限",
    write: "修改文件（补丁 / 写入） 权限",
    delete: "删除文件 权限",
    push: "Git 推送 权限",
    power: "电源控制（关机 / 待机） 权限",
  };
  const aria = labelMap[key] ?? `${key} 权限`;
  const group = document.querySelector(`[role="radiogroup"][aria-label="${CSS.escape(aria)}"]`);
  const checked = group?.querySelector('[role="radio"][aria-checked="true"]');
  checked?.focus();
}

const LIFECYCLE_LABELS = {
  stopped: "已停止",
  starting: "启动中…",
  running: "运行中",
  stopping: "停止中…",
  error: "启动失败",
};

function syncDesktopFormFromInfo(info, force = false) {
  if (!info?.prefs) return;
  if (state.desktopFormInitialized && state.desktopFormDirty && !force) return;
  state.desktopForm = {
    mode: info.prefs.mode === "serve" ? "serve" : "tunnel",
    authMode: info.prefs.authMode === "secret-url" ? "secret-url" : "oauth",
    origin: info.prefs.origin || "",
    tunnelToken: info.prefs.tunnelToken || "",
    port: info.prefs.port ? String(info.prefs.port) : "",
  };
  state.desktopFormInitialized = true;
  state.desktopFormDirty = false;
  const originEl = $("desktop-origin-input");
  const tokenEl = $("desktop-token-input");
  const portEl = $("desktop-port-input");
  if (originEl && document.activeElement !== originEl) originEl.value = state.desktopForm.origin;
  if (tokenEl && document.activeElement !== tokenEl) tokenEl.value = state.desktopForm.tunnelToken;
  if (portEl && document.activeElement !== portEl) portEl.value = state.desktopForm.port;
}

function readDesktopFormConfig() {
  const origin = ($("desktop-origin-input")?.value ?? state.desktopForm.origin ?? "").trim();
  const tunnelToken = ($("desktop-token-input")?.value ?? state.desktopForm.tunnelToken ?? "").trim();
  const portText = ($("desktop-port-input")?.value ?? state.desktopForm.port ?? "").trim();
  const portNum = portText ? Number.parseInt(portText, 10) : null;
  return {
    mode: state.desktopForm.mode,
    authMode: state.desktopForm.authMode,
    origin,
    tunnelToken,
    port: Number.isFinite(portNum) ? portNum : null,
  };
}

function renderDesktopBar() {
  const bar = $("desktop-bar");
  const pinBtn = $("pin-toggle");
  if (!bar) return;
  if (!IS_DESKTOP) {
    bar.hidden = true;
    if (pinBtn) pinBtn.hidden = true;
    return;
  }
  bar.hidden = false;
  if (pinBtn) {
    pinBtn.hidden = false;
    pinBtn.setAttribute("aria-pressed", String(Boolean(state.alwaysOnTop)));
    pinBtn.title = state.alwaysOnTop ? "取消窗口始终置顶" : "开启窗口始终置顶";
  }
  const info = state.desktopInfo;
  const controlsEl = $("desktop-service-controls");
  const lifecycleEl = $("desktop-lifecycle-badge");
  const startBtn = $("desktop-service-start");
  const stopSvcBtn = $("desktop-service-stop");
  const compatCheck = $("desktop-compat-auth");
  const rotateBtn = $("desktop-rotate-secret");
  const compatNote = $("desktop-compat-note");
  const modeTunnelBtn = $("desktop-mode-tunnel");
  const modeServeBtn = $("desktop-mode-serve");
  const endpointEl = $("desktop-endpoint");
  const copyBtn = $("desktop-copy-endpoint");
  const pairForm = $("desktop-pair-form");
  const hintEl = $("desktop-pair-hint");
  const stopBtn = $("desktop-stop-call");
  const skillBtn = $("desktop-open-skill");
  const bodyEl = $("desktop-bar-body");
  const toggleBtn = $("desktop-bar-toggle");
  const toggleLabelEl = $("desktop-bar-toggle-label");
  const summaryEl = $("desktop-collapse-summary");
  const pendingBadgeEl = $("desktop-collapse-pending");
  const quickCopyBtn = $("desktop-quick-copy");

  const lifecycle = info?.lifecycle || (state.dashboard?.service?.state === "ready" ? "running" : "stopped");
  const activeAuth = info?.authMode || state.desktopForm.authMode || "oauth";
  const isRunningOrStarting = lifecycle === "running" || lifecycle === "starting";
  const isCompatSelected = info?.canControlService
    ? state.desktopForm.authMode === "secret-url"
    : activeAuth === "secret-url";

  const collapsed = Boolean(state.desktopBarCollapsed);
  bar.dataset.collapsed = String(collapsed);
  if (bodyEl) {
    bodyEl.hidden = collapsed;
  }
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-expanded", String(!collapsed));
    toggleBtn.title = collapsed ? "展开连接与配对操作栏" : "收起连接与配对操作栏";
  }
  if (toggleLabelEl) {
    toggleLabelEl.textContent = collapsed ? "展开" : "收起";
  }

  if (controlsEl) {
    controlsEl.hidden = !info?.canControlService;
  }
  if (modeTunnelBtn && modeServeBtn) {
    modeTunnelBtn.setAttribute("aria-checked", String(state.desktopForm.mode === "tunnel"));
    modeServeBtn.setAttribute("aria-checked", String(state.desktopForm.mode === "serve"));
  }
  if (compatCheck) {
    compatCheck.checked = state.desktopForm.authMode === "secret-url";
  }
  if (rotateBtn) {
    rotateBtn.hidden = !isCompatSelected && activeAuth !== "secret-url";
    rotateBtn.disabled = state.desktopServiceBusy;
  }
  if (compatNote) {
    compatNote.hidden = !isCompatSelected;
    if (isCompatSelected) {
      compatNote.textContent =
        isRunningOrStarting && activeAuth !== "secret-url"
          ? "已勾选兼容客户端授权（256 位随机私密网址，免配对码），点击上方「应用并重启」后生效。"
          : "已启用 256 位随机私密网址，无需配对码，桌面客户端与网页端均可直接粘贴绑定；请勿外泄该网址，写/删/命令仍需本机审批。";
    }
  }
  const modeTag = info?.mode ? " · " + info.mode : "";
  const lifecycleText = (LIFECYCLE_LABELS[lifecycle] || lifecycle) + (isRunningOrStarting ? modeTag : "");
  if (lifecycleEl) {
    lifecycleEl.dataset.state = lifecycle;
    lifecycleEl.textContent = lifecycleText;
  }
  if (summaryEl) {
    summaryEl.dataset.state = lifecycle;
    summaryEl.textContent = lifecycleText;
  }
  if (startBtn && stopSvcBtn) {
    startBtn.disabled = state.desktopServiceBusy || lifecycle === "starting" || lifecycle === "stopping";
    stopSvcBtn.disabled = state.desktopServiceBusy || lifecycle === "stopping";
    if (lifecycle === "running") {
      startBtn.textContent = state.desktopFormDirty ? "应用并重启" : "重启";
      stopSvcBtn.hidden = false;
    } else if (lifecycle === "starting") {
      startBtn.textContent = "启动中…";
      stopSvcBtn.hidden = false;
    } else {
      startBtn.textContent = "启动 " + state.desktopForm.mode;
      stopSvcBtn.hidden = true;
    }
  }

  const endpoint = info?.mcpEndpoint || (state.dashboard?.service?.origin ? state.dashboard.service.origin + (info?.mcpPath || "/mcp") : "");
  if (endpointEl && copyBtn) {
    if (endpoint && lifecycle === "running") {
      endpointEl.textContent = endpoint;
      endpointEl.title = endpoint;
      copyBtn.disabled = false;
    } else if (info?.startupError && lifecycle === "error") {
      endpointEl.textContent = "启动失败：" + info.startupError;
      endpointEl.title = info.startupError;
      copyBtn.disabled = true;
    } else if (lifecycle === "starting") {
      endpointEl.textContent = state.desktopForm.mode === "tunnel" ? "正在启动本机服务与 HTTPS 隧道…" : "正在启动本机服务…";
      endpointEl.title = "";
      copyBtn.disabled = true;
    } else if (endpoint) {
      endpointEl.textContent = endpoint;
      endpointEl.title = endpoint;
      copyBtn.disabled = false;
    } else {
      endpointEl.textContent = "服务已停止，请选择模式后点击启动";
      endpointEl.title = "";
      copyBtn.disabled = true;
    }
  }
  const hasValidEndpoint = Boolean(
    endpoint && endpoint.startsWith("http") && lifecycle !== "starting" && lifecycle !== "error"
  );
  if (quickCopyBtn) {
    quickCopyBtn.hidden = !collapsed || !hasValidEndpoint;
  }
  if (pairForm) {
    pairForm.hidden = isCompatSelected;
  }
  const pendingLinks = !isCompatSelected && activeAuth === "oauth" ? Number(info?.pendingLinks ?? 0) : 0;
  if (pendingBadgeEl) {
    pendingBadgeEl.hidden = pendingLinks <= 0;
    pendingBadgeEl.textContent = "待配对 " + pendingLinks;
  }
  if (hintEl) {
    if (pendingLinks > 0) {
      hintEl.hidden = false;
      hintEl.textContent = "检测到 " + pendingLinks + " 个待确认配对请求，请从浏览器确认页复制配对码并点击「批准配对」。";
    } else {
      hintEl.hidden = true;
      hintEl.textContent = "";
    }
  }
  if (skillBtn) {
    skillBtn.hidden = !info?.skillDir;
  }
  if (stopBtn) {
    const activeCalls = state.dashboard?.activeCalls ?? [];
    const runningCall = activeCalls.find((c) => c?.id);
    if (runningCall) {
      stopBtn.hidden = false;
      stopBtn.dataset.callId = runningCall.id;
      stopBtn.textContent = "停止运行中命令（" + activeCalls.length + "）";
    } else {
      stopBtn.hidden = true;
      delete stopBtn.dataset.callId;
    }
  }
}

function renderAll() {
  const activeEl = document.activeElement;
  const keepNoteFocus = activeEl?.dataset?.noteInput === "1";
  const selStart = keepNoteFocus ? activeEl.selectionStart : null;
  const selEnd = keepNoteFocus ? activeEl.selectionEnd : null;

  updateHeaderAndBanners();
  renderStatusDock($("status-dock"), state, handlers);
  renderDesktopBar();
  renderApprovalsPanel($("panel-approvals"), state, handlers);
  renderOverviewPanel($("panel-overview"), state, handlers);
  renderActivityPanel($("panel-activity"), state, handlers);

  if (keepNoteFocus) {
    const nextInput = document.querySelector('[data-note-input="1"]');
    if (nextInput && !nextInput.disabled) {
      nextInput.focus();
      if (selStart !== null && selEnd !== null) {
        try {
          nextInput.setSelectionRange(selStart, selEnd);
        } catch {}
      }
    }
  }
}

async function refreshAll(resetDraft = false, silent = false) {
  if (state.loading) return;
  state.loading = true;
  if (!silent) {
    $("refresh-btn").disabled = true;
    $("service-pill").dataset.state = "loading";
    $("service-label").textContent = "正在刷新…";
  }

  try {
    const [dash, deskInfo] = await Promise.all([
      getDashboard(),
      IS_DESKTOP ? getDesktopInfo().catch(() => null) : Promise.resolve(null),
    ]);
    if (deskInfo) {
      state.desktopInfo = deskInfo;
      if (typeof deskInfo.alwaysOnTop === "boolean") state.alwaysOnTop = deskInfo.alwaysOnTop;
      syncDesktopFormFromInfo(deskInfo, false);
    }
    state.dashboard = dash;
    state.transportError = null;
    state.transportCode = null;

    const [appRes, actRes] = await Promise.all([
      listApprovals().catch((err) => ({ items: [], error: err })),
      listActivity(null).catch((err) => ({ items: [], nextCursor: null, error: err })),
    ]);

    state.approvals = appRes.items ?? [];
    state.approvalsUnsupported = Boolean(appRes.unsupported);
    state.approvalsError =
      appRes.error && dash.enforcement === "active"
        ? appRes.error.message || "读取审批列表失败"
        : null;
    const freshActivities = actRes.items ?? [];
    if (silent && state.activities.length > freshActivities.length && state.activeTab === "activity") {
      const seen = new Set(freshActivities.map((a) => a.id));
      state.activities = [...freshActivities, ...state.activities.filter((a) => !seen.has(a.id))];
    } else {
      state.activities = freshActivities;
      state.activityNextCursor = actRes.nextCursor ?? null;
    }
    state.activityUnsupported = Boolean(actRes.unsupported);
    state.activityError =
      actRes.error && dash.enforcement === "active"
        ? actRes.error.message || "读取活动记录失败"
        : null;

    syncPolicySelection(resetDraft);
    ensureRunningPoll();
  } catch (error) {
    state.transportError = error?.message || "无法连接到本机助手";
    state.transportCode = error?.code || "transport";
    state.dashboard = null;
    state.approvals = [];
    state.activities = [];
    state.activityNextCursor = null;
  } finally {
    state.loading = false;
    if (!silent) $("refresh-btn").disabled = false;
    renderAll();
  }
}

function startLiveSync() {
  if (!IS_LIVE || liveSyncTimer) return;
  liveSyncTimer = setInterval(() => {
    if (
      (!IS_DESKTOP && document.hidden) ||
      state.loading ||
      state.decidingIds.size > 0 ||
      state.policySaveState === "saving"
    ) {
      return;
    }
    refreshAll(false, true);
  }, IS_DESKTOP ? 1800 : 3000);
}

async function setupPreviewBar() {
  const bar = $("preview-bar");
  if (IS_LIVE) {
    bar.hidden = true;
    return;
  }
  const scenarios = await getPreviewScenarios();
  const select = $("scenario-select");
  const current = getPreviewScenario();
  for (const sc of scenarios) {
    const opt = document.createElement("option");
    opt.value = sc.id;
    opt.textContent = sc.label;
    if (sc.id === current) opt.selected = true;
    select.append(opt);
  }
  select.addEventListener("change", async () => {
    await setPreviewScenario(select.value);
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    state.expandedActivityIds.clear();
    if (select.value === "denied" || select.value === "expired") {
      state.approvalFilter = "all";
      setActiveTab("approvals");
    } else if (select.value === "pending" || select.value === "with_godot_plugin") {
      state.approvalFilter = "pending";
      setActiveTab("approvals");
    } else if (select.value === "not_installed" || select.value === "conflict") {
      setActiveTab("overview");
    } else if (select.value === "empty" || select.value === "offline" || select.value === "host_missing") {
      setActiveTab("overview");
    }
    await refreshAll(true);
  });
  bar.hidden = false;
}

function setupControls() {
  let savedTheme = "auto";
  try {
    const stored = localStorage.getItem("gemini_bridge_theme");
    if (THEME_CYCLE.includes(stored)) savedTheme = stored;
  } catch {}
  applyTheme(savedTheme);

  $("theme-toggle").addEventListener("click", () => {
    const idx = THEME_CYCLE.indexOf(state.theme);
    const next = THEME_CYCLE[(idx + 1) % THEME_CYCLE.length];
    applyTheme(next);
  });

  $("refresh-btn").addEventListener("click", () => refreshAll(false));
  $("pending-callout").addEventListener("click", () => setActiveTab("approvals", true));

  if (IS_DESKTOP) {
    try {
      state.desktopBarCollapsed = localStorage.getItem("gemini_bridge_desktop_bar_collapsed") === "1";
    } catch {}

    const toggleDesktopBar = () => {
      state.desktopBarCollapsed = !state.desktopBarCollapsed;
      try {
        localStorage.setItem("gemini_bridge_desktop_bar_collapsed", state.desktopBarCollapsed ? "1" : "0");
      } catch {}
      renderDesktopBar();
    };
    $("desktop-bar-toggle")?.addEventListener("click", toggleDesktopBar);
    $("desktop-bar-toggle-label")?.addEventListener("click", toggleDesktopBar);

    let pinBusy = false;
    $("pin-toggle")?.addEventListener("click", async () => {
      if (pinBusy) return;
      pinBusy = true;
      const next = !state.alwaysOnTop;
      try {
        const res = await setAlwaysOnTop(next);
        if (res?.ok !== false) {
          state.alwaysOnTop = Boolean(res?.alwaysOnTop ?? next);
          renderDesktopBar();
          showToast(state.alwaysOnTop ? "已开启窗口置顶" : "已取消窗口置顶");
        } else {
          state.alwaysOnTop = Boolean(res?.alwaysOnTop ?? state.alwaysOnTop);
          renderDesktopBar();
          showToast(res?.error || "切换窗口置顶失败", "error");
        }
      } catch (err) {
        showToast(err?.message || "切换窗口置顶失败", "error");
      } finally {
        pinBusy = false;
      }
    });

    const selectMode = (mode) => {
      state.desktopForm.mode = mode;
      state.desktopFormDirty = true;
      renderDesktopBar();
    };
    $("desktop-mode-tunnel")?.addEventListener("click", () => selectMode("tunnel"));
    $("desktop-mode-serve")?.addEventListener("click", () => selectMode("serve"));

    $("desktop-compat-auth")?.addEventListener("change", (event) => {
      state.desktopForm.authMode = event.target.checked ? "secret-url" : "oauth";
      state.desktopFormDirty = true;
      renderDesktopBar();
    });

    for (const inputId of ["desktop-origin-input", "desktop-token-input", "desktop-port-input"]) {
      $(inputId)?.addEventListener("input", () => {
        state.desktopFormDirty = true;
        renderDesktopBar();
      });
    }

    $("desktop-service-start")?.addEventListener("click", async () => {
      if (state.desktopServiceBusy) return;
      const portText = ($("desktop-port-input")?.value ?? "").trim();
      if (portText) {
        const parsedPort = Number.parseInt(portText, 10);
        if (!Number.isFinite(parsedPort) || parsedPort < 1024 || parsedPort > 65535) {
          showToast("端口必须在 1024–65535 之间", "error");
          return;
        }
      }
      state.desktopServiceBusy = true;
      renderDesktopBar();
      try {
        const cfg = readDesktopFormConfig();
        const isRunning = state.desktopInfo?.lifecycle === "running" || state.desktopInfo?.lifecycle === "starting";
        const res = isRunning ? await restartDesktopService(cfg) : await startDesktopService(cfg);
        if (res?.ok) {
          state.desktopFormDirty = false;
          showToast(isRunning ? "正在按新配置重启服务…" : "正在启动 " + cfg.mode + " 服务…");
          await refreshAll(true);
        } else {
          showToast(res?.error || "启动服务失败", "error");
        }
      } catch (err) {
        showToast(err?.message || "启动服务失败", "error");
      } finally {
        state.desktopServiceBusy = false;
        renderDesktopBar();
      }
    });

    $("desktop-service-stop")?.addEventListener("click", async () => {
      if (state.desktopServiceBusy) return;
      state.desktopServiceBusy = true;
      renderDesktopBar();
      try {
        const res = await stopDesktopService();
        if (res?.ok) {
          showToast("已停止本机服务与隧道");
          await refreshAll(true);
        } else {
          showToast(res?.error || "停止服务失败", "error");
        }
      } catch (err) {
        showToast(err?.message || "停止服务失败", "error");
      } finally {
        state.desktopServiceBusy = false;
        renderDesktopBar();
      }
    });

    $("desktop-rotate-secret")?.addEventListener("click", async () => {
      if (state.desktopServiceBusy) return;
      if (
        typeof globalThis.confirm === "function" &&
        !globalThis.confirm("重置私密密钥后旧 MCP 网址会立即失效，且新连接需要在「总览」页重新配置目录授权。确定继续吗？")
      ) {
        return;
      }
      state.desktopServiceBusy = true;
      renderDesktopBar();
      try {
        const res = await rotateSecretUrl();
        if (res?.ok) {
          showToast(res.message || "已重置私密密钥，旧网址已失效");
          await refreshAll(true);
        } else {
          showToast(res?.error || "重置密钥失败", "error");
        }
      } catch (err) {
        showToast(err?.message || "重置密钥失败", "error");
      } finally {
        state.desktopServiceBusy = false;
        renderDesktopBar();
      }
    });

    const copyEndpointUrl = async () => {
      const endpoint = $("desktop-endpoint")?.textContent?.trim();
      if (!endpoint || !endpoint.startsWith("http")) return;
      const res = await copyDesktopText(endpoint);
      if (res?.ok) {
        showToast("已复制 MCP 网址，可直接粘贴到 Gemini 客户端「连接到 MCP 服务器」");
      } else {
        try {
          await navigator.clipboard.writeText(endpoint);
          showToast("已复制 MCP 网址");
        } catch {
          showToast("复制失败，请手动选中网址复制", "error");
        }
      }
    };
    $("desktop-copy-endpoint")?.addEventListener("click", copyEndpointUrl);
    $("desktop-quick-copy")?.addEventListener("click", (event) => {
      event.stopPropagation();
      copyEndpointUrl();
    });

    $("desktop-pair-form")?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("desktop-pair-input");
      const raw = input?.value?.trim() ?? "";
      if (!raw) {
        showToast("请先粘贴配对码或确认页链接", "error");
        return;
      }
      const btn = $("desktop-pair-submit");
      if (btn) btn.disabled = true;
      try {
        const res = await approveLink(raw);
        if (res?.ok) {
          if (input) input.value = "";
          showToast(res.message || "已批准配对！请回到浏览器点击「继续」完成连接。");
          await refreshAll(true);
        } else {
          showToast(res?.error || "配对码无效或已过期", "error");
        }
      } catch (err) {
        showToast(err?.message || "批准配对失败", "error");
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("desktop-add-folder")?.addEventListener("click", async () => {
      const btn = $("desktop-add-folder");
      if (btn) btn.disabled = true;
      try {
        const res = await pickFolderAndAdd();
        if (res?.cancelled) return;
        if (res?.ok) {
          showToast("已添加本机目录：" + (res.projectId || res.path));
          await refreshAll(true);
          if (res.projectId) {
            handlers.onOpenProjectPermissions(res.projectId);
          } else {
            setActiveTab("overview");
          }
        } else {
          showToast(res?.error || "添加目录失败", "error");
        }
      } catch (err) {
        showToast(err?.message || "添加目录失败", "error");
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("desktop-open-skill")?.addEventListener("click", async () => {
      const res = await openSkillFolder();
      if (!res?.ok) {
        showToast(res?.error || "无法打开 Skill 目录", "error");
      }
    });

    $("desktop-stop-call")?.addEventListener("click", async () => {
      const callId = $("desktop-stop-call")?.dataset?.callId;
      if (!callId) return;
      try {
        await stopCall(callId);
        showToast("已发送停止命令请求");
        await refreshAll(false);
      } catch (err) {
        showToast(err?.message || "停止命令失败", "error");
      }
    });

    globalThis.__geminiBridgeDesktopFocusApprovals = () => {
      state.approvalFilter = "pending";
      setActiveTab("approvals");
      refreshAll(false, true);
    };

    globalThis.__geminiBridgeDesktopSyncPin = (pinned) => {
      state.alwaysOnTop = Boolean(pinned);
      renderDesktopBar();
    };
  }

  for (const name of TABS) {
    const btn = $(`tab-${name}`);
    btn.addEventListener("click", () => setActiveTab(name));
    btn.addEventListener("keydown", (event) => {
      const idx = TABS.indexOf(name);
      if (event.key === "ArrowRight") {
        event.preventDefault();
        setActiveTab(TABS[(idx + 1) % TABS.length], true);
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        setActiveTab(TABS[(idx - 1 + TABS.length) % TABS.length], true);
      } else if (event.key === "Home") {
        event.preventDefault();
        setActiveTab(TABS[0], true);
      } else if (event.key === "End") {
        event.preventDefault();
        setActiveTab(TABS[TABS.length - 1], true);
      }
    });
  }

  document.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const tag = event.target?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (event.key === "r" || event.key === "R") {
      event.preventDefault();
      refreshAll(false);
    }
  });
}

const EXT_STORAGE = globalThis.browser?.storage?.local ?? globalThis.chrome?.storage?.local ?? null;

function readExtStorage(key, fallback) {
  if (!EXT_STORAGE) return Promise.resolve(fallback);
  if (globalThis.browser?.storage?.local?.get) {
    return EXT_STORAGE.get(key)
      .then((res) => (res && Object.prototype.hasOwnProperty.call(res, key) ? res[key] : fallback))
      .catch(() => fallback);
  }
  return new Promise((resolve) => {
    try {
      EXT_STORAGE.get([key], (res) => {
        if (globalThis.chrome?.runtime?.lastError) return resolve(fallback);
        resolve(res && Object.prototype.hasOwnProperty.call(res, key) ? res[key] : fallback);
      });
    } catch {
      resolve(fallback);
    }
  });
}

function writeExtStorage(key, value) {
  if (!EXT_STORAGE) return;
  try {
    EXT_STORAGE.set({ [key]: value });
  } catch {}
}

let pendingPageActionId = "";
let pendingPageActionTimer = null;

function dispatchPageAction(type, extra = {}) {
  if (!EXT_STORAGE) {
    showToast("当前环境不支持操作 Gemini 网页", "error");
    return;
  }
  const id = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  pendingPageActionId = id;
  state.pageActionBusy = true;
  renderStatusDock($("status-dock"), state, handlers);
  renderOverviewPanel($("panel-overview"), state, handlers);
  clearTimeout(pendingPageActionTimer);
  pendingPageActionTimer = setTimeout(() => {
    if (pendingPageActionId !== id) return;
    pendingPageActionId = "";
    state.pageActionBusy = false;
    renderStatusDock($("status-dock"), state, handlers);
    renderOverviewPanel($("panel-overview"), state, handlers);
    showToast("未检测到当前打开的 Gemini 网页，请先切换到 Gemini 标签页并刷新一次", "error");
  }, 4500);
  writeExtStorage("gemini_bridge_page_action_v1", { id, type, ts: Date.now(), ...extra });
}

function initExtensionPrefs() {
  readExtStorage("gemini_bridge_skip_web_consent", true).then((skipVal) => {
    state.skipWebConsent = Boolean(skipVal);
    renderOverviewPanel($("panel-overview"), state, handlers);
  });
  const onChanged = globalThis.browser?.storage?.onChanged ?? globalThis.chrome?.storage?.onChanged;
  if (onChanged?.addListener) {
    onChanged.addListener((changes, areaName) => {
      if (areaName !== "local") return;
      if (Object.prototype.hasOwnProperty.call(changes, "gemini_bridge_skip_web_consent")) {
        state.skipWebConsent = Boolean(changes.gemini_bridge_skip_web_consent?.newValue);
        renderOverviewPanel($("panel-overview"), state, handlers);
      }
      if (Object.prototype.hasOwnProperty.call(changes, "gemini_bridge_page_action_result_v1")) {
        const res = changes.gemini_bridge_page_action_result_v1?.newValue;
        if (res && res.id && res.id === pendingPageActionId) {
          clearTimeout(pendingPageActionTimer);
          pendingPageActionId = "";
          state.pageActionBusy = false;
          renderStatusDock($("status-dock"), state, handlers);
          renderOverviewPanel($("panel-overview"), state, handlers);
          showToast(res.message || (res.ok ? "已完成" : "操作失败"), res.ok ? "info" : "error");
        }
      }
    });
  }
}

async function waitForServiceState(targetState, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1000));
    await refreshAll(true, true);
    const cur = state.dashboard?.service?.state;
    if (cur === targetState) {
      if (targetState === "ready") {
        showToast("本机服务已就绪，可复制上方 MCP 网址");
      }
      return true;
    }
  }
  await refreshAll(true, true);
  if (targetState === "ready" && state.dashboard?.service?.state !== "ready") {
    showToast("启动超时，请展开下方启动日志排查原因", "error");
  }
  return false;
}

setupControls();
initExtensionPrefs();
setupPreviewBar().then(() => {
  startCountdownTicker();
  startLiveSync();
  refreshAll(true);
});
