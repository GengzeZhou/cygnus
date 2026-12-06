(() => {
  "use strict";

  const WIDGET_VERSION = "1.1.5";
  globalThis.__cygnusWidget?.dispose?.();

  const rootSelector = '[data-cygnus-root="composer"]';
  const cardSelector = ".surface-composer-card";
  const modelSelector = '[data-testid="model-selector-trigger"]';
  const portalId = "cygnus-composer-popover";
  const tooltipId = "cygnus-composer-tooltip";
  const ownSelector = `${rootSelector}, #${portalId}, #${tooltipId}`;
  const tabSelector = '[role="tab"], button, [role="menuitem"]';
  const mounts = new Map();
  const tabIcons = new Map();
  const pending = new Map();
  const permissionOptions = [
    { value: "full_access", label: "Full access", description: "No sandbox · skip all approvals" },
    { value: "approve_for_me", label: "Approve for me", description: "Workspace sandbox · auto-review escalations" },
    { value: "workspace_write", label: "Workspace write", description: "Write in workspace only · no escalations" },
    { value: "read_only", label: "Read only", description: "Inspect files only · no edits" },
  ];
  const requestPrefix = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let nextRequest = 0;
  let nextMount = 0;
  const state = { settings: { fast_mode: false, permission_mode: "full_access" }, quota: null };
  let active = null;
  let currentSummary = "";
  let tooltipMount = null;
  let tooltipTimer;
  let refreshing = false;
  let quotaMode = "used";
  let quotaRenderKey;
  try {
    if (localStorage.getItem("cygnus.quotaMode") === "left") quotaMode = "left";
  } catch {}
  let pendingFast = null;
  let pendingPermission = null;
  let quotaError = "";
  let fastError = "";
  let permissionError = "";
  let frame = 0;
  let observer;
  let disposed = false;
  let reportedRoute = "";
  const routeEvents = ["popstate", "focus", "blur"];

  const style = document.createElement("style");
  style.textContent = `
    ${ownSelector} {
      --cc-popover: var(--popover, #fff);
      --cc-foreground: var(--popover-foreground, var(--foreground, #182336));
      --cc-muted: var(--muted-foreground, #606d7f);
      --cc-border: var(--border, #e4e8ee);
      --cc-hover: var(--accent, #f2f4f7);
      --cc-track: #e4e8ee;
      --cc-fast: #a65008;
      --cc-switch-on: #9b510e;
      --cc-error: #b91c1c;
      --cc-quota-green: #1e9e4a;
      --cc-quota-yellow: #885900;
      --cc-quota-red: #dc362e;
      font-family: inherit;
    }
    ${rootSelector}[data-cc-theme="dark"], #${portalId}[data-cc-theme="dark"],
    #${tooltipId}[data-cc-theme="dark"] {
      --cc-popover: var(--popover, #1b2029);
      --cc-foreground: var(--popover-foreground, var(--foreground, #ecf0f5));
      --cc-muted: var(--muted-foreground, #9ca9ba);
      --cc-border: var(--border, #394351);
      --cc-hover: var(--accent, #242b36);
      --cc-track: #394351;
      --cc-fast: #fbbf24;
      --cc-switch-on: #b96b14;
      --cc-error: #f87171;
      --cc-quota-green: #4ade80;
      --cc-quota-yellow: #facc15;
      --cc-quota-red: #f87171;
    }
    ${rootSelector} { display: inline-flex; align-items: center; flex: none; }
    ${rootSelector} .cc-trigger, #${portalId} button {
      appearance: none; border: 0; background: transparent; color: inherit;
      font: inherit; cursor: pointer; box-sizing: border-box;
    }
    ${rootSelector} .cc-trigger {
      display: inline-flex; align-items: center; justify-content: center; gap: 4px;
      height: 28px; min-width: 28px; padding: 0 6px; border-radius: 6px;
      border: 1px solid transparent; color: var(--cc-muted);
    }
    ${rootSelector} .cc-trigger:hover, ${rootSelector} .cc-trigger:active,
    ${rootSelector} .cc-trigger[aria-expanded="true"] {
      background: var(--cc-hover); color: var(--cc-foreground);
    }
    ${rootSelector} .cc-trigger[data-fast="true"] .cc-trigger-label { color: var(--cc-fast); }
    ${rootSelector} .cc-logo { display: inline-block; width: 20px; height: 20px; flex: none; }
    svg[data-cygnus-fallback] { display: none !important; }
    svg[data-cygnus-icon] { flex: none; }
    ${rootSelector} .cc-trigger-label { font-size: 11px; font-weight: 550; }
    ${rootSelector} [hidden], #${portalId} [hidden] { display: none !important; }
    ${rootSelector} button:focus-visible, #${portalId} button:focus-visible {
      outline: 2px solid var(--cc-foreground); outline-offset: 2px;
    }
    #${portalId} {
      position: fixed; z-index: 2147483000; box-sizing: border-box;
      width: 284px; max-width: calc(100vw - 16px); max-height: calc(100vh - 16px);
      overflow: auto; padding: 12px; border: 1px solid var(--cc-border); border-radius: 10px;
      background: var(--cc-popover); color: var(--cc-foreground);
      box-shadow: 0 5px 16px rgb(0 0 0 / 0.16);
      line-height: 1.4; font-size: 12.5px;
    }
    #${tooltipId} {
      position: fixed; z-index: 2147483001; box-sizing: border-box; pointer-events: none;
      padding: 5px 12px; border-radius: 9999px;
      border: 1px solid var(--cc-border); background: var(--cc-popover); color: var(--cc-foreground);
      box-shadow: 0 4px 12px rgb(0 0 0 / 0.10), 0 1px 3px rgb(0 0 0 / 0.06);
      font-size: 12px; font-weight: 400; line-height: 1.3; white-space: nowrap;
      width: max-content; max-width: calc(100vw - 16px); overflow: hidden; text-overflow: ellipsis;
      opacity: 0; transform: translateY(2px);
      transition: opacity 110ms ease, transform 110ms cubic-bezier(0.16, 1, 0.3, 1);
    }
    #${tooltipId}[data-cc-theme="dark"] {
      box-shadow: 0 6px 18px rgb(0 0 0 / 0.36), 0 1px 4px rgb(0 0 0 / 0.22);
    }
    #${tooltipId}[data-open="true"] { opacity: 1; transform: translateY(0); }
    #${portalId} .cc-header, #${portalId} .cc-fast-row {
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
    }
    #${portalId} .cc-title { font-weight: 500; }
    #${portalId} .cc-time, #${portalId} .cc-subtitle { color: var(--cc-muted); font-size: 11px; }
    #${portalId} .cc-time, #${portalId} .cc-percent { font-variant-numeric: tabular-nums; }
    #${portalId} .cc-quota-actions {
      display: flex; align-items: center; flex-wrap: wrap; gap: 4px; margin: 6px 0;
    }
    #${portalId} .cc-quota-actions button { padding: 2px 6px; border-radius: 4px; font-size: 11px; }
    #${portalId} .cc-quota-actions button:hover,
    #${portalId} .cc-quota-actions button[aria-pressed="true"] { background: var(--cc-hover); }
    #${portalId} .cc-quota-actions .cc-refresh { margin-inline-start: auto; }
    #${portalId} .cc-provider { padding: 4px 0; }
    #${portalId} .cc-provider + .cc-provider { border-top: 1px solid var(--cc-border); }
    #${portalId} .cc-provider-name { display: flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 600; }
    #${portalId} .cc-provider-name::before {
      content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--cc-provider);
    }
    #${portalId} .cc-provider[data-provider="claude"] { --cc-provider: #d97757; }
    #${portalId} .cc-provider[data-provider="codex"] { --cc-provider: #0d9488; }
    #${portalId} .cc-provider[data-provider="gemini"] { --cc-provider: #4b84e6; }
    #${portalId} .cc-windows {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 3px 8px;
    }
    #${portalId} .cc-window {
      display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; font-size: 11px;
    }
    #${portalId} .cc-window[data-tier="green"] { --cc-quota-color: var(--cc-quota-green); }
    #${portalId} .cc-window[data-tier="yellow"] { --cc-quota-color: var(--cc-quota-yellow); }
    #${portalId} .cc-window[data-tier="red"] { --cc-quota-color: var(--cc-quota-red); }
    #${portalId} .cc-label, #${portalId} .cc-empty { color: var(--cc-muted); }
    #${portalId} .cc-window[data-tier="yellow"] .cc-percent,
    #${portalId} .cc-window[data-tier="red"] .cc-percent { color: var(--cc-quota-color); }
    #${portalId} .cc-quota-meter {
      width: 24px; min-width: 8px; height: 4px; border-radius: 4px;
      overflow: hidden; background: var(--cc-track);
    }
    #${portalId} .cc-quota-fill {
      display: block; height: 100%; border-radius: inherit; background: var(--cc-quota-color);
      transition: width 240ms ease, background-color 240ms ease;
    }
    #${portalId} .cc-divider { border-top: 1px solid var(--cc-border); margin: 10px 0; }
    #${portalId} .cc-fast-label { font-weight: 400; }
    #${portalId} .cc-switch {
      position: relative; flex: none; width: 34px; height: 19px; padding: 0;
      border-radius: 10px; background: var(--cc-muted);
      transition: background-color 150ms ease;
    }
    #${portalId} .cc-switch[aria-checked="true"] { background: var(--cc-switch-on); }
    #${portalId} .cc-switch::before {
      content: ""; position: absolute; top: 3px; left: 3px; width: 13px; height: 13px;
      border-radius: 50%; background: #fff; transition: transform 150ms ease;
    }
    #${portalId} .cc-switch[aria-checked="true"]::before { transform: translateX(15px); }
    #${portalId} .cc-section-label { margin-bottom: 4px; color: var(--cc-muted); font-size: 11px; font-weight: 500; }
    #${portalId} .cc-permissions { display: grid; gap: 2px; }
    #${portalId} .cc-permission-option {
      display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 8px;
      width: 100%; padding: 5px 8px; border-radius: 5px; text-align: start;
    }
    #${portalId} .cc-permission-option:hover,
    #${portalId} .cc-permission-option[aria-checked="true"] { background: var(--cc-hover); }
    #${portalId} .cc-permission-title { display: block; font-size: 12.5px; font-weight: 400; }
    #${portalId} .cc-permission-desc { display: block; font-size: 11px; color: var(--cc-muted); }
    #${portalId} .cc-permission-option[aria-checked="false"] svg { visibility: hidden; }
    #${portalId} button[aria-busy="true"],
    #${portalId} .cc-permission-option[aria-disabled="true"] { cursor: progress; }
    #${portalId} .cc-error { color: var(--cc-error); font-size: 11px; margin: 4px 0 0; }
    #${portalId} ::selection { background: var(--cc-hover); color: var(--cc-foreground); }
    @media (max-width: 225px) {
      #${portalId} .cc-windows { grid-template-columns: 1fr; }
      #${portalId} .cc-windows > :nth-child(even) { border-inline-start: 0; padding-inline-start: 0; }
    }
    @media (prefers-reduced-motion: reduce) {
      #${portalId} .cc-quota-fill, #${portalId} .cc-switch, #${portalId} .cc-switch::before,
      #${tooltipId} { transition: none; }
    }
  `;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  function svgNode(tag, attributes, ...children) {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    element.append(...children);
    return element;
  }

  const triggerTooltip = node("div", "cc-tooltip");
  triggerTooltip.id = tooltipId;
  triggerTooltip.setAttribute("role", "tooltip");
  triggerTooltip.dataset.open = "false";

  const portal = node("div", "cc-popover");
  portal.id = portalId;
  portal.setAttribute("role", "dialog");
  portal.setAttribute("aria-label", "Cygnus");
  const header = node("div", "cc-header");
  const updated = node("span", "cc-time");
  updated.setAttribute("role", "status");
  header.append(node("span", "cc-title", "Cygnus"), updated);
  const quota = node("div", "cc-quota");
  const quotaActions = node("div", "cc-quota-actions");
  const usageButtons = ["used", "left"].map(mode => {
    const button = node("button", "", mode === "used" ? "Used %" : "Left %");
    button.type = "button";
    button.addEventListener("click", () => {
      quotaMode = mode;
      try { localStorage.setItem("cygnus.quotaMode", mode); } catch {}
      render();
    });
    return button;
  });
  const refresh = node("button", "cc-refresh", "↻ Refresh");
  refresh.type = "button";
  refresh.addEventListener("click", refreshQuota);
  quotaActions.append(...usageButtons, refresh);
  const sections = node("div", "cc-providers");
  const empty = node("span", "cc-empty", "No plan usage available.");
  quota.append(quotaActions, sections, empty);
  const quotaNotice = node("p", "cc-error");
  quotaNotice.setAttribute("role", "alert");
  const fastRow = node("div", "cc-fast-row");
  const fastCopy = node("div", "cc-fast-copy");
  const subtitle = node("div", "cc-subtitle", "2x speed · higher usage");
  subtitle.id = "cygnus-fast-description";
  fastCopy.append(node("div", "cc-fast-label", "Fast mode"), subtitle);
  const fastSwitch = node("button", "cc-switch");
  fastSwitch.type = "button";
  fastSwitch.setAttribute("role", "switch");
  fastSwitch.setAttribute("aria-label", "Fast mode");
  fastSwitch.setAttribute("aria-describedby", subtitle.id);
  fastSwitch.dataset.testid = "cygnus-fast-switch";
  fastSwitch.addEventListener("click", toggleFast);
  fastRow.append(fastCopy, fastSwitch);
  const fastNotice = node("p", "cc-error");
  fastNotice.setAttribute("role", "alert");
  const permissions = node("div", "cc-permissions");
  permissions.setAttribute("role", "radiogroup");
  permissions.setAttribute("aria-label", "Permissions");
  permissions.dataset.testid = "cygnus-permissions";
  const permissionButtons = permissionOptions.map(({ value, label, description }, index) => {
    const button = node("button", "cc-permission-option");
    button.type = "button";
    button.setAttribute("role", "radio");
    button.dataset.permissionMode = value;
    button.dataset.testid = `cygnus-permission-${value}`;
    const copy = node("span", "cc-permission-copy");
    const title = node("span", "cc-permission-title", label);
    const desc = node("span", "cc-permission-desc", description);
    title.id = `${button.dataset.testid}-title`;
    desc.id = `${button.dataset.testid}-description`;
    button.setAttribute("aria-labelledby", title.id);
    button.setAttribute("aria-describedby", desc.id);
    copy.append(title, desc);
    const check = svgNode("svg", { width: 14, height: 14, viewBox: "0 0 14 14", "aria-hidden": "true" },
      svgNode("path", { d: "m3 7 2.5 2.5L11 4", fill: "none", stroke: "currentColor",
        "stroke-width": 1.5, "stroke-linecap": "round", "stroke-linejoin": "round" }));
    button.append(copy, check);
    button.addEventListener("click", () => selectPermission(value));
    button.addEventListener("keydown", event => {
      const offset = { ArrowDown: 1, ArrowUp: -1, ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!offset) return;
      event.preventDefault();
      event.stopPropagation();
      if (pendingPermission !== null) return;
      const next = (index + offset + permissionOptions.length) % permissionOptions.length;
      permissionButtons[next].focus();
      selectPermission(permissionOptions[next].value);
    });
    return button;
  });
  permissions.append(...permissionButtons);
  const permissionNotice = node("p", "cc-error");
  permissionNotice.setAttribute("role", "alert");
  portal.append(header, quota, quotaNotice, node("div", "cc-divider"), fastRow, fastNotice,
    node("div", "cc-divider"), node("div", "cc-section-label", "Permissions"), permissions, permissionNotice);

  function request(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = `${requestPrefix}-${++nextRequest}`;
      const timeout = setTimeout(() => {
        pending.delete(id);
        reject(new Error("Cygnus did not respond"));
      }, 16000);
      pending.set(id, { resolve, reject, timeout });
      try {
        globalThis.__cygnusHost(JSON.stringify({ id, method, params }));
      } catch (error) {
        pending.delete(id);
        clearTimeout(timeout);
        reject(error);
      }
    });
  }

  function onHostReply(id, ok, data) {
    const entry = pending.get(id);
    if (!entry) return;
    pending.delete(id);
    clearTimeout(entry.timeout);
    if (ok) entry.resolve(data);
    else entry.reject(new Error(data?.message));
  }

  function onHostState(data) {
    if (!data || disposed) return;
    if (data.settings) state.settings = data.settings;
    if (Object.hasOwn(data, "quota")) {
      const current = Date.parse(state.quota?.updated_at);
      const incoming = Date.parse(data.quota?.updated_at);
      if (!(incoming < current)) state.quota = data.quota;
    }
    render();
  }

  function quotaProviders() {
    if (Array.isArray(state.quota?.providers)) return state.quota.providers;
    return state.quota?.windows?.length
      ? [{provider: "codex", label: "Codex", source: "Codex CLI", windows: state.quota.windows}]
      : [];
  }

  function consumption(window) {
    return window.used_percent ?? 100 - window.remaining_percent;
  }

  function quotaValue(window) {
    return quotaMode === "used" ? consumption(window) : window.remaining_percent;
  }

  function renderQuota(available) {
    refresh.disabled = refreshing;
    refresh.textContent = refreshing ? "Refreshing…" : "↻ Refresh";
    quota.setAttribute("aria-busy", String(refreshing));
    usageButtons.forEach((button, i) => button.setAttribute("aria-pressed", String((i === 0) === (quotaMode === "used"))));
    empty.hidden = available.length > 0 || refreshing;

    const key = JSON.stringify([quotaMode, available]);
    if (quotaRenderKey === key) return;
    quotaRenderKey = key;
    sections.replaceChildren();
    for (const provider of available) {
      const section = node("div", "cc-provider");
      section.dataset.provider = provider.provider;
      const name = node("span", "cc-provider-name", provider.label + (provider.stale ? " · Stale" : ""));
      name.title = provider.source;
      const windows = node("div", "cc-windows");
      for (const window of [...(provider.windows || []), ...(provider.scoped_windows || [])]) {
        const used = consumption(window);
        const value = quotaValue(window);
        const row = node("span", "cc-window");
        row.dataset.tier = used > 80 ? "red" : used > 50 ? "yellow" : "green";
        const meter = node("span", "cc-quota-meter");
        meter.setAttribute("aria-hidden", "true");
        const fill = node("span", "cc-quota-fill");
        fill.style.width = `${value}%`;
        meter.append(fill);
        row.append(node("span", "cc-label", window.label), node("span", "cc-percent", `${value}%`), meter);
        const reset = Number.isFinite(window.resets_at) ? new Date(window.resets_at * 1000).toLocaleString() : "";
        row.title = `${window.label} · ${used}% used · ${window.remaining_percent}% left${reset ? ` · resets ${reset}` : ""}`;
        windows.append(row);
      }
      section.append(name, windows);
      sections.append(section);
    }
  }

  function isFast() {
    return pendingFast ?? Boolean(state.settings.fast_mode);
  }

  function currentPermissionMode() {
    return permissionOptions.find(option => option.value === state.settings.permission_mode)?.value ?? "full_access";
  }

  function render() {
    const available = quotaProviders();
    const fast = isFast();
    const mode = pendingPermission ?? currentPermissionMode();
    const permission = permissionOptions.find(option => option.value === mode);
    const peaks = available.filter(provider => provider.windows?.length).map(provider => {
      const values = provider.windows.map(quotaValue);
      return `${provider.label} ${quotaMode === "used" ? Math.max(...values) : Math.min(...values)}% ${quotaMode}`;
    });
    currentSummary = ["Cygnus", ...peaks,
      `Fast ${fast ? "ON" : "OFF"}`, permission.label].join(" · ");
    for (const mount of mounts.values()) {
      mount.button.setAttribute("aria-label", currentSummary);
      mount.button.dataset.fast = fast;
      mount.label.hidden = !fast;
    }
    if (triggerTooltip.isConnected) {
      triggerTooltip.textContent = currentSummary;
      positionTooltip();
    }
    if (!active) return;

    const timestamp = new Date(state.quota?.updated_at);
    updated.textContent = refreshing ? "Refreshing…" : Number.isFinite(timestamp.getTime())
      ? timestamp.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }) : "";
    renderQuota(available);
    quotaNotice.hidden = !quotaError;
    quotaNotice.textContent = quotaError;
    fastSwitch.setAttribute("aria-checked", String(fast));
    fastSwitch.setAttribute("aria-busy", String(pendingFast !== null));
    fastNotice.hidden = !fastError;
    fastNotice.textContent = fastError;
    permissions.setAttribute("aria-busy", String(pendingPermission !== null));
    for (const button of permissionButtons) {
      const selected = button.dataset.permissionMode === mode;
      button.setAttribute("aria-checked", String(selected));
      button.setAttribute("aria-disabled", String(pendingPermission !== null));
      button.tabIndex = selected ? 0 : -1;
    }
    permissionNotice.hidden = !permissionError;
    permissionNotice.textContent = permissionError;
    position();
  }

  async function refreshQuota() {
    if (refreshing || disposed) return;
    refreshing = true;
    quotaError = "";
    render();
    try {
      onHostState(await request("refresh_quota"));
    } catch {
      quotaError = "Could not refresh quota. Try again.";
    } finally {
      refreshing = false;
      if (!disposed) render();
    }
  }

  async function toggleFast() {
    if (pendingFast !== null || disposed) return;
    pendingFast = !isFast();
    fastError = "";
    render();
    try {
      onHostState(await request("set_fast_mode", { fast_mode: pendingFast }));
    } catch {
      fastError = "Could not save Fast mode. Try again.";
    } finally {
      pendingFast = null;
      if (!disposed) render();
    }
  }

  async function selectPermission(mode) {
    if (pendingPermission !== null || disposed || mode === currentPermissionMode()) return;
    pendingPermission = mode;
    permissionError = "";
    render();
    try {
      onHostState(await request("set_permission_mode", { permission_mode: mode }));
    } catch {
      permissionError = "Could not save permission mode. Try again.";
    } finally {
      pendingPermission = null;
      if (!disposed) render();
    }
  }

  function theme(card) {
    const root = document.documentElement;
    for (const element of [root, document.body]) {
      if (element.classList.contains("dark") || element.dataset.theme === "dark") return "dark";
      if (element.classList.contains("light") || element.dataset.theme === "light") return "light";
    }
    const scheme = getComputedStyle(card).colorScheme.match(/\b(dark|light)\b/g) || [];
    if (scheme.length === 1) return scheme[0];
    for (const element of [card, document.body, root]) {
      const color = getComputedStyle(element).backgroundColor;
      const channels = color.startsWith("rgb") ? color.match(/[\d.]+/g)?.map(Number) : null;
      if (!channels || channels.length < 3 || channels[3] === 0) continue;
      const [red, green, blue] = channels.slice(0, 3).map(value => {
        const srgb = value / 255;
        return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * red + 0.7152 * green + 0.0722 * blue < 0.22 ? "dark" : "light";
    }
    return preference.matches ? "dark" : "light";
  }

  function position() {
    if (!active?.mount.button.isConnected) return;
    const rect = active.mount.button.getBoundingClientRect();
    const width = portal.offsetWidth;
    const height = portal.offsetHeight;
    const viewportWidth = document.documentElement.clientWidth;
    const viewportHeight = document.documentElement.clientHeight;
    const margin = 8;
    const gap = 6;
    const above = rect.top - height - gap;
    const below = rect.bottom + gap;
    const preferred = above >= margin || below + height > viewportHeight - margin ? above : below;
    portal.style.left = `${Math.max(margin, Math.min(rect.left, viewportWidth - width - margin))}px`;
    portal.style.top = `${Math.max(margin, Math.min(preferred, viewportHeight - height - margin))}px`;
  }

  function positionTooltip() {
    if (!triggerTooltip.isConnected || !tooltipMount?.button.isConnected) return;
    triggerTooltip.dataset.ccTheme = tooltipMount.host.dataset.ccTheme;
    const rect = tooltipMount.button.getBoundingClientRect();
    const width = triggerTooltip.offsetWidth;
    const height = triggerTooltip.offsetHeight;
    const viewportWidth = document.documentElement.clientWidth;
    const viewportHeight = document.documentElement.clientHeight;
    const margin = 8;
    const gap = 8;
    const center = rect.left + (rect.width - width) / 2;
    const above = rect.top - height - gap;
    const below = rect.bottom + gap;
    const preferred = above >= margin || below + height > viewportHeight - margin ? above : below;
    triggerTooltip.style.left = `${Math.max(margin, Math.min(center, viewportWidth - width - margin))}px`;
    triggerTooltip.style.top = `${Math.max(margin, Math.min(preferred, viewportHeight - height - margin))}px`;
  }

  function hideTooltip() {
    if (!tooltipMount) return;
    clearTimeout(tooltipTimer);
    tooltipTimer = undefined;
    triggerTooltip.dataset.open = "false";
    tooltipMount.button.removeAttribute("aria-describedby");
    tooltipMount = null;
    triggerTooltip.remove();
  }

  function showTooltip(mount, delay) {
    if (disposed || active?.mount === mount) return;
    if (tooltipMount === mount && triggerTooltip.isConnected) return;
    hideTooltip();
    tooltipMount = mount;
    const show = () => {
      tooltipTimer = undefined;
      if (disposed || active?.mount === mount || !mount.button.isConnected) {
        hideTooltip();
        return;
      }
      triggerTooltip.textContent = currentSummary;
      document.body.append(triggerTooltip);
      positionTooltip();
      triggerTooltip.dataset.open = "true";
      mount.button.setAttribute("aria-describedby", tooltipId);
    };
    if (delay) tooltipTimer = setTimeout(show, delay);
    else show();
  }

  function onScroll() {
    position();
    positionTooltip();
  }

  async function open(mount, keyboard) {
    hideTooltip();
    const opening = { mount, keyboard };
    active = opening;
    mount.button.setAttribute("aria-expanded", "true");
    portal.dataset.ccTheme = mount.host.dataset.ccTheme;
    quotaError = "";
    fastError = "";
    permissionError = "";
    document.body.append(portal);
    render();
    if (keyboard) refresh.focus({ preventScroll: true });
    try {
      onHostState(await request("state"));
      if (active === opening && !quotaProviders().length) refreshQuota();
    } catch {
      if (active !== opening) return;
      quotaError = "Could not reach Cygnus. Try again.";
      render();
    }
  }

  function close(restoreFocus = false) {
    if (!active) return;
    const { mount } = active;
    active = null;
    mount.button.setAttribute("aria-expanded", "false");
    portal.remove();
    if (restoreFocus && mount.button.isConnected) mount.button.focus({ preventScroll: true });
  }

  function outside(event) {
    if (active && !event.composedPath().includes(portal) && !event.composedPath().includes(active.mount.host)) close();
  }

  function escape(event) {
    if (event.key !== "Escape") return;
    if (active) {
      event.preventDefault();
      event.stopPropagation();
      close(active.keyboard || portal.contains(document.activeElement));
    }
    hideTooltip();
  }

  function swanIcon(attributes) {
    return svgNode("svg", { viewBox: "0 0 24 24", "shape-rendering": "crispEdges", "aria-hidden": "true", ...attributes },
      svgNode("path", { fill: "#162238", d: "M5 7h7v1h-7zM4 8h1v1h-1zM11 8h1v1h-1zM3 9h2v1h-2zM6 9h1v1h-1zM11 9h1v1h-1zM2 10h1v1h-1zM10 10h1v1h-1zM2 11h1v1h-1zM5 11h2v1h-2zM10 11h1v1h-1zM3 12h4v1h-4zM10 12h1v1h-1zM20 12h2v1h-2zM6 13h1v1h-1zM10 13h1v1h-1zM18 13h2v1h-2zM21 13h1v1h-1zM5 14h1v1h-1zM9 14h1v1h-1zM15 14h3v1h-3zM21 14h1v1h-1zM5 15h1v1h-1zM9 15h4v1h-4zM20 15h1v1h-1zM4 16h1v1h-1zM19 16h1v1h-1zM4 17h1v1h-1zM19 17h1v1h-1zM4 18h1v1h-1zM18 18h1v1h-1zM5 19h1v1h-1zM17 19h1v1h-1zM6 20h2v1h-2zM15 20h2v1h-2zM8 21h7v1h-7z" }),
      svgNode("path", { fill: "#FFFFFF", d: "M5 8h5v1h-5zM5 9h1v1h-1zM7 9h3v1h-3zM5 10h3v1h-3zM7 11h2v1h-2zM7 12h2v1h-2zM7 13h2v1h-2zM20 13h1v1h-1zM6 14h2v1h-2zM18 14h2v1h-2zM6 15h2v1h-2zM13 15h5v1h-5zM5 16h2v1h-2zM9 16h8v1h-8zM5 17h1v1h-1zM10 17h5v1h-5zM12 18h1v1h-1z" }),
      svgNode("path", { fill: "#F6F8FC", d: "M10 8h1v1h-1zM10 9h1v1h-1zM8 10h2v1h-2zM9 11h1v1h-1zM9 12h1v1h-1zM9 13h1v1h-1zM8 14h1v1h-1zM20 14h1v1h-1zM8 15h1v1h-1zM18 15h2v1h-2zM7 16h2v1h-2zM17 16h2v1h-2zM6 17h4v1h-4zM16 17h2v1h-2zM5 18h1v1h-1zM8 18h4v1h-4zM10 19h5v1h-5z" }),
      svgNode("path", { fill: "#CFE8F7", d: "M18 17h1v1h-1zM6 18h2v1h-2zM16 18h2v1h-2zM6 19h4v1h-4zM15 19h2v1h-2zM8 20h7v1h-7z" }),
      svgNode("path", { fill: "#FF8A3D", d: "M3 10h2v1h-2zM3 11h2v1h-2z" }),
      svgNode("path", { fill: "#FFE9A6", d: "M8 2h1v1h-1zM5 3h1v1h-1zM11 3h1v1h-1zM7 4h1v1h-1zM9 4h1v1h-1zM19 4h1v1h-1zM19 5h1v1h-1z" }),
      svgNode("path", { fill: "#F7CE5B", d: "M8 3h1v1h-1zM5 4h1v1h-1zM8 4h1v1h-1zM11 4h1v1h-1zM20 4h1v1h-1zM5 5h7v1h-7zM18 5h1v1h-1zM20 5h2v1h-2zM19 6h2v1h-2z" }),
      svgNode("path", { fill: "#C98A2B", d: "M6 6h5v1h-5z" }),
      svgNode("path", { fill: "#2DD4BF", d: "M15 17h1v1h-1zM13 18h2v1h-2z" }),
      svgNode("path", { fill: "#F4A261", d: "M15 18h1v1h-1z" }));
  }

  function mountButton() {
    const host = node("span", "cc-composer");
    host.dataset.cygnusRoot = "composer";
    const button = node("button", "cc-trigger");
    button.type = "button";
    button.dataset.testid = "cygnus-trigger";
    button.setAttribute("aria-haspopup", "dialog");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", portal.id);
    const logo = swanIcon({ class: "cc-logo" });
    const label = node("span", "cc-trigger-label", "Fast");
    button.append(logo, label);
    host.append(button);
    const mount = { host, button, label };
    const dismissTooltip = () => {
      if (tooltipMount === mount) hideTooltip();
    };
    button.addEventListener("pointerenter", () => showTooltip(mount, 150));
    button.addEventListener("pointerleave", dismissTooltip);
    button.addEventListener("blur", dismissTooltip);
    button.addEventListener("pointerdown", dismissTooltip);
    button.addEventListener("focus", () => {
      let focusVisible;
      try {
        focusVisible = button.matches?.(":focus-visible");
      } catch {
        return;
      }
      if (focusVisible) showTooltip(mount, 0);
    });
    button.addEventListener("click", event => {
      dismissTooltip();
      if (active?.mount === mount) close();
      else {
        close();
        open(mount, event.detail === 0);
      }
    });
    return mount;
  }

  function composerAnchor(model, card) {
    for (let anchor = model; anchor && anchor !== card; anchor = anchor.parentElement) {
      const parent = getComputedStyle(anchor.parentElement);
      if (parent.display === "flex" && parent.flexDirection.startsWith("row")) return anchor;
    }
    return null;
  }

  function restoreTabIcon({ fallback, icon }) {
    fallback.removeAttribute("data-cygnus-fallback");
    icon.remove();
  }

  function syncTabIcons() {
    const tabs = new Set();
    for (const tab of document.querySelectorAll(tabSelector)) {
      if (!tab.textContent?.includes("Cygnus")) continue;
      const label = tab.innerText?.trim();
      if (label === "Cygnus" &&
          tab.getClientRects().length && !tab.querySelector("img")) tabs.add(tab);
    }
    for (const [tab, replacement] of tabIcons) {
      const { fallback, icon } = replacement;
      if (tabs.has(tab) && fallback.closest(tabSelector) === tab && icon.parentElement === fallback.parentElement) continue;
      restoreTabIcon(replacement);
      tabIcons.delete(tab);
    }
    for (const tab of tabs) {
      if (tabIcons.has(tab) || tab.querySelector("svg[data-cygnus-icon]")) continue;
      const fallback = [...tab.querySelectorAll("svg:not([data-cygnus-icon])")]
        .find(svg => svg.closest(tabSelector) === tab);
      if (!fallback) continue;
      const icon = swanIcon({ width: "16", height: "16", "data-cygnus-icon": "true" });
      fallback.setAttribute("data-cygnus-fallback", "true");
      fallback.after(icon);
      tabIcons.set(tab, { fallback, icon });
    }
  }

  function currentRoute() {
    return { pathname: location.pathname, visible: document.visibilityState === "visible", focused: document.hasFocus() };
  }

  // Cygnus Studio scopes its Swarm view to the conversation this page is showing.
  function reportRoute() {
    if (disposed) return;
    const route = currentRoute();
    const key = JSON.stringify(route);
    if (key === reportedRoute) return;
    reportedRoute = key;
    request("active_route", route).catch(() => {});
  }

  function reconcile() {
    frame = 0;
    if (disposed) return;
    reportRoute();
    syncTabIcons();
    const seen = new Set();
    let added = false;
    for (const model of document.querySelectorAll(`${cardSelector} ${modelSelector}`)) {
      const card = model.closest(cardSelector);
      const anchor = composerAnchor(model, card);
      if (!anchor) continue;
      seen.add(model);
      let mount = mounts.get(model);
      if (!mount) {
        mount = mountButton();
        mounts.set(model, mount);
        added = true;
      }
      let adjacent = anchor;
      const ringSelector = '[data-agy-powertools-root="ring"]';
      while (adjacent.nextElementSibling?.matches(ringSelector)) adjacent = adjacent.nextElementSibling;
      if (adjacent.nextElementSibling !== mount.host) adjacent.after(mount.host);
      const mode = theme(card);
      if (mount.host.dataset.ccTheme !== mode) mount.host.dataset.ccTheme = mode;
      if (active?.mount === mount) portal.dataset.ccTheme = mode;
    }
    for (const [model, mount] of mounts) {
      if (seen.has(model)) continue;
      if (active?.mount === mount) close();
      if (tooltipMount === mount) hideTooltip();
      mount.host.remove();
      mounts.delete(model);
    }
    if (added) render();
    else {
      position();
      positionTooltip();
    }
  }

  function schedule() {
    if (!frame && !disposed) frame = requestAnimationFrame(reconcile);
  }

  const preference = matchMedia("(prefers-color-scheme: dark)");
  function start() {
    if (disposed) return;
    document.head.append(style);
    observer = new MutationObserver(records => {
      if (records.some(({ target }) => !target.closest?.(ownSelector))) schedule();
    });
    observer.observe(document.body, { childList: true, subtree: true, attributes: true, characterData: true,
      attributeFilter: ["class", "data-theme", "style", "data-testid", "data-agy-powertools-root", "role", "hidden"] });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class", "data-theme", "style"] });
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", escape, true);
    window.addEventListener("resize", schedule);
    window.addEventListener("scroll", onScroll, true);
    preference.addEventListener("change", schedule);
    for (const type of routeEvents) window.addEventListener(type, reportRoute);
    document.addEventListener("visibilitychange", reportRoute);
    reconcile();
    request("state").then(onHostState).catch(() => {});
  }

  function dispose() {
    disposed = true;
    document.removeEventListener("DOMContentLoaded", start);
    observer?.disconnect();
    if (frame) cancelAnimationFrame(frame);
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", escape, true);
    window.removeEventListener("resize", schedule);
    window.removeEventListener("scroll", onScroll, true);
    preference.removeEventListener("change", schedule);
    for (const type of routeEvents) window.removeEventListener(type, reportRoute);
    document.removeEventListener("visibilitychange", reportRoute);
    hideTooltip();
    close();
    for (const { host } of mounts.values()) host.remove();
    mounts.clear();
    for (const replacement of tabIcons.values()) restoreTabIcon(replacement);
    tabIcons.clear();
    style.remove();
    for (const { timeout, reject } of pending.values()) {
      clearTimeout(timeout);
      reject(new Error("Cygnus widget was replaced"));
    }
    pending.clear();
    delete globalThis.__cygnusWidget;
  }

  globalThis.__cygnusWidget = { version: WIDGET_VERSION, dispose, onHostReply, onHostState };
  onHostState(globalThis.__cygnusInitialState);
  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start, { once: true });
})();
