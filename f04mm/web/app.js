/* VaultLink — Bethesda Mod Manager for Linux
 * Vanilla ES2020+ SPA — Zero external dependencies
 */
"use strict";

(() => {
  // ================= CONSTANTS & STATE =================

  const TAB_META = {
    setup: {
      title: "Setup & Health",
      subtitle: "Bethesda game Linux installation & modding readiness diagnostics",
    },
    mods: {
      title: "Installed Mods",
      subtitle: "Manage priority order, conflicts, staging, and deployment into Data/",
    },
    nexus: {
      title: "Nexus Mods",
      subtitle: "API authentication, mod lookup, NXM links, and trending mods",
    },
    collections: {
      title: "Nexus Collections",
      subtitle: "Browse curated mod lists and 1-click install with Nexus Mods Premium",
    },
    downloads: {
      title: "Downloads & Manual Import",
      subtitle: "Drag-and-drop archives, active download queue, and local downloads scanner",
    },
    plugins: {
      title: "Plugins (Load Order)",
      subtitle: "Inspect .esm / .esl / .esp masters and sync load order inside Proton",
    },
    settings: {
      title: "Settings",
      subtitle: "Configure directories, symlink/hardlink deployment, and Linux nxm:// integration",
    },
  };

  const FOMOD_GROUP_LABELS = {
    SelectExactlyOne: "Select Exactly One",
    SelectAtMostOne: "Select At Most One",
    SelectAll: "Select All (Required)",
    SelectAtLeastOne: "Select At Least One",
    SelectAny: "Select Any",
  };

  const state = {
    activeTab: "setup",
    activeGameId: "fallout4",
    activeGame: null,
    games: [],
    status: null,
    config: {},
    health: null,
    display: null,
    f4se: null,
    f4seReleases: [],
    f4seReleasesMeta: {
      loaded: false,
      live_fetched: false,
      fetch_error: "",
      game_runtime: "",
      recommended: null,
    },
    archiveTools: {},
    rateLimits: {},
    mods: [],
    conflicts: { total_conflicts: 0, file_conflicts: [], by_mod: {} },
    needsDeploy: false,
    deployedCount: 0,
    modsSearch: "",
    modsFilter: "all",
    downloads: [],
    localArchives: [],
    plugins: [],
    pluginsMeta: {
      full_plugin_count: 0,
      medium_plugin_count: 0,
      light_plugin_count: 0,
      limit: 254,
      supports_esl: true,
      supports_medium_masters: false,
      load_order_mode: "text_asterisk",
      warnings: [],
      plugins_txt_path: "",
      locked: false,
    },
    pluginsDirty: false,
    nexusLookup: null,
    nexusTrending: [],
    nexusTrendingLoaded: false,
    collections: [],
    collectionsBrowse: [],
    collectionsBrowseMeta: { total_count: 0, offset: 0, count: 12 },
    collectionsBrowseLoaded: false,
    collectionsInspect: null,
    collectionsInspectFilter: "all",
    collectionsInspectSearch: "",
    collectionsInspectLimit: 100,
    collectionsSelectedKeys: new Set(),
    collectionsExpandedIds: new Set(),
    collectionsItemFilter: {},
    collectionsItemSearch: {},
    collectionsItemLimit: {},
    sseConnectedOnce: false,
    fsModal: {
      open: false,
      targetInputId: null,
      onSelect: null,
      mode: "dir",
      title: "Browse Directory",
      currentPath: "",
      parentPath: "",
      selectedFile: "",
    },
    installModal: {
      open: false,
      sessionId: "",
      status: "",
      analysis: null,
      fomod: null,
      metadata: {},
      stepIndex: 0,
      selections: {},
      previewedPlugin: null,
      name: "",
      version: "",
      author: "",
    },
    conflictsModal: {
      open: false,
      filterModId: null,
      filterModName: "",
      search: "",
      data: { total_conflicts: 0, file_conflicts: [], by_mod: {} },
    },
    modFilesModal: {
      open: false,
      mod: null,
      files: [],
      search: "",
    },
    gamesScanModal: {
      open: false,
      loading: false,
      games: [],
    },
    confirmResolver: null,
    dragModId: null,
    dragPluginFilename: null,
    eventSource: null,
  };

  // ================= UTILITIES =================

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(raw) {
    if (!raw || typeof raw !== "string") return "";
    try {
      const parsed = new URL(raw, window.location.origin);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch (_err) {
      return "";
    }
    return "";
  }

  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let idx = 0;
    let val = n;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val >= 10 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
  }

  function formatSpeed(bytesPerSec) {
    const bps = Number(bytesPerSec) || 0;
    if (bps <= 0) return "";
    return `${formatBytes(bps)}/s`;
  }

  function formatDate(raw) {
    if (!raw) return "";
    let d;
    if (typeof raw === "number") {
      d = new Date(raw > 1e12 ? raw : raw * 1000);
    } else {
      d = new Date(raw);
    }
    if (Number.isNaN(d.getTime())) return String(raw);
    return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  }

  function formatCount(n) {
    const num = Number(n) || 0;
    if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`;
    if (num >= 1000) return `${(num / 1000).toFixed(1)}K`;
    return String(num);
  }

  function getSessionToken() {
    const meta = document.querySelector('meta[name="vaultlink-token"]');
    return meta ? (meta.getAttribute("content") || "").trim() : "";
  }

  async function apiFetch(url, options = {}) {
    const fetchOpts = { ...options };
    const headers = { ...(fetchOpts.headers || {}) };
    const tok = getSessionToken();
    if (tok && !headers["X-VaultLink-Token"]) {
      headers["X-VaultLink-Token"] = tok;
    }
    if (fetchOpts.body && typeof fetchOpts.body === "object" && !(fetchOpts.body instanceof File) && !(fetchOpts.body instanceof Blob)) {
      headers["Content-Type"] = headers["Content-Type"] || "application/json";
      fetchOpts.body = JSON.stringify(fetchOpts.body);
    }
    fetchOpts.headers = headers;
    const res = await fetch(url, fetchOpts);
    const text = await res.text();
    let data = {};
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_e) {
        data = { error: text };
      }
    }
    if (!res.ok) {
      const err = new Error(data.error || data.message || `Request failed (HTTP ${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function setButtonLoading(btn, isLoading, loadingText) {
    if (!btn) return;
    if (isLoading) {
      if (!btn.dataset.origHtml) {
        btn.dataset.origHtml = btn.innerHTML;
      }
      btn.disabled = true;
      if (loadingText) {
        btn.textContent = loadingText;
      }
    } else {
      btn.disabled = false;
      if (btn.dataset.origHtml) {
        btn.innerHTML = btn.dataset.origHtml;
        delete btn.dataset.origHtml;
      }
    }
  }

  function toast(title, message = "", type = "ok", duration = 4500) {
    const container = $("toast-container");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.innerHTML = `
      <div class="flex-1">
        <div class="toast-title">${escapeHtml(title)}</div>
        ${message ? `<div class="toast-msg">${escapeHtml(message)}</div>` : ""}
      </div>
      <button class="toast-close" type="button" aria-label="Dismiss">✕</button>
    `;
    const dismiss = () => {
      if (el.parentNode) el.parentNode.removeChild(el);
    };
    el.querySelector(".toast-close").addEventListener("click", dismiss);
    container.appendChild(el);
    if (duration > 0) {
      setTimeout(dismiss, duration);
    }
  }

  function confirmDialog({
    title = "Confirm Action",
    message = "Are you sure?",
    confirmText = "Confirm",
    checkboxLabel = "",
    danger = true,
  }) {
    return new Promise((resolve) => {
      state.confirmResolver = resolve;
      $("modal-confirm-title").textContent = title;
      $("modal-confirm-message").textContent = message;
      const okBtn = $("btn-confirm-ok");
      okBtn.textContent = confirmText;
      okBtn.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;

      const cbWrap = $("modal-confirm-checkbox-wrap");
      const cb = $("modal-confirm-checkbox");
      cb.checked = false;
      if (checkboxLabel) {
        $("modal-confirm-checkbox-label").textContent = checkboxLabel;
        cbWrap.classList.remove("hidden");
      } else {
        cbWrap.classList.add("hidden");
      }
      $("modal-confirm").classList.remove("hidden");
    });
  }

  function closeConfirmDialog(confirmed) {
    $("modal-confirm").classList.add("hidden");
    const checked = $("modal-confirm-checkbox").checked;
    const resolver = state.confirmResolver;
    state.confirmResolver = null;
    if (resolver) {
      resolver({ confirmed, checked });
    }
  }

  // ================= MULTI-GAME HELPERS & SWITCHER =================

  function activeGame() {
    if (state.activeGame && state.activeGame.id) {
      return state.activeGame;
    }
    return {
      id: "fallout4",
      display_name: "Fallout 4",
      short_name: "FO4",
      nexus_domain: "fallout4",
      primary_steam_app_id: "377160",
      steam_folder_names: ["Fallout 4"],
      exe_name: "Fallout4.exe",
      launcher_exe_name: "Fallout4Launcher.exe",
      prefs_ini_name: "Fallout4Prefs.ini",
      plugins_txt_name: "plugins.txt",
      supports_esl: true,
      supports_medium_masters: false,
      max_full_plugins: 254,
      dlc_total: 6,
      bundled_cc_label: "Next-Gen CC",
      se_name: "F4SE",
      se_full_name: "Fallout 4 Script Extender",
      se_loader_exe: "f4se_loader.exe",
      se_silverlock_url: "https://f4se.silverlock.org/",
      se_nexus_mod_id: 42147,
      se_supports_launcher_shim: true,
      steam_launch_option: 'eval $( echo "%command%" | sed "s/Fallout4Launcher.exe/f4se_loader.exe/" )',
      example_nexus_mod_id: 4598,
    };
  }

  function getTabMeta(tabName) {
    const g = activeGame();
    if (tabName === "setup") {
      return {
        title: "Setup & Health",
        subtitle: `${g.display_name} Linux installation & modding readiness diagnostics`,
      };
    }
    if (tabName === "nexus") {
      return {
        title: "Nexus Mods",
        subtitle: `API authentication, mod lookup, NXM links, and trending ${g.display_name} mods`,
      };
    }
    if (tabName === "collections") {
      return {
        title: "Nexus Collections",
        subtitle: `Browse and 1-click install curated ${g.display_name} mod lists (Nexus Premium)`,
      };
    }
    if (tabName === "plugins") {
      const ptxt = g.plugins_txt_name || "plugins.txt";
      const exts = g.supports_esl ? ".esm / .esl / .esp" : ".esm / .esp";
      return {
        title: "Plugins (Load Order)",
        subtitle: `Inspect ${exts} masters and sync ${ptxt} inside Proton`,
      };
    }
    return TAB_META[tabName] || TAB_META.setup;
  }

  function applyGameBranding() {
    const g = activeGame();
    const gName = g.display_name || "Fallout 4";
    const gShort = g.short_name || "FO4";
    const seName = g.se_name || "F4SE";
    const seFull = g.se_full_name || "Script Extender";
    const folder = (g.steam_folder_names && g.steam_folder_names[0]) || gName;
    const appId = g.primary_steam_app_id || "377160";
    const prefsName = g.prefs_ini_name || "Fallout4Prefs.ini";
    const ptxtName = g.plugins_txt_name || "plugins.txt";
    const domain = g.nexus_domain || "fallout4";
    const exId = g.example_nexus_mod_id || 4598;

    document.title = `VaultLink — ${gName} Mod Manager`;
    if ($("brand-game-short")) $("brand-game-short").textContent = gShort;
    const meta = getTabMeta(state.activeTab);
    if ($("topbar-title")) $("topbar-title").textContent = meta.title;
    if ($("topbar-subtitle")) $("topbar-subtitle").textContent = meta.subtitle;

    if ($("pill-game-profile")) {
      $("pill-game-profile").title = `Detected ${gName} runtime, DLCs, and Creation Club status`;
    }

    if ($("btn-launch-f4se-top-label")) $("btn-launch-f4se-top-label").textContent = `Launch ${seName}`;
    if ($("btn-launch-f4se-card-label")) $("btn-launch-f4se-card-label").textContent = `Launch via ${seName}`;
    if ($("btn-f4se-uninstall")) $("btn-f4se-uninstall").textContent = `Uninstall ${seName}`;
    if ($("btn-f4se-install-official-label")) $("btn-f4se-install-official-label").textContent = `Auto-Install ${seName}`;
    if ($("f4se-release-select")) {
      $("f4se-release-select").setAttribute("aria-label", `Select official ${seName} release`);
    }

    if ($("setup-card-title")) $("setup-card-title").textContent = `${gName} Installation & Proton Prefix`;
    if ($("setup-card-subtitle")) $("setup-card-subtitle").textContent = `Point VaultLink to your Steam/Heroic ${gName} folder and Proton compatdata prefix.`;
    if ($("label-setup-install-path")) $("label-setup-install-path").textContent = `${gName} Install Directory`;
    if ($("setup-install-path")) $("setup-install-path").placeholder = `/home/user/.local/share/Steam/steamapps/common/${folder}`;
    if ($("btn-browse-setup-install")) $("btn-browse-setup-install").dataset.title = `Select ${gName} Install Directory`;
    if ($("setup-proton-prefix")) $("setup-proton-prefix").placeholder = `/home/user/.local/share/Steam/steamapps/compatdata/${appId}/pfx`;

    if ($("se-card-title")) $("se-card-title").textContent = `${seName} — ${seFull}`;
    if ($("se-card-subtitle")) $("se-card-subtitle").textContent = `Install ${seName} into your ${gName} root directory and configure Steam Proton launching.`;
    if ($("se-stat-exe-label")) $("se-stat-exe-label").textContent = `Detected ${g.exe_name}`;
    if ($("se-stat-dll-label")) $("se-stat-dll-label").textContent = `Installed ${seName} DLL(s)`;

    const shimRow = $("f4se-steam-shim-row");
    const shimCb = $("f4se-install-enable-shim");
    const shimCbLabel = shimCb ? shimCb.closest("label") : null;
    if (g.se_supports_launcher_shim && g.launcher_exe_name) {
      if (shimRow) shimRow.classList.remove("hidden");
      if (shimCbLabel) shimCbLabel.classList.remove("hidden");
      if ($("se-shim-title")) {
        $("se-shim-title").innerHTML = `Launch ${escapeHtml(seName)} via Steam Play (Swap <code class="mono">${escapeHtml(g.launcher_exe_name)}</code>)`;
      }
      if ($("se-shim-desc")) {
        $("se-shim-desc").innerHTML = `Replaces <code class="mono">${escapeHtml(g.launcher_exe_name)}</code> with <code class="mono">${escapeHtml(g.se_loader_exe)}</code> so Steam's Play button launches ${escapeHtml(seName)} directly. Your original <code class="mono">${escapeHtml(g.launcher_exe_name)}</code> is safely backed up as <code class="mono">.vaultlink.bak</code> and restored on toggle-off.`;
      }
    } else {
      if (shimRow) shimRow.classList.add("hidden");
      if (shimCbLabel) shimCbLabel.classList.add("hidden");
      if (shimCb) shimCb.checked = false;
    }
    if ($("se-launch-opt-label")) {
      const prefixLabel = g.se_supports_launcher_shim ? "Alternative: Non-Destructive Steam Launch Option" : "Required: Steam Launch Option (No Launcher Exe)";
      $("se-launch-opt-label").innerHTML = `${prefixLabel} <span class="muted">(Steam → ${escapeHtml(gName)} → Properties → Launch Options)</span>`;
    }

    const sLink = $("f4se-silverlock-link");
    if (sLink) {
      const url = safeUrl(g.se_silverlock_url || "");
      if (url) {
        sLink.href = url;
        try {
          const parsed = new URL(url);
          sLink.textContent = `${parsed.hostname} ↗`;
        } catch (_e) {
          sLink.textContent = `${seName} Official ↗`;
        }
        sLink.classList.remove("hidden");
      } else {
        sLink.classList.add("hidden");
      }
    }

    const nxSeBtn = $("btn-f4se-nexus-lookup");
    if (nxSeBtn) {
      if (g.se_nexus_mod_id) {
        nxSeBtn.textContent = `Lookup ${seName} on Nexus (#${g.se_nexus_mod_id})`;
        nxSeBtn.classList.remove("hidden");
      } else {
        nxSeBtn.classList.add("hidden");
      }
    }

    if ($("display-card-subtitle")) {
      $("display-card-subtitle").innerHTML = `Configure ${escapeHtml(gName)} resolution and fullscreen/borderless mode directly in <code class="mono">${escapeHtml(prefsName)}</code>.`;
    }
    if ($("health-summary-subtitle")) {
      $("health-summary-subtitle").textContent = `Verifying ${gName} executable, INI setup, Proton prefix, and Linux modding tools.`;
    }

    if ($("mods-deploy-banner-text")) {
      $("mods-deploy-banner-text").innerHTML = `<strong>Deployment needed:</strong> Your staged mod list or priority order has unapplied changes. Deploy to sync <code class="mono">Data/</code> and <code class="mono">${escapeHtml(ptxtName)}</code>.`;
    }
    if ($("btn-mods-check-deps")) {
      $("btn-mods-check-deps").title = `Audit all enabled mods for missing plugin masters, ${seName}, DLCs, and Nexus requirements`;
    }

    if ($("nexus-auth-subtitle")) {
      $("nexus-auth-subtitle").innerHTML = `Authenticate with your Personal API Key to browse ${escapeHtml(gName)} mods, inspect files, and download directly or via <code class="mono">nxm://</code> links.`;
    }
    if ($("nexus-lookup-subtitle")) {
      $("nexus-lookup-subtitle").innerHTML = `Paste any ${escapeHtml(gName)} Nexus URL, numeric mod ID (e.g. <code class="mono">${escapeHtml(String(exId))}</code>), or an <code class="mono">nxm://</code> Mod Manager link.`;
    }
    if ($("nexus-lookup-input")) {
      $("nexus-lookup-input").placeholder = `https://www.nexusmods.com/${domain}/mods/${exId}  or  ${exId}  or  nxm://${domain}/...`;
    }
    if ($("nexus-trending-title")) $("nexus-trending-title").textContent = `Trending ${gName} Mods`;
    if ($("collections-lookup-subtitle")) {
      $("collections-lookup-subtitle").innerHTML = `Paste any ${escapeHtml(gName)} Nexus Collection URL, slug, or <code class="mono">nxm://</code> collection link.`;
    }
    if ($("collections-lookup-input")) {
      $("collections-lookup-input").placeholder = `https://www.nexusmods.com/games/${domain}/collections/<slug>  or  nxm://${domain}/collections/...`;
    }
    if ($("collections-browse-title")) {
      $("collections-browse-title").textContent = `Browse ${gName} Collections`;
    }

    if ($("plugins-card-subtitle")) {
      $("plugins-card-subtitle").innerHTML = `Manage active plugins and write ${escapeHtml(gName)}'s <code class="mono">${escapeHtml(ptxtName)}</code> and <code class="mono">loadorder.txt</code>.`;
    }
    if ($("btn-plugins-loot-update")) {
      $("btn-plugins-loot-update").title = `Download latest community ${gName} LOOT masterlist`;
    }
    if ($("btn-plugins-autosort")) {
      $("btn-plugins-autosort").title = `Auto-sort plugins using TES4 masters, LOOT rules, and ${gShort} heuristics`;
    }
    if ($("plugins-txt-label")) $("plugins-txt-label").textContent = `${ptxtName} Path`;
    if ($("plugins-lock-label")) {
      $("plugins-lock-label").title = `Sets chmod 444 on ${ptxtName} to prevent ${gName} from resetting your load order`;
    }
    if ($("plugins-unsaved-text")) {
      $("plugins-unsaved-text").innerHTML = `You have unsaved load order changes. Click <strong>Save Load Order</strong> to write <code class="mono">${escapeHtml(ptxtName)}</code>.`;
    }
    if ($("plugins-empty-desc")) {
      $("plugins-empty-desc").textContent = `Configure your ${gName} installation directory in Setup & Health and deploy mods to manage plugins.`;
    }
    if ($("plugins-light-stat")) $("plugins-light-stat").classList.toggle("hidden", !g.supports_esl);
    if ($("plugins-medium-stat")) $("plugins-medium-stat").classList.toggle("hidden", !g.supports_medium_masters);

    if ($("label-cfg-install-path")) $("label-cfg-install-path").textContent = `${gName} Install Path`;
    if ($("btn-browse-cfg-install")) $("btn-browse-cfg-install").dataset.title = `Select ${gName} Install Path`;
    if ($("settings-deploy-subtitle")) {
      $("settings-deploy-subtitle").innerHTML = `Control how staged mod files are linked into ${escapeHtml(gName)}'s <code class="mono">Data/</code> directory.`;
    }
    if ($("settings-lock-plugins-title")) {
      $("settings-lock-plugins-title").innerHTML = `Lock <code class="mono">${escapeHtml(ptxtName)}</code> Read-Only`;
    }
  }

  function renderGameSwitcher() {
    const g = activeGame();
    const nameEl = $("game-switcher-name");
    const dotEl = $("game-switcher-dot");
    const listEl = $("game-switcher-list") || $("game-switcher-menu");
    if (nameEl) nameEl.textContent = g.display_name || "Fallout 4";

    const gamesList = Array.isArray(state.games) && state.games.length > 0 ? state.games : [g];
    const activeEntry = gamesList.find((item) => item.id === g.id) || g;
    if (dotEl) {
      dotEl.className = `game-status-dot ${
        activeEntry.valid_install ? "dot-ok" : activeEntry.configured ? "dot-warn" : ""
      }`;
    }

    if (listEl) {
      listEl.innerHTML = gamesList
        .map((item) => {
          const dotCls = item.valid_install ? "dot-ok" : item.configured ? "dot-warn" : "";
          const modMeta = item.mods_count > 0 ? `${item.mods_count} mod${item.mods_count === 1 ? "" : "s"}` : item.valid_install ? "Ready" : "";
          return `
            <button
              class="game-switcher-item ${item.id === g.id ? "active" : ""}"
              type="button"
              role="option"
              aria-selected="${item.id === g.id ? "true" : "false"}"
              data-switch-game="${escapeHtml(item.id)}"
            >
              <span class="game-status-dot ${dotCls}"></span>
              <span class="game-switcher-item-name">${escapeHtml(item.display_name)}</span>
              ${modMeta ? `<span class="game-switcher-item-meta mono">${escapeHtml(modMeta)}</span>` : ""}
            </button>
          `;
        })
        .join("");
    }
  }

  function closeGameSwitcherMenu() {
    const btn = $("game-switcher-btn");
    const menu = $("game-switcher-menu");
    if (menu) menu.classList.add("hidden");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  // ================= SCAN ALL BETHESDA GAMES MODAL =================

  function openGamesScanModal() {
    closeGameSwitcherMenu();
    state.gamesScanModal.open = true;
    $("modal-games-scan").classList.remove("hidden");
    scanAllBethesdaGames();
  }

  function closeGamesScanModal() {
    $("modal-games-scan").classList.add("hidden");
    state.gamesScanModal.open = false;
  }

  async function scanAllBethesdaGames() {
    const listEl = $("games-scan-list");
    const summaryEl = $("games-scan-summary");
    const autoBtn = $("btn-games-auto-configure");
    const refreshBtn = $("btn-games-scan-refresh");

    state.gamesScanModal.loading = true;
    if (summaryEl) summaryEl.textContent = "Scanning Steam, Flatpak Steam, Heroic, and Proton libraries...";
    if (listEl) listEl.innerHTML = `<div class="empty-inline muted">Scanning all supported Bethesda games...</div>`;
    if (autoBtn) autoBtn.disabled = true;
    setButtonLoading(refreshBtn, true, "Scanning...");

    try {
      const data = await apiFetch("/api/games?discover=1");
      const games = Array.isArray(data.games) ? data.games : [];
      state.gamesScanModal.games = games;
      if (games.length > 0) {
        state.games = games;
        renderGameSwitcher();
      }
      renderGamesScanModal();
    } catch (err) {
      if (summaryEl) summaryEl.textContent = "Scan failed.";
      if (listEl) {
        listEl.innerHTML = `<div class="empty-inline" style="color:var(--crimson);">${escapeHtml(err.message)}</div>`;
      }
      toast("Scan All Games Failed", err.message, "error");
    } finally {
      state.gamesScanModal.loading = false;
      setButtonLoading(refreshBtn, false);
    }
  }

  function renderGamesScanModal() {
    const listEl = $("games-scan-list");
    const summaryEl = $("games-scan-summary");
    const autoBtn = $("btn-games-auto-configure");
    if (!listEl) return;

    const games = Array.isArray(state.gamesScanModal.games) ? state.gamesScanModal.games : [];
    const configuredCount = games.filter((g) => g.valid_install).length;
    const newlyDetected = games.filter(
      (g) => !g.valid_install && Array.isArray(g.discovered_installs) && g.discovered_installs.length > 0
    );
    const totalDetected = games.filter(
      (g) => g.valid_install || (Array.isArray(g.discovered_installs) && g.discovered_installs.length > 0)
    ).length;

    if (summaryEl) {
      summaryEl.textContent = `${configuredCount} configured · ${newlyDetected.length} newly detected · ${totalDetected} of ${games.length} Bethesda games found.`;
    }
    if (autoBtn && !autoBtn.dataset.origHtml) {
      autoBtn.disabled = newlyDetected.length === 0;
      autoBtn.textContent =
        newlyDetected.length > 0
          ? `Configure All Detected (${newlyDetected.length})`
          : "All Detected Games Configured";
    }

    if (games.length === 0) {
      listEl.innerHTML = `<div class="empty-inline muted">No games returned from server.</div>`;
      return;
    }

    listEl.innerHTML = games
      .map((g) => {
        const isActive = Boolean(g.active || g.id === state.activeGameId);
        const discovered = Array.isArray(g.discovered_installs) ? g.discovered_installs : [];
        const hasValid = Boolean(g.valid_install);
        const isDetected = !hasValid && discovered.length > 0;
        const statusBadge = hasValid
          ? `<span class="pill pill-ok">Configured</span>`
          : isDetected
            ? `<span class="pill pill-blue">Detected</span>`
            : g.configured
              ? `<span class="pill pill-warn">Invalid Path</span>`
              : `<span class="pill pill-muted">Not Found</span>`;

        const pathsRows = [];
        if (g.install_path) {
          pathsRows.push(`
            <div class="game-scan-path-row">
              <div class="game-scan-path-head">
                <span class="pill ${hasValid ? "pill-ok" : "pill-warn"}">Configured Path</span>
              </div>
              <div class="mono truncate" title="${escapeHtml(g.install_path)}">${escapeHtml(g.install_path)}</div>
              ${
                g.proton_prefix
                  ? `<div class="muted truncate" title="${escapeHtml(g.proton_prefix)}">Proton: <span class="mono">${escapeHtml(g.proton_prefix)}</span></div>`
                  : ""
              }
            </div>
          `);
        }

        for (const inst of discovered) {
          if (g.install_path && inst.install_path === g.install_path) continue;
          pathsRows.push(`
            <div class="game-scan-path-row">
              <div class="game-scan-path-head">
                <span class="pill pill-blue">${escapeHtml(inst.source || "Detected")}</span>
                ${inst.version && inst.version !== "unknown" ? `<span class="pill pill-muted mono">v${escapeHtml(inst.version)}</span>` : ""}
              </div>
              <div class="mono truncate" title="${escapeHtml(inst.install_path || "")}">${escapeHtml(inst.install_path || "")}</div>
              ${
                inst.proton_prefix
                  ? `<div class="muted truncate" title="${escapeHtml(inst.proton_prefix)}">Proton: <span class="mono">${escapeHtml(inst.proton_prefix)}</span></div>`
                  : ""
              }
            </div>
          `);
        }

        const modMeta = Number(g.mods_count || 0) > 0
          ? `<span class="pill pill-muted mono">${Number(g.mods_count)} mod${Number(g.mods_count) === 1 ? "" : "s"}</span>`
          : "";

        return `
          <div class="game-scan-card ${isActive ? "is-active" : isDetected ? "is-detected" : ""}">
            <div class="game-scan-card-top">
              <div class="game-scan-title-row">
                <span class="game-status-dot ${hasValid ? "dot-ok" : isDetected || g.configured ? "dot-warn" : ""}"></span>
                <span class="game-scan-name">${escapeHtml(g.display_name || g.id)}</span>
                ${statusBadge}
                ${isActive ? `<span class="pill pill-ok">ACTIVE</span>` : ""}
                ${modMeta}
              </div>
              <div class="btn-group">
                ${
                  isDetected
                    ? `<button type="button" class="btn btn-secondary btn-xs btn-scan-configure-one" data-game-id="${escapeHtml(g.id)}">Configure</button>`
                    : ""
                }
                <button type="button" class="btn ${isActive ? "btn-secondary" : "btn-primary"} btn-xs btn-scan-switch-game" data-game-id="${escapeHtml(g.id)}" ${isActive ? "disabled" : ""}>${isActive ? "Current" : "Switch"}</button>
              </div>
            </div>
            ${
              pathsRows.length > 0
                ? `<div class="game-scan-paths">${pathsRows.join("")}</div>`
                : `<div class="muted small">Not detected in Steam, Flatpak Steam, or Heroic libraries. Switch to this game to browse manually.</div>`
            }
          </div>
        `;
      })
      .join("");
  }

  async function autoConfigureGames(gameIds = null, triggerBtn = null) {
    const btn = triggerBtn || $("btn-games-auto-configure");
    setButtonLoading(btn, true, "Configuring...");
    try {
      const body = { overwrite: false };
      if (Array.isArray(gameIds) && gameIds.length > 0) {
        body.game_ids = gameIds;
      }
      const data = await apiFetch("/api/games/auto-configure", {
        method: "POST",
        body,
      });
      if (Array.isArray(data.games)) {
        state.games = data.games;
        renderGameSwitcher();
      }
      const count = Number(data.configured_count || 0);
      const names = Array.isArray(data.configured_games)
        ? data.configured_games
            .map((item) => (typeof item === "string" ? item : item && (item.display_name || item.name || item.id)))
            .filter(Boolean)
        : [];
      if (count > 0) {
        toast(
          "Games Configured",
          `Configured ${count} game(s)${names.length ? `: ${names.join(", ")}` : ""}.`,
          "ok",
          5000
        );
      } else {
        toast("No Changes Needed", "All detected Bethesda games are already configured.", "info");
      }
      await Promise.allSettled([loadStatus(), scanAllBethesdaGames()]);
    } catch (err) {
      toast("Auto-Configure Failed", err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function switchGame(gameId, { silent = false } = {}) {
    closeGameSwitcherMenu();
    if (!gameId || gameId === state.activeGameId) return;
    try {
      const data = await apiFetch("/api/games/select", {
        method: "POST",
        body: { game_id: gameId },
      });
      state.activeGameId = data.active_game || gameId;
      state.activeGame = data.game || state.activeGame;
      state.games = Array.isArray(data.games) ? data.games : state.games;
      state.status = data;
      state.config = data.config || {};
      state.health = data.health || null;
      state.f4se = data.f4se || null;
      state.needsDeploy = Boolean(data.needs_deploy);
      state.deployedCount = Number(data.deployed_count || 0);

      // Reset per-game transient UI caches
      state.f4seReleases = [];
      state.f4seReleasesMeta = { loaded: false, live_fetched: false, fetch_error: "", game_runtime: "", recommended: null };
      state.nexusLookup = null;
      state.nexusTrending = [];
      state.nexusTrendingLoaded = false;
      state.collections = [];
      state.collectionsBrowse = [];
      state.collectionsBrowseLoaded = false;
      state.collectionsInspect = null;
      state.collectionsSelectedKeys = new Set();
      state.collectionsExpandedIds = new Set();
      state.collectionsItemFilter = {};
      state.collectionsItemSearch = {};
      state.collectionsItemLimit = {};
      state.pluginsDirty = false;
      if ($("discover-results")) $("discover-results").classList.add("hidden");
      if ($("nexus-lookup-result")) $("nexus-lookup-result").classList.add("hidden");
      if ($("collections-inspect-result")) $("collections-inspect-result").classList.add("hidden");
      if ($("collections-lookup-input")) $("collections-lookup-input").value = "";
      if ($("collections-revision-input")) $("collections-revision-input").value = "";
      if ($("collections-browse-search")) $("collections-browse-search").value = "";
      showF4seActionNotice("");

      applyGameBranding();
      renderGameSwitcher();
      applyStatusUI();
      renderHealth();
      renderF4se();
      renderF4seReleases();
      renderCollectionsPremiumBanner();
      populateSetupInputs();
      populateSettingsForm();

      await Promise.allSettled([
        loadMods(),
        loadDownloads(),
        loadCollections(),
        loadPlugins(),
        loadDisplaySettings(false),
        loadF4seReleases(false),
      ]);
      if (state.activeTab === "nexus" && state.config.has_nexus_api_key) {
        loadNexusTrending(false);
      }
      if (state.activeTab === "collections") {
        loadBrowseCollections({ reset: true, showFeedback: false });
      }
      applyStatusUI();
      renderGameSwitcher();

      if (!silent) {
        toast("Switched Game", `Now managing ${activeGame().display_name}.`, "ok", 3000);
      }
    } catch (err) {
      toast("Game Switch Failed", err.message, "error");
    }
  }

  // ================= NAVIGATION & GLOBAL STATUS =================

  function switchTab(tabName) {
    if (!TAB_META[tabName]) return;
    state.activeTab = tabName;

    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });

    const meta = getTabMeta(tabName);
    $("topbar-title").textContent = meta.title;
    $("topbar-subtitle").textContent = meta.subtitle;

    if (tabName === "setup") {
      loadHealth();
      loadF4seStatus();
      updateF4seInstallButtonState();
    } else if (tabName === "mods") {
      loadMods();
    } else if (tabName === "downloads") {
      loadDownloads();
    } else if (tabName === "plugins") {
      if (!state.pluginsDirty) {
        loadPlugins();
      }
    } else if (tabName === "settings") {
      populateSettingsForm();
    } else if (tabName === "nexus") {
      renderNexusAuth();
      if (state.config.has_nexus_api_key && !state.nexusTrendingLoaded) {
        loadNexusTrending(false);
      }
    } else if (tabName === "collections") {
      renderCollectionsPremiumBanner();
      renderCollectionsToolsBanner();
      loadCollections();
      if (!state.collectionsBrowseLoaded) {
        loadBrowseCollections({ reset: true, showFeedback: false });
      }
    }
  }

  async function loadStatus() {
    try {
      const data = await apiFetch("/api/status");
      state.status = data;
      if (data.active_game) state.activeGameId = data.active_game;
      if (data.game) state.activeGame = data.game;
      if (Array.isArray(data.games)) state.games = data.games;
      state.config = data.config || state.config;
      state.health = data.health || state.health;
      if (data.f4se) {
        state.f4se = data.f4se;
      }
      state.archiveTools = data.archive_tools || {};
      if (data.rate_limits) {
        state.rateLimits = data.rate_limits;
      }
      state.needsDeploy = Boolean(data.needs_deploy);
      state.deployedCount = Number(data.deployed_count || 0);

      applyGameBranding();
      renderGameSwitcher();
      applyStatusUI();
      renderHealth();
      renderF4se();
      renderNexusAuth();
      renderArchiveTools();
      renderCollectionsToolsBanner();
      populateSetupInputs();
      populateSettingsForm();
    } catch (err) {
      toast("Connection Error", err.message, "error");
    }
  }

  function applyStatusUI() {
    const st = state.status || {};
    if (st.version) {
      $("app-version").textContent = `v${st.version}`;
    }

    // Sidebar footer
    const method = (state.config && state.config.deploy_method) || "symlink";
    $("sidebar-deploy-method").textContent = method;
    $("sidebar-deployed-count").textContent = String(state.deployedCount);

    // Health badges & topbar install pill
    const h = state.health;
    const setupBadge = $("badge-setup");
    const installPill = $("pill-install-status");
    const installText = $("pill-install-text");

    if (h) {
      const gShort = activeGame().short_name || "FO4";
      const issues = Number(h.error_count || 0) + Number(h.warn_count || 0);
      if (h.ready && issues === 0) {
        setupBadge.textContent = "READY";
        setupBadge.className = "nav-badge badge-ok";
        installPill.className = "status-pill status-ok";
        installText.textContent = `${gShort} Ready`;
      } else if (Number(h.error_count || 0) > 0) {
        setupBadge.textContent = `${h.error_count} ERR`;
        setupBadge.className = "nav-badge badge-err";
        installPill.className = "status-pill status-err";
        installText.textContent = "Needs Setup";
      } else {
        setupBadge.textContent = `${issues} WARN`;
        setupBadge.className = "nav-badge badge-warn";
        installPill.className = "status-pill status-warn";
        installText.textContent = h.ready ? "Ready (Warnings)" : "Needs Setup";
      }
    }

    // Mods badge & live active profile mod count
    const enabledCount = st.enabled_mods_count ?? state.mods.filter((m) => m.enabled).length;
    const totalMods = st.mods_count ?? state.mods.length;
    const modsBadge = $("badge-mods");
    modsBadge.textContent = `${enabledCount}/${totalMods}`;
    modsBadge.className = `nav-badge mono ${state.needsDeploy ? "badge-warn" : ""}`;

    // Downloads badge
    const activeDls =
      state.downloads.length > 0
        ? state.downloads.filter((d) => d.status === "downloading" || d.status === "queued").length
        : Number(st.downloads_active || 0);
    const dlBadge = $("badge-downloads");
    if (activeDls > 0) {
      dlBadge.textContent = `${activeDls} ↓`;
      dlBadge.className = "nav-badge mono badge-warn badge-pulse";
    } else {
      const readyCount = state.localArchives.length;
      dlBadge.textContent = String(readyCount);
      dlBadge.className = "nav-badge mono";
    }

    // Game profile topbar pill (active game version + DLC/CC status)
    const profilePill = $("pill-game-profile");
    const profileText = $("pill-game-profile-text");
    if (profilePill && profileText) {
      const g = activeGame();
      const gi = (state.health && state.health.game_info) || {};
      const verRaw = gi.version && gi.version !== "unknown" ? String(gi.version) : "";
      const shortVer = verRaw ? verRaw.split(".").slice(0, 3).join(".") : "";
      const hasInstall = Boolean(state.config && state.config.install_path);
      if (hasInstall && (shortVer || gi.next_gen_cc_count > 0 || gi.dlc_count > 0)) {
        const ccTotal = Number(gi.next_gen_cc_total || 0);
        const ccTag = gi.bundled_cc_label || g.bundled_cc_label || "";
        const suffix =
          ccTotal > 0 && ccTag
            ? gi.has_next_gen_cc
              ? `${ccTag} ✓`
              : `No ${ccTag}`
            : Number(gi.dlc_total || 0) > 0
              ? `DLC ${Number(gi.dlc_count || 0)}/${Number(gi.dlc_total || 0)}`
              : "";
        profileText.textContent = shortVer
          ? suffix
            ? `${g.short_name} ${shortVer} · ${suffix}`
            : `${g.short_name} ${shortVer}`
          : suffix || g.short_name;
        profilePill.className = `status-pill mono ${gi.has_next_gen_cc || (ccTotal === 0 && shortVer) ? "status-ok" : "status-muted"}`;
        const parts = [];
        if (gi.edition && gi.edition !== "Unknown") parts.push(`Edition: ${gi.edition}`);
        if (verRaw) parts.push(`Version: ${verRaw}`);
        if (Number(gi.dlc_total || 0) > 0) {
          parts.push(`DLCs: ${Number(gi.dlc_count || 0)}/${Number(gi.dlc_total || 0)}`);
        }
        if (ccTotal > 0 && ccTag) {
          parts.push(`${ccTag}: ${Number(gi.next_gen_cc_count || 0)}/${ccTotal} (${gi.has_next_gen_cc ? "Installed" : "Not detected"})`);
        }
        if (gi.f4se_installed) {
          parts.push(`${g.se_name || "SE"}: ${gi.f4se_version ? "v" + gi.f4se_version : "Installed"}`);
        }
        profilePill.title = parts.join(" | ");
        profilePill.classList.remove("hidden");
      } else {
        profilePill.classList.add("hidden");
      }
    }

    // Nexus badge & topbar pill
    const user = state.config && state.config.nexus_user;
    const hasKey = Boolean(state.config && state.config.has_nexus_api_key);
    const nexusPill = $("pill-nexus-status");
    const nexusPillText = $("pill-nexus-text");
    const nexusBadge = $("badge-nexus");

    if (hasKey && user && (user.name || user.username)) {
      const uname = user.name || user.username;
      const isPrem = Boolean(user.is_premium);
      nexusPill.className = `status-pill ${isPrem ? "status-warn" : "status-ok"}`;
      nexusPillText.textContent = `${uname} · ${isPrem ? "PREMIUM" : "FREE"}`;
      nexusBadge.textContent = isPrem ? "PRO" : "ON";
      nexusBadge.className = `nav-badge ${isPrem ? "badge-warn" : "badge-ok"}`;
    } else {
      nexusPill.className = "status-pill status-muted";
      nexusPillText.textContent = "Connect Nexus";
      nexusBadge.textContent = "OFF";
      nexusBadge.className = "nav-badge";
    }

    // Collections sidebar badge
    const collBadge = $("badge-collections");
    if (collBadge) {
      const runningColl = state.collections.find((c) => c.is_running || c.status === "running");
      if (runningColl) {
        const done = Number(runningColl.processed_mods || 0);
        const tot = Number(runningColl.total_mods || 0);
        collBadge.textContent = tot > 0 ? `${done}/${tot}` : "RUN";
        collBadge.className = "nav-badge mono badge-warn badge-pulse";
      } else if (state.collections.length > 0) {
        collBadge.textContent = String(state.collections.length);
        collBadge.className = "nav-badge mono badge-ok";
      } else {
        const isPrem = Boolean(hasKey && user && user.is_premium);
        collBadge.textContent = "PRO";
        collBadge.className = `nav-badge mono ${isPrem ? "badge-warn" : ""}`;
      }
    }

    // Deploy button pulse
    const topDeployBtn = $("btn-top-deploy");
    const topDeployDot = $("top-deploy-badge");
    const modsDeployBtn = $("btn-mods-deploy");
    const banner = $("mods-deploy-banner");

    if (topDeployBtn) {
      topDeployBtn.classList.toggle("needs-deploy", state.needsDeploy);
    }
    if (topDeployDot) {
      topDeployDot.classList.toggle("hidden", !state.needsDeploy);
    }
    if (modsDeployBtn) {
      modsDeployBtn.classList.toggle("btn-amber", state.needsDeploy);
      modsDeployBtn.classList.toggle("btn-primary", !state.needsDeploy);
    }
    if (banner) {
      banner.classList.toggle("hidden", !state.needsDeploy);
    }
  }

  // ================= TAB 1: SETUP & HEALTH =================

  function populateSetupInputs() {
    const cfg = state.config || {};
    const inst = $("setup-install-path");
    const pfx = $("setup-proton-prefix");
    if (inst && document.activeElement !== inst) {
      inst.value = cfg.install_path || "";
    }
    if (pfx && document.activeElement !== pfx) {
      pfx.value = cfg.proton_prefix || "";
    }
  }

  async function loadHealth() {
    try {
      const h = await apiFetch("/api/health");
      state.health = h;
      renderHealth();
      applyStatusUI();
    } catch (err) {
      toast("Health Check Failed", err.message, "error");
    }
  }

  function formatCheckDetails(details) {
    if (!details) return "";
    if (typeof details === "string") return details;
    if (Array.isArray(details)) return details.map((x) => String(x)).join("\n");
    if (typeof details === "object") {
      return Object.entries(details)
        .filter(([, v]) => v !== null && v !== undefined && v !== "")
        .map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`)
        .join("\n");
    }
    return String(details);
  }

  function renderHealth() {
    const h = state.health;
    if (!h) return;

    const total = Number(h.total || (h.checks ? h.checks.length : 0));
    const okCount = Number(h.ok_count || 0);
    const warnCount = Number(h.warn_count || 0);
    const errCount = Number(h.error_count || 0);
    const pct = total > 0 ? Math.round((okCount / total) * 100) : 0;

    $("health-progress-label").textContent = `${okCount} / ${total} checks passing (${pct}%)`;
    $("health-ok-count").textContent = `${okCount} OK`;
    $("health-warn-count").textContent = `${warnCount} Warn`;
    $("health-err-count").textContent = `${errCount} Error`;

    const fill = $("health-progress-fill");
    fill.style.width = `${pct}%`;
    fill.className = `progress-fill ${errCount > 0 ? "has-err" : warnCount > 0 ? "has-warn" : ""}`;

    // Game info pills
    const g = activeGame();
    const metaStrip = $("setup-game-meta");
    const gi = h.game_info || {};
    const metaPills = [];
    if (gi.edition && gi.edition !== "Unknown") {
      metaPills.push(`<span class="pill pill-ok">${escapeHtml(gi.edition)}</span>`);
    }
    if (gi.version && gi.version !== "unknown") {
      metaPills.push(`<span class="pill pill-muted mono">v${escapeHtml(gi.version)}</span>`);
    }
    if (gi.version && gi.version !== "unknown") {
      const dlcCount = Number(gi.dlc_count ?? 0);
      const dlcTotal = Number(gi.dlc_total ?? g.dlc_total ?? 0);
      if (dlcTotal > 0) {
        metaPills.push(
          dlcCount === dlcTotal
            ? `<span class="pill pill-ok">All ${dlcTotal} DLCs</span>`
            : `<span class="pill pill-muted">DLCs ${dlcCount}/${dlcTotal}</span>`
        );
      }
      const ngCount = Number(gi.next_gen_cc_count ?? 0);
      const ngTotal = Number(gi.next_gen_cc_total ?? 0);
      if (ngTotal > 0) {
        const ccLabel = gi.bundled_cc_label || g.bundled_cc_label || "Creation Club Bundle";
        metaPills.push(
          gi.has_next_gen_cc
            ? `<span class="pill pill-ok" title="${escapeHtml(ccLabel)} detected (${ngCount}/${ngTotal} CC plugins)">${escapeHtml(ccLabel)} ✓ (${ngCount}/${ngTotal})</span>`
            : `<span class="pill pill-muted" title="${escapeHtml(ccLabel)} plugins not detected in Data/">No ${escapeHtml(ccLabel)}</span>`
        );
      }
    }
    if (gi.f4se_installed !== undefined) {
      const seLabel = gi.se_name || g.se_name || "Script Extender";
      metaPills.push(
        gi.f4se_installed
          ? `<span class="pill pill-blue">${escapeHtml(seLabel)} ${gi.f4se_version ? escapeHtml("v" + gi.f4se_version) : "Detected"}</span>`
          : `<span class="pill pill-muted">${escapeHtml(seLabel)} Not Found</span>`
      );
    }
    if (gi.laa_4gb_patched === true) {
      metaPills.push(`<span class="pill pill-ok" title="LARGE_ADDRESS_AWARE PE flag enabled">4GB Patched ✓</span>`);
    } else if (gi.laa_4gb_patched === false) {
      metaPills.push(`<span class="pill pill-warn" title="Executable is limited to 2 GB RAM — apply 4GB Patcher">2GB Unpatched</span>`);
    }
    metaStrip.innerHTML = metaPills.join("");

    // Fix all button state
    const checks = Array.isArray(h.checks) ? h.checks : [];
    const fixableCount = checks.filter((c) => c.fixable && c.status !== "ok").length;
    const fixAllBtn = $("btn-health-fix-all");
    fixAllBtn.disabled = fixableCount === 0;
    fixAllBtn.title =
      fixableCount > 0
        ? `Automatically resolve ${fixableCount} fixable issue(s)`
        : "No automatically fixable issues remaining";

    // Checklist rows
    const listEl = $("health-checklist");
    if (checks.length === 0) {
      listEl.innerHTML = `<div class="empty-inline muted">No diagnostic checks available yet.</div>`;
    } else {
      listEl.innerHTML = checks
        .map((c) => {
          const st = String(c.status || "warn").toLowerCase();
          const iconClass = st === "ok" ? "ok" : st === "error" || st === "fail" ? "err" : st === "info" ? "info" : "warn";
          const iconGlyph = st === "ok" ? "✓" : st === "error" || st === "fail" ? "✕" : st === "info" ? "i" : "!";
          const pillClass = st === "ok" ? "pill-ok" : st === "error" || st === "fail" ? "pill-err" : st === "info" ? "pill-blue" : "pill-warn";
          const detailStr = formatCheckDetails(c.details);
          const showFix = Boolean(c.fixable && st !== "ok");
          return `
            <div class="check-row status-${escapeHtml(st)}">
              <div class="check-main">
                <span class="check-icon ${iconClass}" aria-hidden="true">${iconGlyph}</span>
                <div class="flex-1">
                  <div class="check-title">${escapeHtml(c.title || c.id)}</div>
                  <div class="check-msg">${escapeHtml(c.message || "")}</div>
                  ${detailStr ? `<div class="check-details mono">${escapeHtml(detailStr)}</div>` : ""}
                </div>
              </div>
              ${
                showFix
                  ? `<button class="btn btn-amber btn-sm btn-fix-check" data-check-id="${escapeHtml(c.id)}" type="button">${escapeHtml(c.fix_label || "Fix")}</button>`
                  : `<span class="pill ${pillClass}">${escapeHtml(st.toUpperCase())}</span>`
              }
            </div>
          `;
        })
        .join("");
    }

    // Resolved paths
    const rp = h.resolved_paths || {};
    const rpEntries = Object.entries(rp).filter(([, v]) => v);
    const rpGrid = $("resolved-paths-grid");
    if (rpEntries.length > 0) {
      rpGrid.innerHTML = rpEntries
        .map(
          ([k, v]) =>
            `<div class="kv-key">${escapeHtml(k)}</div><div class="kv-val">${escapeHtml(String(v))}</div>`
        )
        .join("");
      $("resolved-paths-details").classList.remove("hidden");
    } else {
      $("resolved-paths-details").classList.add("hidden");
    }

    // Update Settings NXM status note if present in checks
    const nxmCheck = checks.find((c) => String(c.id || "").toLowerCase().includes("nxm"));
    if (nxmCheck) {
      const nxmEl = $("settings-nxm-status");
      if (nxmEl) {
        nxmEl.textContent = nxmCheck.message || nxmEl.textContent;
      }
    }
  }

  async function runDiscover() {
    const g = activeGame();
    const gName = g.display_name || "game";
    const exeName = g.exe_name || "game executable";
    const btn = $("btn-discover");
    setButtonLoading(btn, true, "Scanning...");
    try {
      const data = await apiFetch("/api/discover");
      const installs = Array.isArray(data.installs) ? data.installs : [];
      const wrap = $("discover-results");
      if (installs.length === 0) {
        wrap.innerHTML = `
          <div class="alert-banner alert-warn" style="grid-column: 1 / -1;">
            <span>No ${escapeHtml(gName)} installations were automatically found in Steam, Flatpak Steam, or Heroic libraries. Use <strong>Browse</strong> to locate <code class="mono">${escapeHtml(exeName)}</code> manually.</span>
          </div>
        `;
        wrap.classList.remove("hidden");
        toast("Auto-Discover", `No ${gName} installs found automatically.`, "warn");
        return;
      }

      wrap.innerHTML = installs
        .map(
          (inst, idx) => `
          <div class="discover-card">
            <div class="discover-card-top">
              <span class="pill pill-ok">${escapeHtml(inst.source || "Detected")}</span>
              ${inst.version && inst.version !== "unknown" ? `<span class="pill pill-muted mono">v${escapeHtml(inst.version)}</span>` : ""}
            </div>
            <div class="mono small truncate" title="${escapeHtml(inst.install_path)}">${escapeHtml(inst.install_path)}</div>
            <div class="muted small truncate" title="${escapeHtml(inst.proton_prefix || "")}">
              Proton: <span class="mono">${escapeHtml(inst.proton_prefix || "Auto-detect")}</span>
            </div>
            <div style="margin-top:4px;">
              <button class="btn btn-primary btn-xs btn-use-discovered" data-idx="${idx}" type="button">Use This Install</button>
            </div>
          </div>
        `
        )
        .join("");
      wrap.classList.remove("hidden");
      wrap._installs = installs;
      toast("Auto-Discover", `Found ${installs.length} ${gName} installation(s).`, "ok");
    } catch (err) {
      toast("Auto-Discover Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
      updateF4seInstallButtonState();
    }
  }

  async function saveSetupPaths(installPath, protonPrefix, btn) {
    setButtonLoading(btn, true, "Saving...");
    try {
      const data = await apiFetch("/api/config", {
        method: "POST",
        body: {
          install_path: installPath.trim(),
          proton_prefix: protonPrefix.trim(),
        },
      });
      state.config = data.config || state.config;
      state.health = data.health || state.health;
      populateSetupInputs();
      populateSettingsForm();
      renderHealth();
      applyStatusUI();
      loadF4seStatus();
      loadF4seReleases(false);
      loadDisplaySettings(false);
      toast("Paths Saved", `${activeGame().display_name} paths updated and readiness checks re-run.`, "ok");
    } catch (err) {
      toast("Failed to Save Paths", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function runHealthFix(checkId, btn) {
    setButtonLoading(btn, true, "Fixing...");
    try {
      const data = await apiFetch("/api/health/fix", {
        method: "POST",
        body: { check_id: checkId },
      });
      if (data.health) {
        state.health = data.health;
      }
      renderHealth();
      applyStatusUI();

      const appliedCount = Array.isArray(data.applied)
        ? data.applied.length
        : typeof data.applied === "number"
          ? data.applied
          : 1;
      const resultsList = Array.isArray(data.results)
        ? data.results
        : data.results && typeof data.results === "object"
          ? Object.values(data.results)
          : [];
      const failedFixes = resultsList.filter((r) => r && (r.fixed === false || r.ok === false));
      if (failedFixes.length > 0 && failedFixes.length === resultsList.length) {
        const firstErr = failedFixes[0];
        toast("Fix Failed", firstErr.error || firstErr.message || "Could not apply fix.", "error");
      } else if (failedFixes.length > 0) {
        const firstErr = failedFixes[0];
        toast("Partial Fix", firstErr.error || firstErr.message || "Some fixes could not be applied.", "warn");
      } else if (appliedCount > 0) {
        toast(
          "Fix Applied",
          checkId === "all"
            ? `Applied ${appliedCount} readiness fix(es).`
            : "Issue fixed and checklist updated.",
          "ok"
        );
      } else {
        toast("Nothing to Fix", "No automatic fixes were required.", "info");
      }
    } catch (err) {
      toast("Fix Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  // ================= DISPLAY & RESOLUTION (Fallout4Prefs.ini) =================

  function syncDisplayPresetFromInputs() {
    const presetSel = $("display-preset");
    const wInp = $("display-width");
    const hInp = $("display-height");
    if (!presetSel || !wInp || !hInp) return;
    const key = `${Number(wInp.value || 0)}x${Number(hInp.value || 0)}`;
    const hasOption = Array.from(presetSel.options).some((opt) => opt.value === key);
    presetSel.value = hasOption ? key : "custom";
  }

  function renderDisplaySettings() {
    const d = state.display;
    const badge = $("display-current-badge");
    const wInp = $("display-width");
    const hInp = $("display-height");
    const modeSel = $("display-mode");
    const vsyncCb = $("display-vsync");
    const hint = $("display-ini-path-hint");
    const nativeBtn = $("btn-display-use-native");
    const saveBtn = $("btn-display-save");
    if (!d || !wInp || !hInp || !modeSel) return;

    wInp.value = String(d.width || 1920);
    hInp.value = String(d.height || 1080);
    modeSel.value = d.mode || "fullscreen";
    if (vsyncCb) {
      vsyncCb.checked = d.vsync !== false;
    }
    const vsyncLabel = $("display-vsync-label");
    if (vsyncLabel) {
      const vKey = d.vsync_key || (activeGame().id === "starfield" ? "bEnableVSync" : "iPresentInterval");
      vsyncLabel.innerHTML = `VSync (<code class="mono">${escapeHtml(vKey)}</code>)`;
    }
    const modeNote = $("display-mode-note");
    if (modeNote) {
      if (d.borderless_note) {
        modeNote.textContent = d.borderless_note;
        modeNote.classList.remove("hidden");
      } else {
        modeNote.textContent = "";
        modeNote.classList.add("hidden");
      }
    }
    syncDisplayPresetFromInputs();

    if (badge) {
      const modeLabel =
        d.mode === "borderless" ? "Borderless" : d.mode === "windowed" ? "Windowed" : "Fullscreen";
      if (!d.configured) {
        badge.textContent = "Prefix Not Set";
        badge.className = "pill pill-muted mono";
      } else {
        badge.textContent = `${d.width}×${d.height} · ${modeLabel}`;
        badge.className = "pill pill-ok mono";
      }
    }

    if (nativeBtn) {
      const det = d.detected_monitor || {};
      if (det.width > 0 && det.height > 0) {
        nativeBtn.textContent = `Use Monitor (${det.width}×${det.height})`;
        nativeBtn.classList.remove("hidden");
      } else {
        nativeBtn.classList.add("hidden");
      }
    }

    if (hint) {
      if (d.prefs_ini_path) {
        hint.textContent = d.prefs_ini_exists
          ? d.prefs_ini_path
          : `${d.prefs_ini_path} (will be created on save)`;
        hint.title = d.prefs_ini_path;
      } else {
        hint.textContent = `Configure ${activeGame().display_name} Install Directory & Proton Prefix above first.`;
        hint.title = "";
      }
    }

    if (saveBtn) {
      saveBtn.disabled = !d.configured;
    }
  }

  async function loadDisplaySettings(showToast = false) {
    const prefsName = activeGame().prefs_ini_name || "Prefs.ini";
    try {
      const data = await apiFetch("/api/display");
      state.display = data;
      renderDisplaySettings();
      if (showToast) {
        toast("Display Settings Reloaded", `Loaded ${data.width}×${data.height} (${data.mode}) from ${prefsName}.`, "info");
      }
    } catch (err) {
      if (showToast) {
        toast("Display Load Failed", err.message, "error");
      }
    }
  }

  async function saveDisplaySettings() {
    const prefsName = activeGame().prefs_ini_name || "Prefs.ini";
    const btn = $("btn-display-save");
    const wInp = $("display-width");
    const hInp = $("display-height");
    const modeSel = $("display-mode");
    const vsyncCb = $("display-vsync");
    const width = Number(wInp ? wInp.value : 0);
    const height = Number(hInp ? hInp.value : 0);
    const mode = modeSel ? modeSel.value : "fullscreen";
    const vsync = vsyncCb ? Boolean(vsyncCb.checked) : true;

    if (!Number.isFinite(width) || !Number.isFinite(height) || width < 640 || height < 480) {
      toast("Invalid Resolution", "Enter a valid width (≥ 640) and height (≥ 480).", "warn");
      return;
    }

    setButtonLoading(btn, true, "Saving...");
    try {
      const data = await apiFetch("/api/display", {
        method: "POST",
        body: { width, height, mode, location_x: 0, location_y: 0, vsync },
      });
      state.display = data;
      renderDisplaySettings();
      toast(
        "Display Settings Saved",
        `Updated ${prefsName} to ${data.width}×${data.height} (${data.mode}).`,
        "ok"
      );
    } catch (err) {
      toast("Save Display Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  // ================= F4SE INSTALLER & STEAM PROTON LAUNCH =================

  const DEFAULT_STEAM_LAUNCH_OPTION =
    'eval $( echo "%command%" | sed "s/Fallout4Launcher.exe/f4se_loader.exe/" )';

  function applyF4sePayload(data) {
    if (!data) return;
    if (data.status && typeof data.status === "object") {
      state.f4se = data.status;
    }
    if (data.health && typeof data.health === "object") {
      state.health = data.health;
    }
    renderF4se();
    renderHealth();
    applyStatusUI();
  }

  async function loadF4seStatus() {
    try {
      const data = await apiFetch("/api/f4se/status");
      state.f4se = data;
      renderF4se();
    } catch (_err) {
      // Non-fatal if endpoint unavailable during startup
    }
  }

  async function loadF4seReleases(showFeedback = false) {
    const seName = activeGame().se_name || "Script Extender";
    const btn = $("btn-f4se-fetch-releases");
    if (showFeedback) {
      setButtonLoading(btn, true, "Fetching...");
    }
    try {
      const data = await apiFetch("/api/f4se/releases");
      state.f4seReleases = Array.isArray(data.releases) ? data.releases : [];
      state.f4seReleasesMeta = {
        loaded: true,
        live_fetched: Boolean(data.live_fetched),
        sources: Array.isArray(data.sources) ? data.sources : [],
        nexus_connected: Boolean(data.nexus_connected),
        fetch_error: data.fetch_error || "",
        game_runtime: data.game_runtime || "",
        recommended: data.recommended || null,
      };
      renderF4seReleases();
      if (showFeedback) {
        if (data.fetch_error) {
          toast(`${seName} Releases (Offline Catalog)`, data.fetch_error, "warn", 5500);
        } else {
          toast(
            `${seName} Releases Updated`,
            `Loaded ${state.f4seReleases.length} official ${seName} release(s).`,
            "ok",
            3000
          );
        }
      }
    } catch (err) {
      if (showFeedback) {
        toast("Fetch Releases Failed", err.message, "error");
      }
    } finally {
      if (showFeedback) {
        setButtonLoading(btn, false);
      }
    }
  }

  function showF4seActionNotice(html) {
    const box = $("f4se-action-notice");
    if (!box) return;
    if (!html) {
      box.innerHTML = "";
      box.classList.add("hidden");
      return;
    }
    box.innerHTML = html;
    box.classList.remove("hidden");
  }

  function getSelectedF4seRelease() {
    const sel = $("f4se-release-select");
    if (!sel || sel.value === "") return null;
    const idx = Number(sel.value);
    if (!Number.isInteger(idx) || idx < 0) return null;
    const list = Array.isArray(state.f4seReleases) ? state.f4seReleases : [];
    return list[idx] || null;
  }

  function updateF4seInstallButtonState() {
    const btn = $("btn-f4se-install-official");
    const hint = $("f4se-releases-hint");
    if (!btn) return;
    // Do not clobber active in-flight loading state
    if (btn.dataset.origHtml) return;

    const g = activeGame();
    const gName = g.display_name || "game";
    const seName = g.se_name || "Script Extender";
    const configured = Boolean(state.f4se && state.f4se.game_configured);
    const hasNexus = Boolean(state.config && state.config.has_nexus_api_key);
    const loaded = Boolean(state.f4seReleasesMeta && state.f4seReleasesMeta.loaded);
    const rel = getSelectedF4seRelease();

    let disabled = false;
    let reason = "";

    if (!configured) {
      disabled = true;
      reason = `Configure your ${gName} Install Directory first.`;
    } else if (!loaded || !rel) {
      disabled = true;
      reason = `Click 'Fetch Releases' to load available ${seName} versions first.`;
    } else if (rel.download_type === "external") {
      disabled = true;
      reason = `Sign in to Nexus Mods (then click 'Fetch Releases') to auto-install ${seName}, or use 'Install from Local .7z / .zip'.`;
    } else if (rel.download_type === "nexus" && !hasNexus) {
      disabled = true;
      reason = `Sign in to Nexus Mods first to download this ${seName} release.`;
    } else if (rel.download_type === "direct" && !rel.url) {
      disabled = true;
      reason = "Selected release has no direct download URL.";
    }

    btn.disabled = disabled;
    btn.title = reason || `Download and install the selected ${seName} release into your ${gName} root directory`;

    if (hint && disabled && reason) {
      hint.textContent = reason;
    }
  }

  function renderF4seReleases() {
    const sel = $("f4se-release-select");
    const hint = $("f4se-releases-hint");
    if (!sel) return;

    const g = activeGame();
    const gShort = g.short_name || g.display_name || "Game";
    const seName = g.se_name || "Script Extender";
    const seModId = (state.f4se && state.f4se.nexus_mod_id) || g.se_nexus_mod_id || "";
    const releases = state.f4seReleases || [];
    const meta = state.f4seReleasesMeta || {};
    const prevIdx = sel.value;

    if (releases.length === 0) {
      sel.innerHTML = `<option value="">No ${escapeHtml(seName)} releases loaded — click Fetch Releases</option>`;
    } else {
      const recIdx = releases.findIndex((r) => r.recommended);
      const defaultIdx = recIdx >= 0 ? String(recIdx) : "0";

      sel.innerHTML = releases
        .map((rel, idx) => {
          const baseLabel =
            rel.label ||
            `${seName} ${rel.f4se_version || "?"}${rel.runtime_version ? ` (${gShort} ${rel.runtime_version})` : ""}`;
          const text = rel.recommended ? `★ ${baseLabel} [Matches your ${gShort}]` : baseLabel;
          return `<option value="${idx}">${escapeHtml(text)}</option>`;
        })
        .join("");

      if (prevIdx !== "" && Number(prevIdx) >= 0 && Number(prevIdx) < releases.length) {
        sel.value = prevIdx;
      } else {
        sel.value = defaultIdx;
      }
    }

    if (hint) {
      const srcList = Array.isArray(meta.sources) && meta.sources.length > 0 ? meta.sources.join(" + ") : "";
      if (meta.fetch_error && !meta.live_fetched) {
        hint.textContent = `Could not reach release servers (${meta.fetch_error})`;
      } else if (srcList) {
        hint.textContent = `Live from ${srcList}${meta.game_runtime ? ` · ${gShort} ${meta.game_runtime}` : ""}`;
      } else if (meta.loaded && !meta.nexus_connected && seModId) {
        hint.textContent = `Connect Nexus Mods for direct #${seModId} file list${meta.game_runtime ? ` · ${gShort} ${meta.game_runtime}` : ""}`;
      } else {
        hint.textContent = "";
      }
    }

    updateF4seInstallButtonState();
  }

  function renderF4se() {
    const f = state.f4se;
    const badge = $("f4se-status-badge");
    const uninstallBtn = $("btn-f4se-uninstall");
    const mismatchBanner = $("f4se-mismatch-banner");
    const mismatchText = $("f4se-mismatch-text");
    const runtimeEl = $("f4se-game-runtime");
    const editionEl = $("f4se-game-edition");
    const dllsEl = $("f4se-dlls-list");
    const pillsEl = $("f4se-readiness-pills");
    const shimToggle = $("f4se-steam-shim-toggle");
    const shimRow = $("f4se-steam-shim-row");
    const shimBadge = $("f4se-shim-badge");
    const launchInput = $("f4se-launch-option-input");
    const silverlockLink = $("f4se-silverlock-link");
    const nexusBtn = $("btn-f4se-nexus-lookup");
    const autoInstallBtn = $("btn-f4se-install-official");
    const uploadLocalBtn = $("btn-f4se-upload-local");
    const browseBtn = $("btn-f4se-browse-archive");

    if (!badge) return;

    if (!f) {
      badge.textContent = "Checking...";
      badge.className = "pill pill-muted";
      if (uninstallBtn) uninstallBtn.classList.add("hidden");
      if (mismatchBanner) mismatchBanner.classList.add("hidden");
      return;
    }

    const configured = Boolean(f.game_configured);
    const installed = Boolean(f.installed);
    const mismatch = Boolean(f.runtime_mismatch);
    const shimActive = Boolean(f.steam_shim_active);

    // Header badge
    if (!configured) {
      badge.textContent = "Game Not Configured";
      badge.className = "pill pill-muted";
    } else if (installed && mismatch) {
      badge.textContent = "Version Mismatch";
      badge.className = "pill pill-warn";
    } else if (installed) {
      badge.textContent = f.f4se_version ? `Installed v${f.f4se_version}` : "Installed";
      badge.className = "pill pill-ok";
    } else {
      badge.textContent = "Not Installed";
      badge.className = "pill pill-muted";
    }

    // Uninstall & Launch F4SE buttons
    if (uninstallBtn) {
      uninstallBtn.classList.toggle("hidden", !installed);
    }
    const g = activeGame();
    const seName = f.se_name || g.se_name || "F4SE";
    const gameName = f.game_name || g.display_name || "Fallout 4";
    const exeName = f.exe_name || g.exe_name || "Fallout4.exe";
    const launcherName = f.launcher_exe_name || g.launcher_exe_name || "";
    const loaderName = f.se_loader_exe || g.se_loader_exe || "f4se_loader.exe";
    const supportsShim = f.supports_launcher_shim !== undefined ? Boolean(f.supports_launcher_shim) : Boolean(g.se_supports_launcher_shim);

    const launchTopBtn = $("btn-launch-f4se-top");
    const launchCardBtn = $("btn-launch-f4se-card");
    if (launchTopBtn && !launchTopBtn.dataset.origHtml) {
      launchTopBtn.disabled = !(configured && installed);
      launchTopBtn.classList.toggle("btn-primary", configured && installed);
      launchTopBtn.classList.toggle("btn-secondary", !(configured && installed));
      launchTopBtn.title = !configured
        ? `Configure your ${gameName} install location first`
        : !installed
          ? `Install ${seName} in Setup & Health first`
          : mismatch
            ? `Warning: ${seName} runtime mismatch — launch ${gameName} via ${seName} anyway`
            : `Launch ${gameName} via ${seName} (Steam Proton)`;
    }
    if (launchCardBtn) {
      launchCardBtn.classList.toggle("hidden", !(configured && installed));
    }

    // Mismatch / FO3 Anniversary warning banner
    if (mismatchBanner && mismatchText) {
      if (mismatch) {
        const dllVersions = Array.isArray(f.dlls)
          ? f.dlls.map((d) => d.runtime_version || d.filename).filter(Boolean).join(", ")
          : "";
        mismatchText.innerHTML = `<strong>${escapeHtml(seName)} Runtime Mismatch:</strong> Installed ${escapeHtml(seName)} DLL (${escapeHtml(dllVersions || "unknown")}) does not match your detected <code class="mono">${escapeHtml(exeName)}</code> runtime (<code class="mono">${escapeHtml(f.game_runtime || f.game_version || "unknown")}</code>). Install the matching ${escapeHtml(seName)} release below.`;
        mismatchBanner.classList.remove("hidden");
      } else if (f.fo3_anniversary_warning) {
        mismatchText.innerHTML = `<strong>Fallout 3 Steam 1.7.0.4 Notice:</strong> Stock Steam Fallout 3 v1.7.0.4 breaks FOSE. Apply the <strong>Fallout Anniversary Patcher</strong> (Nexus #24913) to enable FOSE support.`;
        mismatchBanner.classList.remove("hidden");
      } else {
        mismatchBanner.classList.add("hidden");
      }
    }

    // Detected Fallout4.exe runtime & edition
    if (runtimeEl) {
      runtimeEl.textContent = configured
        ? f.game_version || f.game_runtime || "Detected"
        : "Not configured";
    }
    if (editionEl) {
      if (!configured) {
        editionEl.textContent = "Configure Path Above";
        editionEl.className = "pill pill-muted";
      } else if (f.game_edition && f.game_edition !== "Unknown") {
        editionEl.textContent = f.game_edition;
        editionEl.className = "pill pill-ok";
      } else {
        editionEl.textContent = f.game_runtime ? `Runtime ${f.game_runtime}` : "Detected";
        editionEl.className = "pill pill-muted";
      }
    }

    // Installed Script Extender DLLs
    if (dllsEl) {
      const dlls = Array.isArray(f.dlls) ? f.dlls : [];
      if (dlls.length > 0) {
        dllsEl.innerHTML = dlls
          .map((d) => {
            const fname = typeof d === "string" ? d : d.filename || `${seName.toLowerCase()}.dll`;
            const rt = typeof d === "object" && d.runtime_version ? ` (${d.runtime_version})` : "";
            const cls = mismatch ? "pill-warn" : "pill-blue";
            return `<span class="pill ${cls} mono" title="${escapeHtml(fname + rt)}">${escapeHtml(fname)}</span>`;
          })
          .join("");
      } else if (installed) {
        dllsEl.innerHTML = `<span class="pill pill-warn">Loader present (no version DLL)</span>`;
      } else {
        dllsEl.innerHTML = `<span class="muted">None detected</span>`;
      }
    }

    // Scripts / Plugins readiness pills
    if (pillsEl) {
      const pills = [];
      if (f.scripts_required !== false) {
        pills.push(
          f.scripts_installed
            ? `<span class="pill pill-ok">Scripts ✓</span>`
            : `<span class="pill ${installed ? "pill-warn" : "pill-muted"}">Scripts ${installed ? "Missing" : "--"}</span>`
        );
      }
      pills.push(
        f.plugins_dir_exists
          ? `<span class="pill pill-ok">Plugins/ ✓</span>`
          : `<span class="pill pill-muted">Plugins/ ${installed ? "Missing" : "--"}</span>`
      );
      if (installed && f.runtime_match && !mismatch) {
        pills.push(`<span class="pill pill-ok">Runtime Match ✓</span>`);
      } else if (mismatch) {
        pills.push(`<span class="pill pill-err">Mismatch ✕</span>`);
      }
      if (installed && f.managed_by_vaultlink) {
        pills.push(`<span class="pill pill-blue">Managed</span>`);
      }
      pillsEl.innerHTML = pills.join("");
    }

    // Enable/disable local install actions when game not configured; Auto-Install has stricter gating
    const disableInstall = !configured;
    const noGameTitle = `Configure your ${gameName} Install Directory first`;
    [uploadLocalBtn, browseBtn].forEach((b) => {
      if (!b) return;
      if (!b.dataset.origHtml) {
        b.disabled = disableInstall;
      }
      b.title = disableInstall ? noGameTitle : "";
    });
    updateF4seInstallButtonState();

    // External URLs & Nexus ID
    if (silverlockLink) {
      const sUrl = safeUrl(f.silverlock_url || g.se_silverlock_url || "");
      if (sUrl) {
        silverlockLink.href = sUrl;
        silverlockLink.classList.remove("hidden");
      } else {
        silverlockLink.classList.add("hidden");
      }
    }
    if (nexusBtn) {
      const modId = f.nexus_mod_id || g.se_nexus_mod_id;
      if (modId) {
        nexusBtn.textContent = `Lookup ${seName} on Nexus (#${modId})`;
        nexusBtn.classList.remove("hidden");
      } else {
        nexusBtn.classList.add("hidden");
      }
    }

    // Steam Proton Launch Setup
    if (shimBadge) {
      if (!supportsShim) {
        shimBadge.textContent = "Use Launch Options";
        shimBadge.className = "pill pill-blue";
      } else {
        shimBadge.textContent = shimActive ? "Shim Active" : "Shim Inactive";
        shimBadge.className = `pill ${shimActive ? "pill-ok" : "pill-muted"}`;
      }
    }
    if (shimToggle && shimRow) {
      shimRow.classList.toggle("hidden", !supportsShim);
      shimToggle.checked = shimActive;
      const canToggle = supportsShim && (shimActive || (configured && installed));
      shimToggle.disabled = !canToggle;
      shimRow.classList.toggle("is-disabled", !canToggle);
      shimRow.title = canToggle
        ? `Swap ${launcherName} with ${loaderName} (original backed up to .vaultlink.bak)`
        : `Install ${seName} first to enable the Steam Play launcher shim`;
    }
    if (launchInput) {
      launchInput.value = f.steam_launch_option || g.steam_launch_option || DEFAULT_STEAM_LAUNCH_OPTION;
    }
  }

  function isF4seMismatchError(err) {
    if (!err) return false;
    if (err.status === 409) return true;
    if (err.data && (err.data.runtime_mismatch || err.data.allow_mismatch)) return true;
    return /mismatch/i.test(String(err.message || ""));
  }

  async function installF4seOfficial(allowMismatch = false) {
    const g = activeGame();
    const gName = g.display_name || "game";
    const seName = g.se_name || "Script Extender";
    const domain = g.nexus_domain || "fallout4";
    const seModId = (state.f4se && state.f4se.nexus_mod_id) || g.se_nexus_mod_id || "";
    const supportsShim = Boolean(g.se_supports_launcher_shim && g.launcher_exe_name);
    const btn = $("btn-f4se-install-official");
    const shimCb = $("f4se-install-enable-shim");
    const enableShim = supportsShim && Boolean(shimCb && shimCb.checked);
    const selectedRel = getSelectedF4seRelease();
    showF4seActionNotice("");

    if (!state.f4seReleasesMeta.loaded || !selectedRel) {
      toast(`Fetch ${seName} Releases First`, `Click 'Fetch Releases' to load available ${seName} versions before installing.`, "warn");
      updateF4seInstallButtonState();
      return;
    }
    if (selectedRel.download_type === "nexus" && !(state.config && state.config.has_nexus_api_key)) {
      toast("Nexus Sign-In Required", `Sign in to your Nexus Mods account first to download this ${seName} build.`, "warn");
      updateF4seInstallButtonState();
      return;
    }

    if (selectedRel && selectedRel.download_type === "external") {
      const fallbackUrl = seModId
        ? `https://www.nexusmods.com/${encodeURIComponent(domain)}/mods/${encodeURIComponent(String(seModId))}?tab=files`
        : g.se_silverlock_url || "";
      const mUrl = safeUrl(selectedRel.manual_url || fallbackUrl);
      const nexusTag = seModId ? ` (#${seModId})` : "";
      showF4seActionNotice(`
        <strong>${escapeHtml(seName)} builds are hosted externally${escapeHtml(nexusTag)}</strong>
        <div class="small">Download the ${escapeHtml(seName)} <code class="mono">.7z</code> matching your ${escapeHtml(gName)} runtime, or sign in to Nexus Mods so VaultLink can fetch the exact file list automatically.</div>
        <div class="btn-group">
          ${mUrl ? `<a class="btn btn-amber btn-sm" href="${escapeHtml(mUrl)}" target="_blank" rel="noopener noreferrer">Open ${escapeHtml(seName)} Download Page${escapeHtml(nexusTag)} ↗</a>` : ""}
          <button type="button" class="btn btn-secondary btn-sm" data-action="f4se-goto-nexus">Connect Nexus Account</button>
        </div>
      `);
      return;
    }

    setButtonLoading(btn, true, `Installing ${seName}...`);
    try {
      const body = {
        allow_mismatch: Boolean(allowMismatch),
        enable_steam_shim: enableShim,
      };
      if (selectedRel) {
        if (selectedRel.download_type === "nexus" && selectedRel.nexus_file_id) {
          body.nexus_file_id = selectedRel.nexus_file_id;
        } else if (selectedRel.url) {
          body.url = selectedRel.url;
        }
      }
      const data = await apiFetch("/api/f4se/install-official", {
        method: "POST",
        body,
      });
      applyF4sePayload(data);
      const ver = data.f4se_version ? `v${data.f4se_version} ` : "";
      const count = data.installed_file_count ?? 0;
      const warnings = Array.isArray(data.warnings) ? data.warnings : [];
      if (warnings.length > 0) {
        toast(`${seName} Installed with Warnings`, `${seName} ${ver}(${count} files). ${warnings[0]}`, "warn", 6500);
      } else {
        toast(`${seName} Installed`, `Installed ${seName} ${ver}(${count} files) into your ${gName} root directory.`, "ok");
      }
    } catch (err) {
      if (!allowMismatch && isF4seMismatchError(err)) {
        setButtonLoading(btn, false);
        const res = await confirmDialog({
          title: `${seName} Runtime Version Mismatch`,
          message: `${err.message} Do you want to force-install this ${seName} build anyway?`,
          confirmText: "Install Anyway",
          danger: false,
        });
        if (res.confirmed) {
          await installF4seOfficial(true);
        }
        return;
      }
      const manualUrl = safeUrl((err.data && err.data.manual_url) || (selectedRel && selectedRel.manual_url) || "");
      if (manualUrl) {
        const nexusTag = seModId ? ` (#${seModId})` : "";
        const heading =
          err.data && err.data.is_premium_required
            ? "Free Nexus Account — One-Click NXM or Manual Download"
            : `Download ${seName} from Official Page${nexusTag}`;
        showF4seActionNotice(`
          <strong>${escapeHtml(heading)}</strong>
          <div class="small">${escapeHtml(err.message)}</div>
          <div class="btn-group">
            <a class="btn btn-amber btn-sm" href="${escapeHtml(manualUrl)}" target="_blank" rel="noopener noreferrer">Download ${escapeHtml(seName)} on Nexus (NXM) ↗</a>
            <button type="button" class="btn btn-secondary btn-sm" data-action="f4se-trigger-local-upload">Install Downloaded .7z / .zip</button>
          </div>
        `);
      }
      toast(`${seName} Auto-Install`, err.message, err.data && err.data.is_premium_required ? "warn" : "error", 6500);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function installF4seFromArchive(archivePath, { allowMismatch = false, enableSteamShim = false, btn = null } = {}) {
    const g = activeGame();
    const gName = g.display_name || "game";
    const seName = g.se_name || "Script Extender";
    const supportsShim = Boolean(g.se_supports_launcher_shim && g.launcher_exe_name);
    const effectiveShim = supportsShim && Boolean(enableSteamShim);
    if (btn) setButtonLoading(btn, true, `Installing ${seName}...`);
    try {
      const data = await apiFetch("/api/f4se/install-archive", {
        method: "POST",
        body: {
          archive_path: archivePath,
          allow_mismatch: Boolean(allowMismatch),
          enable_steam_shim: effectiveShim,
        },
      });
      applyF4sePayload(data);
      const ver = data.f4se_version ? `v${data.f4se_version} ` : "";
      const count = data.installed_file_count ?? 0;
      const warnings = Array.isArray(data.warnings) ? data.warnings : [];
      if (warnings.length > 0) {
        toast(`${seName} Installed with Warnings`, `${seName} ${ver}(${count} files). ${warnings[0]}`, "warn", 6500);
      } else {
        toast(`${seName} Installed`, `Installed ${seName} ${ver}(${count} files) into your ${gName} root directory.`, "ok");
      }
    } catch (err) {
      if (!allowMismatch && isF4seMismatchError(err)) {
        if (btn) setButtonLoading(btn, false);
        const res = await confirmDialog({
          title: `${seName} Runtime Version Mismatch`,
          message: `${err.message} Do you want to force-install this ${seName} archive anyway?`,
          confirmText: "Install Anyway",
          danger: false,
        });
        if (res.confirmed) {
          await installF4seFromArchive(archivePath, { allowMismatch: true, enableSteamShim: effectiveShim, btn });
        }
        return;
      }
      toast(`${seName} Install Failed`, err.message, "error", 6500);
    } finally {
      if (btn) setButtonLoading(btn, false);
    }
  }

  async function uploadF4seArchive(file) {
    if (!file) return;
    const g = activeGame();
    const seName = g.se_name || "Script Extender";
    const supportsShim = Boolean(g.se_supports_launcher_shim && g.launcher_exe_name);
    const btn = $("btn-f4se-upload-local");
    const shimCb = $("f4se-install-enable-shim");
    const enableShim = supportsShim && Boolean(shimCb && shimCb.checked);
    setButtonLoading(btn, true, `Installing ${file.name}...`);

    try {
      const qs = enableShim ? "?enable_steam_shim=1" : "";
      const token = getSessionToken();
      const res = await fetch(`/api/f4se/upload${qs}`, {
        method: "POST",
        headers: {
          "X-Filename": encodeURIComponent(file.name),
          "Content-Type": "application/octet-stream",
          ...(token ? { "X-VaultLink-Token": token } : {}),
        },
        body: file,
      });
      const text = await res.text();
      let data = {};
      try {
        data = text ? JSON.parse(text) : {};
      } catch (_e) {
        data = { error: text };
      }
      if (!res.ok) {
        const err = new Error(data.error || `Upload failed (HTTP ${res.status})`);
        err.status = res.status;
        err.data = data;
        throw err;
      }
      applyF4sePayload(data);
      const ver = data.f4se_version ? `v${data.f4se_version} ` : "";
      const count = data.installed_file_count ?? 0;
      const warnings = Array.isArray(data.warnings) ? data.warnings : [];
      if (warnings.length > 0) {
        toast(`${seName} Installed with Warnings`, `${seName} ${ver}(${count} files). ${warnings[0]}`, "warn", 6500);
      } else {
        toast(`${seName} Installed`, `Installed ${seName} ${ver}(${count} files) from ${file.name}.`, "ok");
      }
      if (enableShim && data.status && !data.status.steam_shim_active) {
        await toggleF4seSteamShim(true);
      }
    } catch (err) {
      if (isF4seMismatchError(err) && err.data && err.data.archive_path) {
        setButtonLoading(btn, false);
        const res = await confirmDialog({
          title: `${seName} Runtime Version Mismatch`,
          message: `${err.message} Do you want to force-install this ${seName} archive anyway?`,
          confirmText: "Install Anyway",
          danger: false,
        });
        if (res.confirmed) {
          await installF4seFromArchive(err.data.archive_path, {
            allowMismatch: true,
            enableSteamShim: enableShim,
            btn,
          });
        }
        return;
      }
      toast(`${seName} Upload Failed`, err.message, "error", 6500);
    } finally {
      setButtonLoading(btn, false);
      const inp = $("f4se-file-input");
      if (inp) inp.value = "";
    }
  }

  async function toggleF4seSteamShim(enabled) {
    const g = activeGame();
    const launcherName = g.launcher_exe_name || "Launcher.exe";
    const loaderName = g.se_loader_exe || "loader.exe";
    const toggle = $("f4se-steam-shim-toggle");
    if (toggle) toggle.disabled = true;
    try {
      const data = await apiFetch("/api/f4se/steam-shim", {
        method: "POST",
        body: { enabled: Boolean(enabled) },
      });
      applyF4sePayload(data);
      toast(
        data.enabled ? "Steam Play Shim Enabled" : "Steam Play Shim Disabled",
        data.message ||
          (data.enabled
            ? `${launcherName} swapped with ${loaderName} (original backed up as .vaultlink.bak).`
            : `Original ${launcherName} restored from backup.`),
        "ok"
      );
    } catch (err) {
      if (toggle) toggle.checked = !enabled;
      renderF4se();
      toast("Steam Shim Error", err.message, "error", 6000);
    }
  }

  async function uninstallF4se() {
    const g = activeGame();
    const seName = g.se_name || "F4SE";
    const res = await confirmDialog({
      title: `Uninstall ${seName}?`,
      message:
        `This removes ${seName} loader, DLLs, and scripts from your ${g.display_name} root directory and restores the original launcher if the Steam Play shim is active.`,
      confirmText: `Uninstall ${seName}`,
      danger: true,
    });
    if (!res.confirmed) return;

    const btn = $("btn-f4se-uninstall");
    setButtonLoading(btn, true, "Uninstalling...");
    try {
      const data = await apiFetch("/api/f4se", { method: "DELETE" });
      applyF4sePayload(data);
      toast(
        `${seName} Uninstalled`,
        `Removed ${Number(data.removed_count || 0)} ${seName} file(s) from your ${g.display_name} directory.`,
        "ok"
      );
    } catch (err) {
      toast(`Uninstall ${seName} Failed`, err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function launchGameViaF4se(triggerBtn = null) {
    const g = activeGame();
    const seName = g.se_name || "F4SE";
    const f = state.f4se;
    if (!f || !f.game_configured || !f.installed) {
      toast(`${seName} Not Installed`, `Install ${seName} in Setup & Health before launching via ${seName}.`, "warn");
      switchTab("setup");
      return;
    }

    let autoDeploy = false;
    if (state.needsDeploy) {
      const res = await confirmDialog({
        title: "Undeployed Mod Changes",
        message: `You have mod changes that haven't been deployed to Data/ yet. Deploy your mods before launching ${g.display_name} via ${seName}?`,
        confirmText: `Deploy & Launch ${seName}`,
        danger: false,
      });
      if (!res.confirmed) return;
      autoDeploy = true;
    }

    let autoEnableShim = false;
    if (f.supports_launcher_shim !== false && !f.steam_shim_active && f.steam_launcher_exists) {
      const res = await confirmDialog({
        title: `Enable Steam Play ${seName} Shim?`,
        message:
          `Steam launches ${g.launcher_exe_name} by default. VaultLink can safely back up ${g.launcher_exe_name} (.vaultlink.bak) and swap in ${g.se_loader_exe} so Steam boots ${seName} directly. Enable shim and launch?`,
        confirmText: "Enable Shim & Launch",
        danger: false,
      });
      if (!res.confirmed) return;
      autoEnableShim = true;
    }

    const topBtn = $("btn-launch-f4se-top");
    const btn = triggerBtn || topBtn;
    setButtonLoading(btn, true, autoDeploy ? "Deploying & Launching..." : `Launching ${seName}...`);
    try {
      const data = await apiFetch("/api/f4se/launch", {
        method: "POST",
        body: {
          auto_deploy: autoDeploy,
          auto_enable_shim: autoEnableShim,
        },
      });
      if (typeof data.needs_deploy === "boolean") {
        state.needsDeploy = data.needs_deploy;
      }
      applyF4sePayload(data);
      applyStatusUI();
      toast(`Launching ${g.display_name} (${seName})`, data.message || `${g.display_name} launch triggered!`, "ok", 5000);
    } catch (err) {
      if (err.status === 409 && err.data && err.data.missing_dependencies && err.data.dependency_report) {
        openDependencyGateModal(err.data.dependency_report, {
          title: "Missing Dependencies Before Launch",
          proceedLabel: "Deploy & Launch Anyway",
          onProceed: async () => {
            try {
              const forced = await apiFetch("/api/f4se/launch", {
                method: "POST",
                body: { auto_deploy: true, auto_enable_shim: autoEnableShim, ignore_missing_dependencies: true },
              });
              if (typeof forced.needs_deploy === "boolean") state.needsDeploy = forced.needs_deploy;
              applyF4sePayload(forced);
              applyStatusUI();
              toast(`Launching ${g.display_name} (${seName})`, forced.message || "Launch triggered.", "ok", 5000);
            } catch (e2) {
              toast(`Launch ${seName} Failed`, e2.message, "error", 6500);
            }
          },
        });
      } else {
        toast(`Launch ${seName} Failed`, err.message, "error", 6500);
      }
    } finally {
      setButtonLoading(btn, false);
      renderF4se();
      applyStatusUI();
    }
  }

  async function copyF4seLaunchOption() {
    const g = activeGame();
    const inp = $("f4se-launch-option-input");
    const val = (inp && inp.value) || g.steam_launch_option || DEFAULT_STEAM_LAUNCH_OPTION;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(val);
      } else if (inp) {
        inp.focus();
        inp.select();
        document.execCommand("copy");
      }
      toast("Launch Option Copied", `Paste into Steam → ${g.display_name} → Properties → Launch Options.`, "ok", 3500);
    } catch (err) {
      toast("Copy Failed", err.message || "Select and copy the launch option manually.", "warn");
    }
  }

  function lookupF4seOnNexus() {
    const g = activeGame();
    const seName = g.se_name || "F4SE";
    const modId = String((state.f4se && state.f4se.nexus_mod_id) || g.se_nexus_mod_id || "");
    if (!modId) {
      toast(`${seName} Lookup`, `${seName} is downloaded from its official site rather than Nexus Mods.`, "info");
      return;
    }
    switchTab("nexus");
    const input = $("nexus-lookup-input");
    if (input) {
      input.value = modId;
    }
    if (state.config && state.config.has_nexus_api_key) {
      handleNexusLookup(modId);
      if (input) input.scrollIntoView({ behavior: "smooth", block: "center" });
    } else {
      const keyInput = $("nexus-api-key-input");
      if (keyInput) keyInput.focus();
      toast(
        "Connect Nexus Account",
        `Filled ${seName} mod ID (#${modId}). Connect your Nexus Personal API Key to look up and download files.`,
        "info",
        5000
      );
    }
  }

  async function handleF4seDetectedPrompt(data) {
    const g = activeGame();
    const gName = g.display_name || "game";
    const seName = g.se_name || "Script Extender";
    const seFull = g.se_full_name || seName;
    const supportsShim = Boolean(g.se_supports_launcher_shim && g.launcher_exe_name);
    const archPath = data.archive_path || data.uploaded_archive || "";
    const msg =
      data.message ||
      `This archive contains ${seName} (${seFull}). Unlike regular mods, ${seName} must be installed directly into the ${gName} root directory (not Data/). Install ${seName} now?`;
    const res = await confirmDialog({
      title: `${seName} Archive Detected`,
      message: msg,
      confirmText: `Install ${seName}`,
      checkboxLabel: supportsShim ? `Also enable Steam Play shim (swap ${g.launcher_exe_name})` : "",
      danger: false,
    });
    if (!res.confirmed) return;
    if (!archPath) {
      toast(`${seName} Install Failed`, "Archive path was missing from server response.", "error");
      return;
    }
    await installF4seFromArchive(archPath, { enableSteamShim: supportsShim && Boolean(res.checked) });
  }

  // ================= TAB 2: MODS =================

  async function loadMods() {
    try {
      const data = await apiFetch("/api/mods");
      state.mods = Array.isArray(data.mods) ? data.mods : [];
      state.conflicts = data.conflicts || { total_conflicts: 0, file_conflicts: [], by_mod: {} };
      state.deployedCount = Number(data.deployed_count || 0);
      state.needsDeploy = Boolean(data.needs_deploy);
      renderMods();
      applyStatusUI();
    } catch (err) {
      toast("Failed to Load Mods", err.message, "error");
    }
  }

  function getModConflictStats(modId) {
    const byMod = (state.conflicts && state.conflicts.by_mod) || {};
    return byMod[modId] || byMod[String(modId)] || { wins: 0, losses: 0, overrides_mods: [], overridden_by_mods: [] };
  }

  function renderMods() {
    const totalConflicts = Number((state.conflicts && state.conflicts.total_conflicts) || 0);
    const cBadge = $("mods-conflicts-badge");
    cBadge.textContent = String(totalConflicts);
    cBadge.className = `pill mono ${totalConflicts > 0 ? "pill-warn" : "pill-muted"}`;

    const query = state.modsSearch.trim().toLowerCase();
    const filter = state.modsFilter;

    const filtered = state.mods.filter((m) => {
      if (filter === "enabled" && !m.enabled) return false;
      if (filter === "disabled" && m.enabled) return false;
      if (filter === "conflicts") {
        const cs = getModConflictStats(m.id);
        if (cs.wins === 0 && cs.losses === 0) return false;
      }
      if (query) {
        const hay = `${m.name || ""} ${m.author || ""} ${m.version || ""} ${m.category || ""} ${m.notes || ""}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });

    const tbody = $("mods-tbody");
    const emptyEl = $("mods-empty");
    const tableWrap = $("mods-table").closest(".table-wrap");

    if (state.mods.length === 0) {
      tbody.innerHTML = "";
      tableWrap.classList.add("hidden");
      emptyEl.classList.remove("hidden");
      return;
    }

    tableWrap.classList.remove("hidden");
    emptyEl.classList.add("hidden");

    if (filtered.length === 0) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-inline muted">No mods match your current search or filter.</td></tr>`;
      return;
    }

    const totalLen = state.mods.length;
    tbody.innerHTML = filtered
      .map((m) => {
        const fullIdx = state.mods.findIndex((x) => x.id === m.id);
        const cs = getModConflictStats(m.id);
        const hasConflicts = cs.wins > 0 || cs.losses > 0;
        const nexusUrl = m.nexus_mod_id
          ? safeUrl(`https://www.nexusmods.com/${encodeURIComponent(m.nexus_domain || activeGame().nexus_domain || "fallout4")}/mods/${encodeURIComponent(String(m.nexus_mod_id))}`)
          : "";

        const conflictHtml = !hasConflicts
          ? `<span class="pill pill-muted">Clean</span>`
          : `<div class="conflict-pills">
              ${
                cs.wins > 0
                  ? `<button class="pill pill-ok pill-btn btn-mod-conflict" data-mod-id="${m.id}" title="Overrides: ${escapeHtml((cs.overrides_mods || []).join(", "))}" type="button">▲ ${cs.wins} win${cs.wins === 1 ? "" : "s"}</button>`
                  : ""
              }
              ${
                cs.losses > 0
                  ? `<button class="pill pill-warn pill-btn btn-mod-conflict" data-mod-id="${m.id}" title="Overridden by: ${escapeHtml((cs.overridden_by_mods || []).join(", "))}" type="button">▼ ${cs.losses} lost</button>`
                  : ""
              }
            </div>`;

        return `
          <tr class="${m.enabled ? "" : "row-disabled"}" draggable="true" data-mod-id="${m.id}">
            <td class="col-prio">
              <div class="prio-cell">
                <span class="drag-handle" title="Drag to reorder">⋮⋮</span>
                <span class="prio-num mono">#${fullIdx + 1}</span>
                <button class="icon-btn btn-mod-up" data-mod-id="${m.id}" ${fullIdx <= 0 ? "disabled" : ""} title="Move Up (Lower Priority)" type="button">↑</button>
                <button class="icon-btn btn-mod-down" data-mod-id="${m.id}" ${fullIdx >= totalLen - 1 ? "disabled" : ""} title="Move Down (Higher Priority)" type="button">↓</button>
              </div>
            </td>
            <td class="col-toggle">
              <label class="switch-row" title="${m.enabled ? "Disable mod" : "Enable mod"}">
                <input type="checkbox" class="switch-input mod-toggle-cb" data-mod-id="${m.id}" ${m.enabled ? "checked" : ""} />
                <span class="switch-track"></span>
              </label>
            </td>
            <td>
              <div class="mod-title-line">
                <span class="mod-name">${escapeHtml(m.name)}</span>
                ${m.version ? `<span class="pill pill-muted mono">v${escapeHtml(m.version)}</span>` : ""}
                ${nexusUrl ? `<a class="pill pill-blue" href="${escapeHtml(nexusUrl)}" target="_blank" rel="noopener noreferrer">Nexus #${escapeHtml(String(m.nexus_mod_id))} ↗</a>` : ""}
              </div>
              <div class="mod-meta-line">
                ${m.author ? `<span>by ${escapeHtml(m.author)}</span>` : ""}
                ${m.notes ? `<span class="muted">· ${escapeHtml(m.notes)}</span>` : ""}
              </div>
            </td>
            <td class="col-files">
              <button class="pill pill-muted pill-btn mono btn-mod-files" data-mod-id="${m.id}" title="Inspect staged files & edit metadata" type="button">
                ${Number(m.file_count || 0)} files · ${formatBytes(m.total_size || 0)}
              </button>
            </td>
            <td class="col-conflicts">${conflictHtml}</td>
            <td class="col-actions">
              <div class="row-actions">
                <button class="icon-btn btn-mod-files" data-mod-id="${m.id}" title="Inspect files & details" type="button">
                  <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
                    <polyline points="14 2 14 8 20 8"/>
                  </svg>
                </button>
                <button class="icon-btn danger btn-mod-uninstall" data-mod-id="${m.id}" title="Uninstall mod" type="button">
                  <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">
                    <polyline points="3 6 5 6 21 6"/>
                    <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>
                    <path d="M10 11v6M14 11v6"/>
                  </svg>
                </button>
              </div>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  async function toggleModEnabled(modId, enabled) {
    try {
      await apiFetch(`/api/mods/${modId}`, {
        method: "PATCH",
        body: { enabled },
      });
      await loadMods();
      await loadStatus();
      toast(
        enabled ? "Mod Enabled" : "Mod Disabled",
        state.needsDeploy ? `Click Deploy Mods to sync ${activeGame().display_name} Data/.` : `Changes synced to ${activeGame().display_name} Data/.`,
        "info",
        2800
      );
    } catch (err) {
      toast("Toggle Failed", err.message, "error");
      await loadMods();
    }
  }

  async function reorderModsByIds(orderedIds) {
    try {
      await apiFetch("/api/mods/reorder", {
        method: "POST",
        body: { ordered_ids: orderedIds },
      });
      await loadMods();
      await loadStatus();
    } catch (err) {
      toast("Reorder Failed", err.message, "error");
      await loadMods();
    }
  }

  function moveModStep(modId, delta) {
    const idx = state.mods.findIndex((m) => m.id === modId);
    const nextIdx = idx + delta;
    if (idx < 0 || nextIdx < 0 || nextIdx >= state.mods.length) return;
    const ids = state.mods.map((m) => m.id);
    const [item] = ids.splice(idx, 1);
    ids.splice(nextIdx, 0, item);
    reorderModsByIds(ids);
  }

  async function uninstallModById(modId) {
    const mod = state.mods.find((m) => m.id === modId);
    const name = mod ? mod.name : `Mod #${modId}`;
    const res = await confirmDialog({
      title: `Uninstall "${name}"?`,
      message: `This removes the mod's staged files and cleans up any deployed links in ${activeGame().display_name} Data/ (restoring vanilla backups or lower-priority mods).`,
      confirmText: "Uninstall Mod",
      checkboxLabel: mod && mod.archive_path ? "Also delete the downloaded source archive file" : "",
      danger: true,
    });
    if (!res.confirmed) return;

    try {
      const delArch = res.checked ? 1 : 0;
      await apiFetch(`/api/mods/${modId}?delete_archive=${delArch}`, { method: "DELETE" });
      toast("Mod Uninstalled", `"${name}" has been removed.`, "ok");
      await Promise.all([loadMods(), loadStatus(), loadPlugins()]);
    } catch (err) {
      toast("Uninstall Failed", err.message, "error");
    }
  }

  let depGateProceedCallback = null;

  function openDependencyGateModal(report, { title, proceedLabel = "", onProceed = null } = {}) {
    const modal = $("modal-dep-gate");
    const titleEl = $("modal-dep-gate-title");
    const subEl = $("modal-dep-gate-sub");
    const bodyEl = $("dep-gate-body");
    const proceedBtn = $("btn-dep-gate-proceed");
    if (!modal || !bodyEl) return;

    depGateProceedCallback = typeof onProceed === "function" ? onProceed : null;
    if (titleEl) {
      titleEl.textContent = title || "Missing Dependencies Detected";
    }
    const issues = Array.isArray(report && report.issues) ? report.issues : [];
    if (subEl) {
      subEl.textContent =
        (report && report.summary) ||
        `${issues.length} enabled mod(s) have missing required dependencies.`;
    }

    if (issues.length === 0) {
      bodyEl.innerHTML = `<div class="alert-banner" style="background:var(--emerald-bg);border-color:var(--emerald-border);"><span>All ${Number((report && report.checked_mod_count) || 0)} enabled mod(s) passed dependency checks!</span></div>`;
    } else {
      bodyEl.innerHTML = issues
        .map((iss) => {
          const rows = [];
          for (const mm of iss.missing_masters || []) {
            rows.push(`
              <div class="advisor-req-row missing">
                <div class="flex-1">
                  <strong class="mono">${escapeHtml(mm.master)}</strong>
                  <span class="pill pill-err" style="margin-left:6px;">Missing Master</span>
                  <div class="muted small">Required by <span class="mono">${escapeHtml(mm.plugin)}</span></div>
                </div>
              </div>
            `);
          }
          if (iss.missing_f4se) {
            const g = activeGame();
            const seName = g.se_name || "Script Extender";
            const seFull = g.se_full_name || seName;
            rows.push(`
              <div class="advisor-req-row missing">
                <div class="flex-1">
                  <strong>${escapeHtml(seFull)} (${escapeHtml(seName)})</strong>
                  <span class="pill pill-err" style="margin-left:6px;">Required</span>
                  <div class="muted small">Required by this mod's ${escapeHtml(seName)} plugin DLL or Nexus metadata.</div>
                </div>
                <button class="btn btn-amber btn-xs btn-dep-gate-f4se" type="button">Open ${escapeHtml(seName)} Setup →</button>
              </div>
            `);
          }
          for (const d of iss.missing_dlcs || []) {
            rows.push(`
              <div class="advisor-req-row missing">
                <div class="flex-1">
                  <strong>${escapeHtml(d.name)}</strong>
                  <span class="pill pill-err" style="margin-left:6px;">Missing DLC</span>
                  ${d.notes ? `<div class="muted small">${escapeHtml(d.notes)}</div>` : ""}
                </div>
              </div>
            `);
          }
          for (const nr of iss.missing_nexus_reqs || []) {
            rows.push(`
              <div class="advisor-req-row missing">
                <div class="flex-1">
                  <strong>${escapeHtml(nr.name)}</strong>
                  <span class="pill pill-warn" style="margin-left:6px;">Missing Nexus Mod</span>
                  ${nr.notes ? `<div class="muted small">${escapeHtml(nr.notes)}</div>` : ""}
                </div>
                ${
                  nr.mod_id && !nr.external
                    ? `<button class="btn btn-amber btn-xs btn-dep-gate-lookup" data-dep-mod-id="${escapeHtml(String(nr.mod_id))}" type="button">Lookup #${escapeHtml(String(nr.mod_id))} →</button>`
                    : nr.url && safeUrl(nr.url)
                      ? `<a class="btn btn-secondary btn-xs" href="${escapeHtml(safeUrl(nr.url))}" target="_blank" rel="noopener noreferrer">Open Link ↗</a>`
                      : ""
                }
              </div>
            `);
          }
          return `
            <div class="advisor-card level-warn">
              <div class="advisor-header">
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                  <span class="advisor-verdict">${escapeHtml(iss.mod_name)}</span>
                  <span class="pill pill-err">${Number(iss.missing_count || rows.length)} Missing</span>
                </div>
                ${
                  iss.mod_id
                    ? `<div class="btn-group">
                        <button class="btn btn-secondary btn-xs btn-dep-gate-disable" data-mod-id="${escapeHtml(String(iss.mod_id))}" data-mod-name="${escapeHtml(iss.mod_name)}" type="button">Disable Mod</button>
                        <button class="btn btn-danger-outline btn-xs btn-dep-gate-uninstall" data-mod-id="${escapeHtml(String(iss.mod_id))}" data-mod-name="${escapeHtml(iss.mod_name)}" type="button">Uninstall</button>
                      </div>`
                    : ""
                }
              </div>
              <div class="advisor-req-list">${rows.join("")}</div>
            </div>
          `;
        })
        .join("");
    }

    if (proceedBtn) {
      if (proceedLabel && depGateProceedCallback) {
        proceedBtn.textContent = proceedLabel;
        proceedBtn.classList.remove("hidden");
      } else {
        proceedBtn.classList.add("hidden");
      }
    }
    modal.classList.remove("hidden");
  }

  async function checkAllModsDependencies() {
    const btn = $("btn-mods-check-deps");
    setButtonLoading(btn, true, "Checking...");
    try {
      const report = await apiFetch("/api/mods/dependencies");
      if (!report.has_missing) {
        toast("All Dependencies Satisfied", report.summary || "No missing dependencies found across enabled mods.", "ok");
      } else {
        openDependencyGateModal(report, {
          title: "Installed Mods — Missing Dependencies",
        });
      }
    } catch (err) {
      toast("Dependency Check Failed", err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function deployMods(triggerBtn, { ignoreMissingDeps = false } = {}) {
    const btns = [triggerBtn, $("btn-top-deploy"), $("btn-mods-deploy"), $("btn-banner-deploy")].filter(Boolean);
    btns.forEach((b) => setButtonLoading(b, true, "Checking & Deploying..."));
    try {
      const res = await apiFetch("/api/deploy", {
        method: "POST",
        body: { ignore_missing_dependencies: Boolean(ignoreMissingDeps) },
      });
      const dep = res.deploy || res.result || res;
      const count = dep.deployed_count ?? 0;
      const warnings = dep.warnings || [];
      if (warnings.length > 0) {
        toast("Deployed with Warnings", `${count} files deployed. ${warnings[0]}`, "warn", 6000);
      } else {
        toast("Deployment Complete", `${count} mod files synced to ${activeGame().display_name} Data/.`, "ok");
      }
      await Promise.all([loadStatus(), loadMods(), loadPlugins()]);
    } catch (err) {
      if (err.status === 409 && err.data && err.data.missing_dependencies && err.data.dependency_report) {
        openDependencyGateModal(err.data.dependency_report, {
          title: "Missing Dependencies Before Deploy",
          proceedLabel: "Deploy Anyway",
          onProceed: () => deployMods(triggerBtn, { ignoreMissingDeps: true }),
        });
        toast("Deploy Paused — Missing Dependencies", err.message, "warn", 6000);
      } else {
        toast("Deploy Failed", err.message, "error", 6000);
      }
    } finally {
      btns.forEach((b) => setButtonLoading(b, false));
      applyStatusUI();
    }
  }

  async function purgeMods() {
    const res = await confirmDialog({
      title: "Purge Deployed Files?",
      message: `Removes all VaultLink-deployed mod symlinks/files from ${activeGame().display_name} Data/ and restores vanilla backups. Your staged mods stay installed and can be re-deployed anytime.`,
      confirmText: "Purge Data/",
      danger: true,
    });
    if (!res.confirmed) return;

    const btn = $("btn-mods-purge");
    setButtonLoading(btn, true, "Purging...");
    try {
      const data = await apiFetch("/api/purge", { method: "POST" });
      const p = data.purge || data.result || data;
      const removed = p.removed_count ?? 0;
      const restored = p.restored_count ?? 0;
      toast("Purge Complete", `Removed ${removed} deployed file(s); restored ${restored} vanilla backup(s).`, "ok");
      await Promise.all([loadStatus(), loadMods(), loadPlugins()]);
    } catch (err) {
      toast("Purge Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  // ================= TAB 3: NEXUS MODS =================

  function renderNexusAuth() {
    const cfg = state.config || {};
    const user = cfg.nexus_user || {};
    const loggedIn = Boolean(cfg.has_nexus_api_key && (user.name || user.username));

    $("nexus-logged-out").classList.toggle("hidden", loggedIn);
    $("nexus-logged-in").classList.toggle("hidden", !loggedIn);

    if (loggedIn) {
      const uname = user.name || user.username || "User";
      const isPrem = Boolean(user.is_premium);
      $("nexus-username").textContent = uname;
      $("nexus-avatar-letter").textContent = uname.charAt(0).toUpperCase();
      const tier = $("nexus-tier-badge");
      tier.textContent = isPrem ? "PREMIUM" : "FREE ACCOUNT";
      tier.className = `pill ${isPrem ? "pill-warn" : "pill-ok"}`;
      $("nexus-masked-key").textContent = cfg.nexus_api_key_masked || "****";
    }

    renderRateLimits();
  }

  function renderRateLimits() {
    const rl = state.rateLimits || {};
    const hRem = rl.hourly_remaining;
    const hLim = rl.hourly_limit;
    const dRem = rl.daily_remaining;
    const dLim = rl.daily_limit;
    $("rl-hourly").textContent = hRem !== null && hRem !== undefined ? `${hRem} / ${hLim ?? "--"}` : "-- / --";
    $("rl-daily").textContent = dRem !== null && dRem !== undefined ? `${dRem} / ${dLim ?? "--"}` : "-- / --";
  }

  async function handleNexusLogin(e) {
    e.preventDefault();
    const input = $("nexus-api-key-input");
    const apiKey = input.value.trim();
    if (!apiKey) {
      toast("API Key Required", "Paste your Personal API Key from Nexus Mods.", "warn");
      return;
    }
    const btn = $("btn-nexus-login");
    setButtonLoading(btn, true, "Connecting...");
    try {
      const data = await apiFetch("/api/nexus/login", {
        method: "POST",
        body: { api_key: apiKey },
      });
      input.value = "";
      state.config = data.config || state.config;
      if (data.rate_limits) state.rateLimits = data.rate_limits;
      renderNexusAuth();
      renderCollectionsPremiumBanner();
      if (state.collectionsInspect) {
        state.collectionsInspect.is_premium = isNexusPremium();
        state.collectionsInspect.has_api_key = Boolean(state.config && state.config.has_nexus_api_key);
        renderCollectionInspect();
      }
      applyStatusUI();
      const uname = (data.user && (data.user.name || data.user.username)) || "Nexus User";
      toast("Nexus Connected", `Signed in as ${uname}.`, "ok");
      loadNexusTrending(false);
      loadF4seReleases(false);
    } catch (err) {
      toast("Nexus Login Failed", err.message, "error", 5500);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function handleNexusLogout() {
    const btn = $("btn-nexus-logout");
    setButtonLoading(btn, true, "Disconnecting...");
    try {
      const data = await apiFetch("/api/nexus/logout", { method: "POST" });
      state.config = data.config || state.config;
      state.nexusLookup = null;
      $("nexus-lookup-result").classList.add("hidden");
      $("nexus-lookup-result").innerHTML = "";
      state.f4seReleases = [];
      state.f4seReleasesMeta = { loaded: false, live_fetched: false, sources: [], nexus_connected: false, fetch_error: "", game_runtime: "", recommended: null };
      renderF4seReleases();
      renderNexusAuth();
      renderCollectionsPremiumBanner();
      if (state.collectionsInspect) {
        state.collectionsInspect.is_premium = false;
        state.collectionsInspect.has_api_key = false;
        renderCollectionInspect();
      }
      applyStatusUI();
      toast("Nexus Disconnected", "API key cleared from local configuration.", "info");
    } catch (err) {
      toast("Disconnect Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function handleNexusLookup(rawInput) {
    const inputVal = (rawInput !== undefined ? rawInput : $("nexus-lookup-input").value).trim();
    if (!inputVal) {
      toast("Enter a Mod URL or ID", `Paste a ${activeGame().display_name} Nexus URL, mod ID, or nxm:// link.`, "warn");
      return;
    }
    $("nexus-lookup-input").value = inputVal;
    const btn = $("btn-nexus-lookup");
    setButtonLoading(btn, true, "Fetching...");
    try {
      const data = await apiFetch("/api/nexus/lookup", {
        method: "POST",
        body: { input: inputVal },
      });
      if (data.rate_limits) {
        state.rateLimits = data.rate_limits;
        renderRateLimits();
      }
      if (data.mode === "collection") {
        applyCollectionInspectData(data);
        switchTab("collections");
        toast("Collection Loaded", `Inspecting "${(data.collection && data.collection.name) || "Collection"}".`, "ok", 3500);
        return;
      }
      state.nexusLookup = data;
      renderNexusLookupResult(data);
      if (data.mode === "nxm") {
        toast("NXM Download Started", "Fetching mod archive from Nexus CDN...", "ok");
        loadDownloads();
      }
    } catch (err) {
      toast("Lookup Failed", err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function renderNexusLookupResult(data) {
    const container = $("nexus-lookup-result");
    if (!data) {
      container.classList.add("hidden");
      container.innerHTML = "";
      return;
    }

    if (data.mode === "nxm") {
      const dl = data.download || {};
      container.innerHTML = `
        <div class="alert-banner" style="background: var(--emerald-bg); border-color: var(--emerald-border);">
          <div class="alert-banner-body">
            <span><strong>NXM Download Queued:</strong> ${escapeHtml(dl.mod_name || dl.file_name || "Mod Archive")}</span>
          </div>
          <button class="btn btn-primary btn-sm" data-jump-tab="downloads" type="button">View in Downloads →</button>
        </div>
      `;
      container.classList.remove("hidden");
      return;
    }

    const mod = data.mod || {};
    const parsed = data.parsed || {};
    const domain = mod.domain_name || parsed.domain || activeGame().nexus_domain || "fallout4";
    const modId = mod.mod_id || parsed.mod_id;
    const filesRaw = Array.isArray(data.files)
      ? data.files
      : data.files && Array.isArray(data.files.files)
        ? data.files.files
        : [];
    const isPremium = Boolean(data.is_premium ?? (state.config.nexus_user && state.config.nexus_user.is_premium));
    const picUrl = safeUrl(mod.picture_url || "");
    const modPageUrl = safeUrl(`https://www.nexusmods.com/${encodeURIComponent(domain)}/mods/${encodeURIComponent(String(modId))}`);
    const advice = data.advice || null;
    const fileAdviceMap = (advice && advice.file_advice) || {};

    // Group files by category_name
    const groups = new Map();
    const visibleFiles = filesRaw.filter((f) => {
      const cat = String(f.category_name || "").toUpperCase();
      return cat !== "REMOVED" && cat !== "ARCHIVED";
    });

    for (const f of visibleFiles) {
      const cat = String(f.category_name || "FILES").toUpperCase();
      if (!groups.has(cat)) groups.set(cat, []);
      groups.get(cat).push(f);
    }

    let filesHtml = "";
    if (visibleFiles.length === 0) {
      filesHtml = `<div class="empty-inline muted">No downloadable files returned for this mod.</div>`;
    } else {
      for (const [catName, list] of groups.entries()) {
        const rows = list
          .map((f) => {
            const fid = f.file_id || f.id;
            const sizeBytes = f.size_in_bytes || (f.size_kb ? Number(f.size_kb) * 1024 : 0);
            const nmmUrl = safeUrl(
              `https://www.nexusmods.com/${encodeURIComponent(domain)}/mods/${encodeURIComponent(String(modId))}?tab=files&file_id=${encodeURIComponent(String(fid))}&nmm=1`
            );
            const displayName = f.name || f.file_name || `File #${fid}`;
            const fAdv = fileAdviceMap[String(fid)] || {};
            const rowCls = fAdv.is_recommended ? "is-recommended" : fAdv.is_mismatch ? "is-mismatch" : "";
            const warnTip = Array.isArray(fAdv.warnings) && fAdv.warnings.length > 0 ? fAdv.warnings.join(" · ") : "";
            return `
              <div class="nexus-file-row ${rowCls}" data-file-row="${escapeHtml(String(fid))}">
                <div class="nexus-file-info">
                  <div class="nexus-file-name">
                    <span>${escapeHtml(displayName)}</span>
                    ${fAdv.is_recommended ? `<span class="pill pill-ok">★ Recommended for Your Setup</span>` : ""}
                    ${fAdv.is_recommended_extra ? `<span class="pill pill-blue">+ Recommended Patch/Update</span>` : ""}
                    ${fAdv.is_mismatch ? `<span class="pill pill-warn" title="${escapeHtml(warnTip)}">Mismatch</span>` : ""}
                    ${f.version ? `<span class="pill pill-muted mono">v${escapeHtml(f.version)}</span>` : ""}
                    ${f.is_primary && !fAdv.is_recommended ? `<span class="pill pill-muted">Primary</span>` : ""}
                  </div>
                  ${warnTip ? `<div class="small" style="color:var(--amber);margin-top:2px;">⚠ ${escapeHtml(warnTip)}</div>` : ""}
                  <div class="nexus-file-sub">
                    <span class="mono">${escapeHtml(f.file_name || "")}</span>
                    ${sizeBytes ? ` · ${formatBytes(sizeBytes)}` : ""}
                    ${f.uploaded_timestamp ? ` · ${formatDate(f.uploaded_timestamp)}` : ""}
                  </div>
                  ${f.description ? `<div class="muted small" style="margin-top:3px;">${escapeHtml(String(f.description).slice(0, 220))}</div>` : ""}
                  <div class="file-inline-notice" id="file-notice-${escapeHtml(String(fid))}"></div>
                </div>
                <div class="btn-group">
                  ${
                    isPremium
                      ? `<button class="btn btn-primary btn-sm btn-nexus-direct-dl"
                            data-mod-id="${escapeHtml(String(modId))}"
                            data-file-id="${escapeHtml(String(fid))}"
                            data-domain="${escapeHtml(domain)}"
                            data-mod-name="${escapeHtml(mod.name || "")}"
                            data-file-name="${escapeHtml(f.file_name || displayName)}"
                            type="button">Direct Download</button>`
                      : `<a class="btn btn-amber btn-sm" href="${escapeHtml(nmmUrl)}" target="_blank" rel="noopener noreferrer">Download via Nexus (NXM) ↗</a>
                         <button class="btn btn-secondary btn-sm btn-nexus-direct-dl"
                            data-mod-id="${escapeHtml(String(modId))}"
                            data-file-id="${escapeHtml(String(fid))}"
                            data-domain="${escapeHtml(domain)}"
                            data-mod-name="${escapeHtml(mod.name || "")}"
                            data-file-name="${escapeHtml(f.file_name || displayName)}"
                            title="Requires Nexus Premium (shows manual guide on Free accounts)"
                            type="button">Direct API</button>`
                  }
                </div>
              </div>
            `;
          })
          .join("");

        filesHtml += `
          <div class="nexus-file-group">
            <div class="nexus-file-group-title">${escapeHtml(catName)} (${list.length})</div>
            ${rows}
          </div>
        `;
      }
    }

    let advisorHtml = "";
    if (advice) {
      const level = advice.verdict_level || "info";
      const rec = advice.recommended_file || null;
      const reqs = advice.requirements || {};
      const dlcReqs = Array.isArray(reqs.dlc_requirements) ? reqs.dlc_requirements : [];
      const nxReqs = Array.isArray(reqs.nexus_requirements) ? reqs.nexus_requirements : [];
      const extras = Array.isArray(advice.recommended_extras) ? advice.recommended_extras : [];

      let pickHtml = "";
      if (rec) {
        const recFid = rec.file_id;
        const recNmmUrl = safeUrl(
          rec.manual_url ||
            `https://www.nexusmods.com/${encodeURIComponent(domain)}/mods/${encodeURIComponent(String(modId))}?tab=files&file_id=${encodeURIComponent(String(recFid))}&nmm=1`
        );
        const reasonsPills = (rec.reasons || [])
          .map((r) => `<span class="pill pill-ok">✓ ${escapeHtml(r)}</span>`)
          .join("");
        const warnPills = (rec.warnings || [])
          .map((w) => `<span class="pill pill-warn">⚠ ${escapeHtml(w)}</span>`)
          .join("");

        const actionBtn = isPremium
          ? `<button class="btn btn-primary btn-nexus-direct-dl"
                data-mod-id="${escapeHtml(String(modId))}"
                data-file-id="${escapeHtml(String(recFid))}"
                data-domain="${escapeHtml(domain)}"
                data-mod-name="${escapeHtml(mod.name || "")}"
                data-file-name="${escapeHtml(rec.file_name || rec.name || "")}"
                type="button">Download Recommended File</button>`
          : `<a class="btn btn-amber" href="${escapeHtml(recNmmUrl)}" target="_blank" rel="noopener noreferrer">Download Recommended (NXM) ↗</a>`;

        pickHtml = `
          <div class="advisor-pick-box">
            <div class="flex-1">
              <div class="small muted">VaultLink's Pick for Your Setup</div>
              <div style="font-weight:700;margin-top:2px;">
                ${escapeHtml(rec.name)}
                ${rec.version ? `<span class="pill pill-muted mono" style="margin-left:6px;">v${escapeHtml(rec.version)}</span>` : ""}
              </div>
              <div class="advisor-reasons">${reasonsPills}${warnPills}</div>
            </div>
            <div class="btn-group">${actionBtn}</div>
          </div>
        `;
      }

      let extrasHtml = "";
      if (extras.length > 0) {
        extrasHtml = `
          <div class="advisor-reqs-section">
            <div class="small muted" style="font-weight:700;">Also Recommended for Your Installed Mods</div>
            <div class="advisor-req-list">
              ${extras
                .map((ex) => {
                  const exUrl = safeUrl(
                    ex.manual_url ||
                      `https://www.nexusmods.com/${encodeURIComponent(domain)}/mods/${encodeURIComponent(String(modId))}?tab=files&file_id=${encodeURIComponent(String(ex.file_id))}&nmm=1`
                  );
                  return `
                    <div class="advisor-req-row">
                      <div>
                        <strong>${escapeHtml(ex.name)}</strong>
                        <div class="muted small">${escapeHtml(ex.extra_reason || "")}</div>
                      </div>
                      ${
                        isPremium
                          ? `<button class="btn btn-secondary btn-sm btn-nexus-direct-dl"
                                data-mod-id="${escapeHtml(String(modId))}"
                                data-file-id="${escapeHtml(String(ex.file_id))}"
                                data-domain="${escapeHtml(domain)}"
                                data-mod-name="${escapeHtml(mod.name || "")}"
                                data-file-name="${escapeHtml(ex.file_name || ex.name || "")}"
                                type="button">Download</button>`
                          : `<a class="btn btn-secondary btn-sm" href="${escapeHtml(exUrl)}" target="_blank" rel="noopener noreferrer">Download (NXM) ↗</a>`
                      }
                    </div>
                  `;
                })
                .join("")}
            </div>
          </div>
        `;
      }

      let reqsHtml = "";
      if (dlcReqs.length > 0 || nxReqs.length > 0) {
        const dlcBlock =
          dlcReqs.length > 0
            ? `<div class="advisor-dlc-pills">
                ${dlcReqs
                  .map(
                    (d) =>
                      `<span class="pill ${d.satisfied ? "pill-ok" : d.optional ? "pill-warn" : "pill-err"}" title="${escapeHtml(d.notes || "")}">${escapeHtml(d.name)} ${d.satisfied ? "✓" : "✕"}</span>`
                  )
                  .join("")}
              </div>`
            : "";

        const modReqBlock =
          nxReqs.length > 0
            ? `<div class="advisor-req-list">
                ${nxReqs
                  .map((nr) => {
                    const statusPill = nr.satisfied
                      ? `<span class="pill pill-ok">Installed ✓</span>`
                      : nr.optional
                        ? `<span class="pill pill-muted">Optional</span>`
                        : `<span class="pill pill-warn">Missing Requirement</span>`;
                    let depBtn = "";
                    if (!nr.satisfied) {
                      if (nr.is_f4se) {
                        depBtn = `<button class="btn btn-amber btn-xs" data-jump-tab="setup" type="button">Open ${escapeHtml(activeGame().se_name || "Script Extender")} Setup →</button>`;
                      } else if (nr.mod_id && !nr.external) {
                        depBtn = `<button class="btn btn-amber btn-xs btn-lookup-dep" data-dep-mod-id="${escapeHtml(String(nr.mod_id))}" type="button">Lookup #${escapeHtml(String(nr.mod_id))} →</button>`;
                      } else if (nr.url && safeUrl(nr.url)) {
                        depBtn = `<a class="btn btn-secondary btn-xs" href="${escapeHtml(safeUrl(nr.url))}" target="_blank" rel="noopener noreferrer">Open Link ↗</a>`;
                      }
                    }
                    return `
                      <div class="advisor-req-row ${!nr.satisfied && !nr.optional ? "missing" : ""}">
                        <div class="flex-1">
                          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
                            <strong>${escapeHtml(nr.name)}</strong>
                            ${statusPill}
                          </div>
                          ${nr.notes ? `<div class="muted small">${escapeHtml(nr.notes)}</div>` : ""}
                        </div>
                        ${depBtn}
                      </div>
                    `;
                  })
                  .join("")}
              </div>`
            : "";

        reqsHtml = `
          <div class="advisor-reqs-section">
            <div class="small muted" style="font-weight:700;">Requirements &amp; Dependencies Check</div>
            ${dlcBlock}
            ${modReqBlock}
          </div>
        `;
      }

      advisorHtml = `
        <div class="advisor-card level-${escapeHtml(level)}">
          <div class="advisor-header">
            <span class="advisor-verdict">${escapeHtml(advice.verdict || "")}</span>
            <span class="pill ${level === "ok" ? "pill-ok" : level === "warn" ? "pill-warn" : "pill-blue"}">Smart Advisor</span>
          </div>
          ${pickHtml}
          ${reqsHtml}
          ${extrasHtml}
        </div>
      `;
    }

    const mismatchBannerHtml =
      data.domain_mismatch && data.mismatch_game
        ? `<div class="alert-banner alert-warn" style="margin-bottom:12px;">
            <div class="alert-banner-body">
              <span>This mod belongs to <strong>${escapeHtml(data.mismatch_game.display_name)}</strong>, while VaultLink is currently set to <strong>${escapeHtml(activeGame().display_name)}</strong>.</span>
            </div>
            <button class="btn btn-amber btn-sm btn-switch-mismatch-game" data-switch-game="${escapeHtml(data.mismatch_game.id)}" type="button">Switch to ${escapeHtml(data.mismatch_game.short_name)}</button>
          </div>`
        : "";

    container.innerHTML = `
      ${mismatchBannerHtml}
      <div class="nexus-mod-hero">
        ${
          picUrl
            ? `<img class="nexus-mod-thumb" referrerpolicy="no-referrer" data-fallback-hide="1" src="${escapeHtml(picUrl)}" alt="${escapeHtml(mod.name || "Mod")}" />`
            : `<div class="nexus-mod-thumb-placeholder">No Preview Image</div>`
        }
        <div class="nexus-mod-body">
          <div class="nexus-mod-header">
            <div>
              <h3>${escapeHtml(mod.name || `Mod #${modId}`)}</h3>
              <div class="muted small">by <strong>${escapeHtml(mod.author || mod.uploaded_by || "Unknown")}</strong> · Mod ID <span class="mono">#${escapeHtml(String(modId))}</span></div>
            </div>
            ${modPageUrl ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(modPageUrl)}" target="_blank" rel="noopener noreferrer">Open on Nexus ↗</a>` : ""}
          </div>
          <div class="nexus-mod-stats">
            ${mod.version ? `<span class="pill pill-muted mono">v${escapeHtml(mod.version)}</span>` : ""}
            ${mod.endorsement_count !== undefined ? `<span class="pill pill-ok">★ ${formatCount(mod.endorsement_count)} endorsements</span>` : ""}
            ${mod.mod_downloads !== undefined ? `<span class="pill pill-blue">↓ ${formatCount(mod.mod_downloads)} downloads</span>` : ""}
          </div>
          ${mod.summary ? `<div class="small muted">${escapeHtml(mod.summary)}</div>` : ""}
        </div>
      </div>
      ${advisorHtml}
      ${filesHtml}
    `;
    container.classList.remove("hidden");
  }

  async function startNexusDirectDownload(btn) {
    const modId = Number(btn.dataset.modId);
    const fileId = Number(btn.dataset.fileId);
    const domain = btn.dataset.domain || activeGame().nexus_domain || "fallout4";
    const modName = btn.dataset.modName || "";
    const fileName = btn.dataset.fileName || "";

    const advReqs =
      state.nexusLookup &&
      state.nexusLookup.mod &&
      Number(state.nexusLookup.mod.mod_id) === modId &&
      state.nexusLookup.advice &&
      state.nexusLookup.advice.requirements;
    if (advReqs && Number(advReqs.missing_required_count || 0) > 0) {
      const missingNames = [
        ...(advReqs.dlc_requirements || []).filter((d) => !d.satisfied && !d.optional).map((d) => d.name),
        ...(advReqs.nexus_requirements || []).filter((r) => !r.satisfied && !r.optional).map((r) => r.name),
      ];
      const conf = await confirmDialog({
        title: "Missing Required Dependencies",
        message: `"${modName || "This mod"}" requires dependencies you don't have installed yet: ${missingNames.join(", ")}. Download anyway? (You can install them first using the Lookup buttons in the Smart Advisor card.)`,
        confirmText: "Download Anyway",
        danger: false,
      });
      if (!conf.confirmed) return;
    }

    setButtonLoading(btn, true, "Starting...");
    try {
      const data = await apiFetch("/api/nexus/download", {
        method: "POST",
        body: {
          mod_id: modId,
          file_id: fileId,
          domain,
          mod_name: modName,
          file_name: fileName,
        },
      });
      if (data.rate_limits) {
        state.rateLimits = data.rate_limits;
        renderRateLimits();
      }
      toast("Download Started", `${fileName || modName} added to your download queue.`, "ok");
      loadDownloads();
      if (data.download) {
        upsertDownloadInState(data.download);
      }
    } catch (err) {
      if (err.status === 403 && err.data && err.data.is_premium_required) {
        const manualUrl = safeUrl(
          err.data.manual_url ||
            `https://www.nexusmods.com/${encodeURIComponent(domain)}/mods/${encodeURIComponent(String(modId))}?tab=files&file_id=${encodeURIComponent(String(fileId))}&nmm=1`
        );
        const noticeSlot = $(`file-notice-${fileId}`);
        if (noticeSlot) {
          noticeSlot.innerHTML = `
            <div class="premium-notice-card">
              <div>
                <strong>Free Nexus Account — One-Click NXM or Manual Download</strong>
                <div class="small" style="margin-top:3px; color: var(--text);">
                  Direct API downloads require Nexus Premium. Open the file page below and click <strong>Mod Manager Download</strong> (uses VaultLink's <code class="mono">nxm://</code> handler), or download manually and drop the archive into the <strong>Downloads</strong> tab.
                </div>
              </div>
              <div class="btn-group">
                ${manualUrl ? `<a class="btn btn-amber btn-sm" href="${escapeHtml(manualUrl)}" target="_blank" rel="noopener noreferrer">Open File on Nexus Mods ↗</a>` : ""}
                <button class="btn btn-secondary btn-sm" data-jump-tab="downloads" type="button">Open Manual Drop Zone</button>
              </div>
            </div>
          `;
        }
        toast("Nexus Free Account", "Use 'Open File on Nexus Mods' for NXM or Manual Download.", "warn", 5500);
      } else {
        toast("Download Failed", err.message, "error", 6000);
      }
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function loadNexusTrending(showFeedback = true) {
    const btn = $("btn-nexus-trending");
    setButtonLoading(btn, true, "Loading...");
    try {
      const data = await apiFetch("/api/nexus/trending");
      state.nexusTrending = Array.isArray(data.mods) ? data.mods : [];
      state.nexusTrendingLoaded = true;
      if (data.rate_limits) {
        state.rateLimits = data.rate_limits;
        renderRateLimits();
      }
      renderNexusTrending();
      if (showFeedback) {
        toast("Trending Updated", `Loaded ${state.nexusTrending.length} trending ${activeGame().display_name} mods.`, "ok", 2500);
      }
    } catch (err) {
      if (showFeedback) {
        toast("Trending Unavailable", err.message, "warn");
      }
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function renderNexusTrending() {
    const grid = $("nexus-trending-grid");
    if (!state.nexusTrending.length) {
      grid.innerHTML = `<div class="empty-inline muted">No trending mods loaded yet. Connect your Nexus API key and click <strong>Refresh Trending</strong>.</div>`;
      return;
    }
    grid.innerHTML = state.nexusTrending
      .map((m) => {
        const pic = safeUrl(m.picture_url || "");
        return `
          <button class="trending-card" data-trending-mod-id="${escapeHtml(String(m.mod_id))}" type="button">
            ${
              pic
                ? `<img class="trending-thumb" data-fallback-hide="1" src="${escapeHtml(pic)}" alt="${escapeHtml(m.name || "")}" loading="lazy" />`
                : `<div class="trending-thumb" style="display:flex;align-items:center;justify-content:center;color:var(--text-dim);">No Image</div>`
            }
            <div class="trending-body">
              <div class="trending-title">${escapeHtml(m.name || `Mod #${m.mod_id}`)}</div>
              <div class="trending-summary">${escapeHtml(m.summary || "Click to inspect files and install.")}</div>
              <div class="trending-meta">
                <span>by ${escapeHtml(m.author || "Unknown")}</span>
                <span class="mono">★ ${formatCount(m.endorsement_count || 0)}</span>
              </div>
            </div>
          </button>
        `;
      })
      .join("");
  }

  // ================= TAB 3B: NEXUS COLLECTIONS (PREMIUM) =================

  function isNexusPremium() {
    const cfg = state.config || {};
    const user = cfg.nexus_user || {};
    return Boolean(cfg.has_nexus_api_key && user.is_premium);
  }

  function renderCollectionsPremiumBanner() {
    const banner = $("collections-premium-banner");
    if (!banner) return;
    const cfg = state.config || {};
    const hasKey = Boolean(cfg.has_nexus_api_key);
    const user = cfg.nexus_user || {};
    const prem = isNexusPremium();

    if (prem) {
      banner.className = "alert-banner";
      banner.style.background = "var(--emerald-bg)";
      banner.style.borderColor = "var(--emerald-border)";
      banner.innerHTML = `
        <div class="alert-banner-body">
          <span><strong>Nexus Mods Premium Active (${escapeHtml(user.name || user.username || "Premium")}):</strong> 1-click automated Collection downloads, curator FOMOD choices, and conflict priority rules are unlocked.</span>
        </div>
        <span class="pill pill-ok">PREMIUM</span>
      `;
    } else if (hasKey) {
      banner.className = "alert-banner alert-warn";
      banner.style.background = "";
      banner.style.borderColor = "";
      banner.innerHTML = `
        <div class="alert-banner-body">
          <span><strong>Free Nexus Account (${escapeHtml(user.name || user.username || "Free")}):</strong> You can browse and inspect any Collection below. Automated 1-click Collection downloads require <strong>Nexus Mods Premium</strong>.</span>
        </div>
        <a class="btn btn-amber btn-sm" href="https://users.nexusmods.com/account/billing/premium" target="_blank" rel="noopener noreferrer">Upgrade to Premium ↗</a>
      `;
    } else {
      banner.className = "alert-banner alert-warn";
      banner.style.background = "";
      banner.style.borderColor = "";
      banner.innerHTML = `
        <div class="alert-banner-body">
          <span><strong>Sign in with Nexus Mods:</strong> Connect your Nexus Personal API Key (Premium account required for 1-click automated Collection installs).</span>
        </div>
        <button class="btn btn-amber btn-sm" data-jump-tab="nexus" type="button">Connect Nexus Account →</button>
      `;
    }
  }

  async function loadCollections() {
    try {
      const data = await apiFetch("/api/collections");
      state.collections = Array.isArray(data.collections) ? data.collections : [];
      renderCollectionsPremiumBanner();
      renderInstalledCollections();
      applyStatusUI();
    } catch (err) {
      toast("Failed to Load Collections", err.message, "error");
    }
  }

  async function loadBrowseCollections({ reset = true, showFeedback = false } = {}) {
    const refreshBtn = $("btn-collections-browse");
    const searchBtn = $("btn-collections-search");
    const moreBtn = $("btn-collections-load-more");
    const q = ($("collections-browse-search") && $("collections-browse-search").value.trim()) || "";
    const sort = ($("collections-browse-sort") && $("collections-browse-sort").value) || "endorsements";
    const adult = $("collections-browse-adult") ? $("collections-browse-adult").checked : true;
    const count = 12;
    const offset = reset ? 0 : state.collectionsBrowse.length;

    if (reset) {
      setButtonLoading(refreshBtn, true, "Loading...");
      setButtonLoading(searchBtn, true, "Searching...");
    } else {
      setButtonLoading(moreBtn, true, "Loading...");
    }

    try {
      const qs = new URLSearchParams({
        q,
        sort,
        count: String(count),
        offset: String(offset),
        adult: adult ? "1" : "0",
      });
      const data = await apiFetch(`/api/collections/browse?${qs.toString()}`);
      const incoming = Array.isArray(data.collections) ? data.collections : [];
      state.collectionsBrowse = reset ? incoming : [...state.collectionsBrowse, ...incoming];
      state.collectionsBrowseMeta = {
        total_count: Number(data.total_count ?? state.collectionsBrowse.length),
        offset: Number(data.offset ?? offset),
        count: Number(data.count ?? count),
      };
      state.collectionsBrowseLoaded = true;
      renderBrowseCollections();
      if (showFeedback) {
        toast("Collections Updated", `Loaded ${state.collectionsBrowse.length} of ${state.collectionsBrowseMeta.total_count} collections.`, "ok", 2500);
      }
    } catch (err) {
      const grid = $("collections-browse-grid");
      if (grid && reset) {
        grid.innerHTML = `<div class="empty-inline" style="color:var(--crimson);">${escapeHtml(err.message)}</div>`;
      }
      if (showFeedback) {
        toast("Browse Collections Failed", err.message, "error", 5500);
      }
    } finally {
      setButtonLoading(refreshBtn, false);
      setButtonLoading(searchBtn, false);
      setButtonLoading(moreBtn, false);
    }
  }

  function renderBrowseCollections() {
    const grid = $("collections-browse-grid");
    const metaEl = $("collections-browse-meta");
    const moreWrap = $("collections-browse-more-wrap");
    if (!grid) return;

    const list = state.collectionsBrowse || [];
    const total = Number((state.collectionsBrowseMeta && state.collectionsBrowseMeta.total_count) || list.length);
    if (metaEl) {
      metaEl.textContent = list.length > 0 ? `Showing ${list.length} of ${formatCount(total)} ${activeGame().display_name} collections` : "";
    }
    if (moreWrap) {
      moreWrap.classList.toggle("hidden", list.length === 0 || list.length >= total);
    }

    if (list.length === 0) {
      grid.innerHTML = `<div class="empty-inline muted">No collections matched your search for ${escapeHtml(activeGame().display_name)}.</div>`;
      return;
    }

    grid.innerHTML = list
      .map((c) => {
        const pic = safeUrl(c.picture_url || "");
        const vers = Array.isArray(c.game_versions) && c.game_versions.length > 0 ? c.game_versions[0] : "";
        return `
          <button
            class="trending-card coll-browse-card"
            data-coll-slug="${escapeHtml(c.slug)}"
            data-coll-domain="${escapeHtml(c.domain || "")}"
            type="button"
          >
            ${
              pic
                ? `<img class="trending-thumb" data-fallback-hide="1" src="${escapeHtml(pic)}" alt="${escapeHtml(c.name || "")}" loading="lazy" />`
                : `<div class="trending-thumb" style="display:flex;align-items:center;justify-content:center;color:var(--text-dim);">No Cover</div>`
            }
            <div class="trending-body">
              <div class="trending-title">${escapeHtml(c.name || c.slug)}</div>
              <div class="trending-summary">${escapeHtml(c.summary || "Click to inspect included mods and requirements.")}</div>
              <div class="coll-browse-badges">
                <span class="pill pill-muted mono">${Number(c.mod_count || 0)} mods</span>
                ${c.total_size ? `<span class="pill pill-blue mono">${formatBytes(c.total_size)}</span>` : ""}
                ${vers ? `<span class="pill pill-muted mono">v${escapeHtml(vers)}</span>` : ""}
                ${c.adult_content ? `<span class="pill pill-warn">18+</span>` : ""}
              </div>
              <div class="trending-meta">
                <span>by ${escapeHtml(c.author || "Unknown")}</span>
                <span class="mono">★ ${formatCount(c.endorsements || 0)}${c.overall_rating ? ` · ${escapeHtml(c.overall_rating)}%` : ""}</span>
              </div>
            </div>
          </button>
        `;
      })
      .join("");
  }

  function renderCollectionsToolsBanner() {
    const banner = $("collections-tools-banner");
    if (!banner) return;
    const tools = state.archiveTools || {};
    if (Object.keys(tools).length === 0) {
      banner.classList.add("hidden");
      return;
    }
    const has7z = Boolean(tools.supports_7z || tools["7zzs"] || tools["7zz"] || tools["7z"] || tools.bsdtar || tools.unar);
    const hasFullRar = Boolean(tools.has_full_rar || tools.unrar || tools["7zzs"] || tools["7zz"] || tools.unar);
    if (!has7z) {
      banner.className = "alert-banner alert-err";
      banner.innerHTML = `
        <div class="alert-banner-body">
          <span><strong>Missing .7z / .rar Extractor:</strong> Nexus Collection manifests (<code class="mono">.7z</code>) and most mods require 7-Zip/unrar.
          Linux Mint/Ubuntu: <code class="mono">sudo apt install p7zip-full unrar</code> · SteamOS: drop static <code class="mono">7zzs</code> into <code class="mono">~/.local/share/f04mm/bin/</code>.</span>
        </div>
      `;
      banner.classList.remove("hidden");
    } else if (!hasFullRar) {
      banner.className = "alert-banner alert-info";
      banner.innerHTML = `
        <div class="alert-banner-body">
          <span><strong>Archive Tools:</strong> <code class="mono">.7z</code> extraction is ready. For collections containing RAR5 mods, install <code class="mono">unrar</code> (Linux Mint: <code class="mono">sudo apt install unrar</code>) or place static <code class="mono">7zzs</code> in <code class="mono">~/.local/share/f04mm/bin/</code> (SteamOS).</span>
        </div>
      `;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  function applyCollectionInspectData(data) {
    state.collectionsInspect = data;
    state.collectionsInspectFilter = "all";
    state.collectionsInspectSearch = "";
    state.collectionsInspectLimit = 100;
    const items = Array.isArray(data && data.items) ? data.items : [];
    const sel = new Set();
    for (const it of items) {
      if (!it.optional && it.item_key) {
        sel.add(String(it.item_key));
      }
    }
    state.collectionsSelectedKeys = sel;
    if (data && data.collection) {
      if ($("collections-lookup-input")) {
        $("collections-lookup-input").value = data.collection.web_url || data.collection.slug || "";
      }
      // Keep revision input empty unless user explicitly typed one so browsing another collection uses its latest revision
    }
    renderCollectionInspect();
  }

  async function inspectCollection(rawInput, { revision = undefined, domain = null, useRevInput = true } = {}) {
    const inputVal = (rawInput !== undefined ? rawInput : $("collections-lookup-input").value).trim();
    if (!inputVal) {
      toast("Enter a Collection URL or Slug", "Paste a Nexus Collection URL, slug, or nxm:// link.", "warn");
      return;
    }
    const revInput = $("collections-revision-input");
    let revVal = null;
    if (revision !== undefined) {
      revVal = revision;
    } else if (useRevInput && revInput && revInput.value.trim()) {
      revVal = Number(revInput.value.trim());
    }
    const btn = $("btn-collections-inspect");
    setButtonLoading(btn, true, "Inspecting...");
    try {
      const body = { input: inputVal, fetch_manifest: false };
      if (revVal && revVal > 0) body.revision = revVal;
      if (domain) body.domain = domain;
      const data = await apiFetch("/api/collections/inspect", {
        method: "POST",
        body,
      });
      applyCollectionInspectData(data);
    } catch (err) {
      toast("Inspect Collection Failed", err.message, "error", 6500);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function syncOptionalMasterCheckbox() {
    const masterCb = $("coll-opt-include-optional");
    const items = (state.collectionsInspect && state.collectionsInspect.items) || [];
    if (!masterCb) return;
    const optItems = items.filter((i) => i.optional && i.item_key);
    if (optItems.length === 0) {
      masterCb.checked = false;
      masterCb.indeterminate = false;
      return;
    }
    const checkedCount = optItems.filter((i) => state.collectionsSelectedKeys.has(String(i.item_key))).length;
    masterCb.checked = checkedCount === optItems.length;
    masterCb.indeterminate = checkedCount > 0 && checkedCount < optItems.length;
  }

  function computeSelectedCollectionTotals() {
    const data = state.collectionsInspect;
    const items = (data && Array.isArray(data.items)) ? data.items : [];
    const skipInstalled = $("coll-opt-skip-installed") ? $("coll-opt-skip-installed").checked : true;
    let totalCount = 0;
    let downloadCount = 0;
    let downloadBytes = 0;
    let externalCount = 0;
    for (const it of items) {
      const key = String(it.item_key || "");
      const isSelected = !it.optional || (key && state.collectionsSelectedKeys.has(key));
      if (!isSelected) continue;
      totalCount += 1;
      if (it.source_type !== "nexus" && it.source_type !== "bundle") {
        externalCount += 1;
        continue;
      }
      if (skipInstalled && it.already_installed) continue;
      downloadCount += 1;
      downloadBytes += Number(it.size_bytes || 0);
    }
    return { totalCount, downloadCount, downloadBytes, externalCount };
  }

  function updateCollectionInstallButtonSummary() {
    const btn = $("btn-coll-start-install");
    const summary = $("coll-install-selection-summary");
    const totals = computeSelectedCollectionTotals();
    if (summary) {
      summary.textContent = `${totals.totalCount} selected · ${totals.downloadCount} to download (${formatBytes(totals.downloadBytes)})${totals.externalCount > 0 ? ` · ${totals.externalCount} external/manual` : ""}`;
    }
    if (btn && isNexusPremium() && !btn.dataset.origHtml) {
      const unsupported = Boolean(state.collectionsInspect && state.collectionsInspect.unsupported_game);
      btn.disabled = totals.totalCount === 0 || unsupported;
      btn.textContent = `Install Collection (${totals.downloadCount} mod${totals.downloadCount === 1 ? "" : "s"} · ${formatBytes(totals.downloadBytes)})`;
    }
  }

  function renderCollectionInspect() {
    const container = $("collections-inspect-result");
    if (!container) return;
    const data = state.collectionsInspect;
    if (!data || !data.collection) {
      container.classList.add("hidden");
      container.innerHTML = "";
      return;
    }

    const c = data.collection;
    const compat = data.compatibility || {};
    const items = Array.isArray(data.items) ? data.items : [];
    const isPrem = isNexusPremium();
    const picUrl = safeUrl(c.picture_url || "");
    const webUrl = safeUrl(c.web_url || "");

    const mismatchBanner =
      data.domain_mismatch && data.mismatch_game
        ? `<div class="alert-banner alert-warn">
            <div class="alert-banner-body">
              <span>This collection is for <strong>${escapeHtml(data.mismatch_game.display_name)}</strong>. Starting installation will automatically switch VaultLink to ${escapeHtml(data.mismatch_game.display_name)}.</span>
            </div>
            <button class="btn btn-amber btn-sm btn-coll-switch-game" data-switch-game="${escapeHtml(data.mismatch_game.id)}" type="button">Switch to ${escapeHtml(data.mismatch_game.short_name)}</button>
          </div>`
        : data.unsupported_game
          ? `<div class="alert-banner alert-err">
              <div class="alert-banner-body">
                <span><strong>Unsupported Game:</strong> This collection targets <code class="mono">${escapeHtml(c.domain)}</code>, which is not one of VaultLink's supported Bethesda titles.</span>
              </div>
            </div>`
          : "";

    const compatBanner =
      compat.status === "mismatch"
        ? `<div class="alert-banner alert-warn">
            <div class="alert-banner-body">
              <span><strong>⚠ Game Version Warning:</strong> ${escapeHtml(compat.message || "")}</span>
            </div>
          </div>`
        : compat.status === "match"
          ? `<div class="alert-banner" style="background:var(--emerald-bg);border-color:var(--emerald-border);">
              <div class="alert-banner-body">
                <span><strong>✓ Version Compatible:</strong> ${escapeHtml(compat.message || "")}</span>
              </div>
            </div>`
          : "";

    const notesHtml = c.installation_info
      ? `<details class="resolved-paths-details">
          <summary>Curator Installation Notes</summary>
          <div class="coll-notes-box">${escapeHtml(c.installation_info)}</div>
        </details>`
      : "";

    const optItems = items.filter((i) => i.optional);
    const allOptSelected = optItems.length > 0 && optItems.every((i) => i.item_key && state.collectionsSelectedKeys.has(String(i.item_key)));

    const disk = data.disk_space || {};
    const diskBanner =
      disk.low_space && disk.free_bytes !== null && disk.free_bytes !== undefined
        ? `<div class="alert-banner alert-warn">
            <div class="alert-banner-body">
              <span><strong>⚠ Low Disk Space:</strong> Only <span class="mono">${formatBytes(disk.free_bytes)}</span> free on <code class="mono">${escapeHtml(disk.path || "staging")}</code> (recommended: ${formatBytes(disk.recommended_bytes || 0)} for archives + staging). You can move Staging/Downloads to an SD card or larger drive in Settings.</span>
            </div>
          </div>`
        : "";

    const totals = computeSelectedCollectionTotals();
    const installActionHtml = isPrem
      ? `<button id="btn-coll-start-install" class="btn btn-primary" type="button" ${totals.totalCount === 0 || data.unsupported_game ? "disabled" : ""}>Install Collection (${totals.downloadCount} mod${totals.downloadCount === 1 ? "" : "s"} · ${formatBytes(totals.downloadBytes)})</button>`
      : `<div class="btn-group">
          <button id="btn-coll-start-install" class="btn btn-secondary" type="button" disabled title="Automated 1-click Collection downloads require Nexus Mods Premium">Nexus Premium Required</button>
          ${webUrl ? `<a class="btn btn-amber" href="${escapeHtml(webUrl)}" target="_blank" rel="noopener noreferrer">Open Collection on Nexus ↗</a>` : ""}
        </div>`;

    container.innerHTML = `
      ${mismatchBanner}
      <div class="nexus-mod-hero">
        ${
          picUrl
            ? `<img class="nexus-mod-thumb" referrerpolicy="no-referrer" data-fallback-hide="1" src="${escapeHtml(picUrl)}" alt="${escapeHtml(c.name)}" />`
            : `<div class="nexus-mod-thumb-placeholder">No Cover Image</div>`
        }
        <div class="nexus-mod-body">
          <div class="nexus-mod-header">
            <div>
              <h3>${escapeHtml(c.name)}</h3>
              <div class="muted small">by <strong>${escapeHtml(c.author || "Unknown")}</strong> · Slug <span class="mono">${escapeHtml(c.slug)}</span> · Revision <span class="mono">#${Number(c.revision_number || 1)}</span>${c.latest_revision && c.latest_revision !== c.revision_number ? ` (Latest #${Number(c.latest_revision)})` : ""}</div>
            </div>
            <div class="btn-group">
              ${webUrl ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(webUrl)}" target="_blank" rel="noopener noreferrer">Open on Nexus ↗</a>` : ""}
              <button id="btn-coll-inspect-close" class="btn btn-secondary btn-sm" type="button">Close</button>
            </div>
          </div>
          <div class="nexus-mod-stats">
            <span class="pill pill-muted mono">${Number(c.required_count || 0)} required${c.optional_count ? ` + ${Number(c.optional_count)} optional` : ""}</span>
            <span class="pill pill-blue mono">${formatBytes(c.total_size || 0)}</span>
            ${c.endorsements ? `<span class="pill pill-ok">★ ${formatCount(c.endorsements)}</span>` : ""}
            ${c.overall_rating ? `<span class="pill pill-ok">${escapeHtml(c.overall_rating)}% rating</span>` : ""}
            ${c.already_installed_count ? `<span class="pill pill-ok">${Number(c.already_installed_count)} already installed</span>` : ""}
            ${c.external_count ? `<span class="pill pill-warn">${Number(c.external_count)} external</span>` : ""}
          </div>
          ${c.summary ? `<div class="small muted">${escapeHtml(c.summary)}</div>` : ""}
        </div>
      </div>

      ${compatBanner}
      ${diskBanner}
      ${notesHtml}

      <div class="coll-options-card">
        <div class="coll-options-grid">
          <label class="f4se-inline-check" ${optItems.length === 0 ? 'style="opacity:0.55;"' : ""}>
            <input id="coll-opt-include-optional" type="checkbox" ${allOptSelected ? "checked" : ""} ${optItems.length === 0 ? "disabled" : ""} />
            <span>Include Optional Mods (${optItems.length})</span>
          </label>
          <label class="f4se-inline-check">
            <input id="coll-opt-skip-installed" type="checkbox" checked />
            <span>Skip Already-Installed Mods</span>
          </label>
          <label class="f4se-inline-check">
            <input id="coll-opt-auto-deploy" type="checkbox" checked />
            <span>Auto-Deploy When Finished</span>
          </label>
          <label class="f4se-inline-check">
            <span class="muted">Parallel Downloads:</span>
            <select id="coll-opt-concurrency" class="input coll-conc-select">
              <option value="2">2</option>
              <option value="3" selected>3 (Recommended)</option>
              <option value="4">4</option>
              <option value="5">5</option>
            </select>
          </label>
        </div>
        <div class="coll-options-footer">
          <span id="coll-install-selection-summary" class="muted small mono">${totals.totalCount} selected · ${totals.downloadCount} to download (${formatBytes(totals.downloadBytes)})</span>
          ${installActionHtml}
        </div>
      </div>

      <div class="coll-preview-box">
        <div class="coll-preview-toolbar">
          <div class="segmented" id="coll-preview-filter-group">
            <button class="seg-btn ${state.collectionsInspectFilter === "all" ? "active" : ""}" data-coll-filter="all" type="button">All (${items.length})</button>
            <button class="seg-btn ${state.collectionsInspectFilter === "required" ? "active" : ""}" data-coll-filter="required" type="button">Required (${Number(c.required_count || 0)})</button>
            <button class="seg-btn ${state.collectionsInspectFilter === "optional" ? "active" : ""}" data-coll-filter="optional" type="button">Optional (${Number(c.optional_count || 0)})</button>
            <button class="seg-btn ${state.collectionsInspectFilter === "external" ? "active" : ""}" data-coll-filter="external" type="button">External (${Number(c.external_count || 0)})</button>
          </div>
          <input id="coll-preview-search" type="search" class="input" style="max-width:260px;" placeholder="Filter mods in collection..." value="${escapeHtml(state.collectionsInspectSearch)}" />
        </div>
        <div id="coll-preview-list" class="coll-preview-list"></div>
      </div>
    `;
    container.classList.remove("hidden");
    renderCollectionPreviewList();
  }

  function renderCollectionPreviewList() {
    const listEl = $("coll-preview-list");
    const data = state.collectionsInspect;
    if (!listEl || !data) return;

    const items = Array.isArray(data.items) ? data.items : [];
    const flt = state.collectionsInspectFilter || "all";
    const q = (state.collectionsInspectSearch || "").trim().toLowerCase();

    const filtered = items.filter((it) => {
      if (flt === "required" && it.optional) return false;
      if (flt === "optional" && !it.optional) return false;
      if (flt === "external" && (it.source_type === "nexus" || it.source_type === "bundle")) return false;
      if (q) {
        const hay = `${it.mod_name || ""} ${it.file_name || ""} ${it.author || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (filtered.length === 0) {
      listEl.innerHTML = `<div class="empty-inline muted">No mods match this filter.</div>`;
      return;
    }

    const limit = Number(state.collectionsInspectLimit || 100);
    const visible = filtered.slice(0, limit);
    const remaining = filtered.length - visible.length;

    const rowsHtml = visible
      .map((it) => {
        const idx = Number(it.item_index);
        const key = String(it.item_key || "");
        const checked = !it.optional || (key && state.collectionsSelectedKeys.has(key));
        const extUrl = safeUrl(it.external_url || "");
        const isExt = it.source_type !== "nexus" && it.source_type !== "bundle";
        return `
          <div class="coll-item-row">
            <div class="coll-item-left">
              <input
                type="checkbox"
                class="coll-preview-item-cb"
                data-item-key="${escapeHtml(key)}"
                ${checked ? "checked" : ""}
                ${!it.optional ? "disabled title=\"Required by collection\"" : ""}
              />
              <div class="coll-item-main">
                <div class="coll-item-title-row">
                  <strong>${escapeHtml(it.mod_name || `Mod #${idx + 1}`)}</strong>
                  ${it.version ? `<span class="pill pill-muted mono">v${escapeHtml(it.version)}</span>` : ""}
                  ${it.optional ? `<span class="pill pill-blue">Optional</span>` : `<span class="pill pill-muted">Required</span>`}
                  ${it.already_installed ? `<span class="pill pill-ok">Installed ✓</span>` : ""}
                  ${isExt ? `<span class="pill pill-warn">External</span>` : ""}
                </div>
                <div class="muted small mono truncate">
                  ${escapeHtml(it.file_name || (it.author ? `by ${it.author}` : ""))}
                  ${it.size_bytes ? ` · ${formatBytes(it.size_bytes)}` : ""}
                </div>
              </div>
            </div>
            ${
              extUrl
                ? `<a class="btn btn-secondary btn-xs" href="${escapeHtml(extUrl)}" target="_blank" rel="noopener noreferrer">Link ↗</a>`
                : ""
            }
          </div>
        `;
      })
      .join("");

    const moreHtml =
      remaining > 0
        ? `<div class="coll-preview-more">
            <button id="btn-coll-preview-more" class="btn btn-secondary btn-sm" type="button">Show More (${remaining} remaining)</button>
          </div>`
        : "";
    listEl.innerHTML = rowsHtml + moreHtml;
  }

  async function startCollectionInstall() {
    const data = state.collectionsInspect;
    if (!data || !data.collection) return;
    if (!isNexusPremium()) {
      toast("Nexus Premium Required", "Automated 1-click Collection downloads require a Nexus Mods Premium account.", "warn", 5500);
      return;
    }
    const tools = state.archiveTools || {};
    if (Object.keys(tools).length > 0 && !tools.supports_7z && !tools["7zzs"] && !tools["7zz"] && !tools["7z"] && !tools.bsdtar) {
      const confTools = await confirmDialog({
        title: "No .7z Extractor Detected",
        message: "VaultLink could not detect 7z/7zzs/bsdtar. Nexus Collection manifests (.7z) and .7z/.rar mods will fail to extract until you install p7zip-full + unrar (Linux Mint) or static 7zzs in ~/.local/share/f04mm/bin/ (SteamOS). Continue anyway?",
        confirmText: "Try Anyway",
        danger: false,
      });
      if (!confTools.confirmed) return;
    }
    const c = data.collection;
    const compat = data.compatibility || {};
    if (compat.status === "mismatch") {
      const conf = await confirmDialog({
        title: "Game Version Mismatch",
        message: `${compat.message} Installing a collection built for a different runtime version may cause crashes or broken Script Extender plugins. Continue anyway?`,
        confirmText: "Install Anyway",
        danger: false,
      });
      if (!conf.confirmed) return;
    }

    const btn = $("btn-coll-start-install");
    setButtonLoading(btn, true, "Preparing Manifest & Queue...");
    try {
      const includeOptional = $("coll-opt-include-optional") ? $("coll-opt-include-optional").checked : false;
      const skipInstalled = $("coll-opt-skip-installed") ? $("coll-opt-skip-installed").checked : true;
      const autoDeploy = $("coll-opt-auto-deploy") ? $("coll-opt-auto-deploy").checked : true;
      const concurrency = $("coll-opt-concurrency") ? Number($("coll-opt-concurrency").value) : 3;
      const selectedKeys = Array.from(state.collectionsSelectedKeys);

      const res = await apiFetch("/api/collections/install", {
        method: "POST",
        body: {
          input: c.slug,
          domain: c.domain,
          revision: c.revision_number,
          include_optional: includeOptional,
          selected_keys: selectedKeys,
          skip_installed: skipInstalled,
          auto_deploy: autoDeploy,
          concurrency,
        },
      });
      if (res.collection) {
        upsertCollectionInState(res.collection);
        if (Number(res.collection.total_mods || 0) <= 25) {
          await toggleCollectionItemsDrawer(res.collection.id, true);
        }
        applyStatusUI();
        if (!res.collection.manifest_loaded && res.collection.manifest_note) {
          toast("Manifest Fallback", res.collection.manifest_note, "warn", 6500);
        }
      }
      toast("Collection Install Started", `Downloading & installing "${c.name}" (Rev #${c.revision_number})...`, "ok", 5000);
      const card = $("collections-installed-card");
      if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      toast("Collection Install Failed", err.message, "error", 6500);
    } finally {
      setButtonLoading(btn, false);
      updateCollectionInstallButtonSummary();
    }
  }

  async function toggleCollectionItemsDrawer(cid, forceOpen = null) {
    const shouldOpen = forceOpen !== null ? Boolean(forceOpen) : !state.collectionsExpandedIds.has(cid);
    if (!shouldOpen) {
      state.collectionsExpandedIds.delete(cid);
      renderInstalledCollections();
      return;
    }
    state.collectionsExpandedIds.add(cid);
    if (!state.collectionsItemLimit[cid]) state.collectionsItemLimit[cid] = 100;
    const coll = state.collections.find((c) => c.id === cid);
    if (coll && !coll.items_loaded) {
      try {
        const data = await apiFetch(`/api/collections/${encodeURIComponent(cid)}`);
        if (data.collection) {
          const idx = state.collections.findIndex((c) => c.id === cid);
          if (idx >= 0) {
            state.collections[idx] = { ...state.collections[idx], ...data.collection, items_loaded: true };
          }
        }
      } catch (err) {
        toast("Failed to Load Collection Mods", err.message, "error");
      }
    }
    renderInstalledCollections();
  }

  function upsertCollectionInState(coll) {
    if (!coll || !coll.id) return;
    const idx = state.collections.findIndex((c) => c.id === coll.id);
    const prev = idx >= 0 ? state.collections[idx] : null;
    const prevStatus = prev ? prev.status : null;

    // Preserve already-loaded full items when receiving a lightweight SSE summary update
    const merged = prev ? { ...prev, ...coll } : { ...coll };
    if (!Array.isArray(coll.items) && prev && Array.isArray(prev.items)) {
      merged.items = prev.items;
      merged.items_loaded = prev.items_loaded;
      if (coll.changed_item && coll.changed_item.id) {
        const iIdx = merged.items.findIndex((x) => Number(x.id) === Number(coll.changed_item.id));
        if (iIdx >= 0) {
          merged.items[iIdx] = { ...merged.items[iIdx], ...coll.changed_item };
        }
      }
    }
    delete merged.changed_item;

    if (idx >= 0) {
      state.collections[idx] = merged;
    } else {
      state.collections.unshift(merged);
    }

    renderInstalledCollections();
    applyStatusUI();

    if (prevStatus && prevStatus !== merged.status) {
      if (merged.status === "completed") {
        toast("Collection Complete", `"${merged.name}" finished installing!`, "ok", 6000);
        if (!merged.auto_deploy) {
          loadMods();
          loadStatus();
          loadPlugins();
        }
      } else if (merged.status === "completed_with_errors") {
        toast("Collection Finished with Errors", merged.error || `"${merged.name}" completed with some failed mods.`, "warn", 6500);
        loadMods();
        loadStatus();
      } else if (merged.status === "failed") {
        toast("Collection Failed", merged.error || `"${merged.name}" encountered an error.`, "error", 6500);
      }
    }
  }

  function handleCollectionItemProgress(payload) {
    if (!payload || !payload.collection_id || !payload.item_id) return;
    const coll = state.collections.find((c) => c.id === payload.collection_id);
    if (!coll) return;

    // Update loaded items list if present
    if (Array.isArray(coll.items)) {
      const item = coll.items.find((i) => Number(i.id) === Number(payload.item_id));
      if (item) {
        item.status = payload.status || item.status;
        if (payload.bytes_downloaded !== undefined) item.bytes_downloaded = Number(payload.bytes_downloaded);
        if (payload.size_bytes !== undefined) item.size_bytes = Number(payload.size_bytes);
        if (payload.bytes_per_sec !== undefined) item.bytes_per_sec = Number(payload.bytes_per_sec);
        if (payload.percent !== undefined) item.percent = Number(payload.percent);
      }
    }

    // Update active_items array in place
    if (!Array.isArray(coll.active_items)) coll.active_items = [];
    const aIdx = coll.active_items.findIndex((i) => Number(i.id) === Number(payload.item_id));
    if (aIdx >= 0) {
      const activeItem = coll.active_items[aIdx];
      const prevSt = activeItem.status;
      activeItem.status = payload.status || activeItem.status;
      if (payload.bytes_downloaded !== undefined) activeItem.bytes_downloaded = Number(payload.bytes_downloaded);
      if (payload.size_bytes !== undefined) activeItem.size_bytes = Number(payload.size_bytes);
      if (payload.bytes_per_sec !== undefined) activeItem.bytes_per_sec = Number(payload.bytes_per_sec);
      if (payload.percent !== undefined) activeItem.percent = Number(payload.percent);

      // Fast in-place DOM update for active download bar
      const row = document.querySelector(`.coll-transfer-row[data-coll-item-id="${payload.item_id}"]`);
      if (row && prevSt === activeItem.status && activeItem.status === "downloading") {
        const fill = row.querySelector(".progress-fill");
        const meta = row.querySelector(".coll-transfer-meta");
        const pct = Number(activeItem.percent || 0);
        if (fill) fill.style.width = `${pct}%`;
        if (meta) {
          const spd = formatSpeed(activeItem.bytes_per_sec);
          meta.textContent = `${pct.toFixed(1)}% · ${formatBytes(activeItem.bytes_downloaded)}${activeItem.size_bytes ? " / " + formatBytes(activeItem.size_bytes) : ""}${spd ? " · " + spd : ""}`;
        }
        return;
      }
    }

    if (Array.isArray(coll.items)) {
      coll.active_items = coll.items.filter((i) => i.status === "downloading" || i.status === "installing");
    }
    renderInstalledCollections();
  }

  function renderInstalledCollections() {
    const listEl = $("collections-installed-list");
    if (!listEl) return;

    if (!state.collections.length) {
      listEl.innerHTML = `<div class="empty-inline muted">No collections installed for ${escapeHtml(activeGame().display_name)} yet. Inspect or browse a collection below to get started.</div>`;
      return;
    }

    listEl.innerHTML = state.collections
      .map((c) => {
        const st = String(c.status || "paused").toLowerCase();
        const isRunning = Boolean(c.is_running || st === "running");
        const pct = Number(c.percent || 0);
        const pillCls =
          st === "completed"
            ? "pill-ok"
            : isRunning
              ? "pill-warn"
              : st === "failed" || st === "completed_with_errors"
                ? "pill-err"
                : "pill-muted";
        const statusLabel = st.replace(/_/g, " ").toUpperCase();
        const pic = safeUrl(c.picture_url || "");
        const items = Array.isArray(c.items) ? c.items : [];
        const activeItems = Array.isArray(c.active_items)
          ? c.active_items
          : items.filter((i) => i.status === "downloading" || i.status === "installing");
        const isExpanded = state.collectionsExpandedIds.has(c.id);
        const itemFlt = state.collectionsItemFilter[c.id] || "all";

        const activeHtml =
          isRunning && activeItems.length > 0
            ? `<div class="coll-active-transfers">
                ${activeItems
                  .map((ai) => {
                    const aiPct = Number(ai.percent || 0);
                    const spd = ai.status === "downloading" ? formatSpeed(ai.bytes_per_sec) : "";
                    const metaTxt =
                      ai.status === "installing"
                        ? "Extracting & staging..."
                        : `${aiPct.toFixed(1)}% · ${formatBytes(ai.bytes_downloaded)}${ai.size_bytes ? " / " + formatBytes(ai.size_bytes) : ""}${spd ? " · " + spd : ""}`;
                    return `
                      <div class="coll-transfer-row" data-coll-item-id="${escapeHtml(String(ai.id))}">
                        <div class="coll-transfer-head">
                          <span class="truncate"><strong>${escapeHtml(ai.mod_name)}</strong></span>
                          <span class="mono muted coll-transfer-meta">${escapeHtml(metaTxt)}</span>
                        </div>
                        <div class="progress-track" style="height:5px;">
                          <div class="progress-fill" style="width:${ai.status === "installing" ? 100 : aiPct}%"></div>
                        </div>
                      </div>
                    `;
                  })
                  .join("")}
              </div>`
            : "";

        let itemsDrawerHtml = "";
        if (isExpanded) {
          const qItem = String(state.collectionsItemSearch[c.id] || "").trim().toLowerCase();
          const pendingCount = items.filter((it) => it.status === "pending" || it.status === "downloading" || it.status === "installing").length;
          const filteredItems = items.filter((it) => {
            if (itemFlt === "installed" && !(it.status === "installed" || it.status === "skipped")) return false;
            if (itemFlt === "failed" && it.status !== "failed") return false;
            if (itemFlt === "manual" && it.status !== "manual_required") return false;
            if (itemFlt === "pending" && !(it.status === "pending" || it.status === "downloading" || it.status === "installing")) return false;
            if (qItem) {
              const hay = `${it.mod_name || ""} ${it.file_name || ""} ${it.error || ""}`.toLowerCase();
              if (!hay.includes(qItem)) return false;
            }
            return true;
          });
          const itemLim = Number(state.collectionsItemLimit[c.id] || 100);
          const visItems = filteredItems.slice(0, itemLim);
          const remItems = filteredItems.length - visItems.length;
          itemsDrawerHtml = `
            <div class="coll-preview-box">
              <div class="coll-preview-toolbar">
                <div class="segmented" data-coll-item-filter-cid="${escapeHtml(c.id)}">
                  <button class="seg-btn ${itemFlt === "all" ? "active" : ""}" data-flt="all" type="button">All (${Number(c.total_mods || items.length)})</button>
                  <button class="seg-btn ${itemFlt === "installed" ? "active" : ""}" data-flt="installed" type="button">Installed (${Number(c.completed_mods || 0) + Number(c.skipped_mods || 0)})</button>
                  <button class="seg-btn ${itemFlt === "pending" ? "active" : ""}" data-flt="pending" type="button">Pending (${pendingCount})</button>
                  <button class="seg-btn ${itemFlt === "failed" ? "active" : ""}" data-flt="failed" type="button">Failed (${Number(c.failed_mods || 0)})</button>
                  <button class="seg-btn ${itemFlt === "manual" ? "active" : ""}" data-flt="manual" type="button">Manual (${Number(c.manual_mods || 0)})</button>
                </div>
                <input type="search" class="input coll-drawer-search" data-cid="${escapeHtml(c.id)}" style="max-width:220px;" placeholder="Filter mods..." value="${escapeHtml(state.collectionsItemSearch[c.id] || "")}" />
              </div>
              <div class="coll-preview-list" style="max-height:280px;">
                ${
                  visItems.length === 0
                    ? `<div class="empty-inline muted">No items in this category.</div>`
                    : visItems
                        .map((it) => {
                          const ist = String(it.status || "pending");
                          const iPill =
                            ist === "installed" || ist === "skipped"
                              ? "pill-ok"
                              : ist === "failed"
                                ? "pill-err"
                                : ist === "manual_required" || ist === "downloading" || ist === "installing"
                                  ? "pill-warn"
                                  : "pill-muted";
                          const extUrl = safeUrl(it.external_url || "");
                          return `
                            <div class="coll-item-row ${ist === "failed" ? "is-failed" : ist === "downloading" || ist === "installing" ? "is-active" : ""}">
                              <div class="coll-item-main">
                                <div class="coll-item-title-row">
                                  <strong>${escapeHtml(it.mod_name)}</strong>
                                  <span class="pill ${iPill}">${escapeHtml(ist.replace(/_/g, " ").toUpperCase())}</span>
                                  ${it.has_fomod_choices ? `<span class="pill pill-blue">FOMOD Auto</span>` : ""}
                                </div>
                                <div class="muted small mono truncate">
                                  Phase ${Number(it.phase || 0)}${it.file_name ? ` · ${escapeHtml(it.file_name)}` : ""}${it.size_bytes ? ` · ${formatBytes(it.size_bytes)}` : ""}
                                </div>
                                ${it.error ? `<div class="small" style="color:var(--crimson);margin-top:2px;">${escapeHtml(it.error)}</div>` : ""}
                              </div>
                              ${
                                ist === "manual_required" && extUrl
                                  ? `<a class="btn btn-amber btn-xs" href="${escapeHtml(extUrl)}" target="_blank" rel="noopener noreferrer">Download Manually ↗</a>`
                                  : ""
                              }
                            </div>
                          `;
                        })
                        .join("")
                }
                ${
                  remItems > 0
                    ? `<div class="coll-preview-more">
                        <button class="btn btn-secondary btn-sm btn-coll-drawer-more" data-cid="${escapeHtml(c.id)}" type="button">Show More (${remItems} remaining)</button>
                      </div>`
                    : ""
                }
              </div>
            </div>
          `;
        }

        const canResume = !isRunning && (st === "paused" || st === "failed" || st === "cancelled" || st === "completed_with_errors");

        return `
          <div class="coll-run-card ${isRunning ? "is-running" : ""}" data-coll-id="${escapeHtml(c.id)}">
            <div class="coll-run-top">
              <div class="coll-run-head-left">
                ${pic ? `<img class="coll-run-thumb" data-fallback-hide="1" src="${escapeHtml(pic)}" alt="" />` : ""}
                <div class="flex-1">
                  <div class="coll-item-title-row">
                    <strong>${escapeHtml(c.name || c.slug)}</strong>
                    <span class="pill ${pillCls}">${escapeHtml(statusLabel)}</span>
                    <span class="pill pill-muted mono">Rev #${Number(c.revision_number || 1)}</span>
                    ${c.manifest_loaded ? `<span class="pill pill-blue" title="Loaded collection.json FOMOD choices & conflict rules">manifest ✓</span>` : ""}
                  </div>
                  <div class="muted small">
                    by ${escapeHtml(c.author || "Unknown")} · <span class="mono">${escapeHtml(c.slug)}</span>
                  </div>
                </div>
              </div>
              <div class="btn-group">
                ${
                  isRunning
                    ? `<button class="btn btn-secondary btn-sm btn-coll-pause" data-cid="${escapeHtml(c.id)}" type="button">Pause</button>
                       <button class="btn btn-danger-outline btn-sm btn-coll-cancel" data-cid="${escapeHtml(c.id)}" type="button">Cancel</button>`
                    : ""
                }
                ${
                  canResume
                    ? `<button class="btn btn-primary btn-sm btn-coll-resume" data-cid="${escapeHtml(c.id)}" type="button">${Number(c.failed_mods || 0) > 0 ? "Retry Failed / Resume" : "Resume"}</button>`
                    : ""
                }
                <button class="btn btn-secondary btn-sm btn-coll-toggle-items" data-cid="${escapeHtml(c.id)}" type="button">${isExpanded ? "Hide Mods" : `Mods (${Number(c.total_mods || items.length)})`}</button>
                ${
                  !isRunning
                    ? `<button class="btn btn-danger-outline btn-sm btn-coll-delete" data-cid="${escapeHtml(c.id)}" type="button">Remove</button>`
                    : ""
                }
              </div>
            </div>

            <div>
              <div class="coll-run-stats">
                <span class="mono">${pct.toFixed(1)}% (${Number(c.processed_mods || 0)} / ${Number(c.total_mods || 0)} mods)</span>
                <div class="btn-group">
                  <span class="pill pill-ok mono">${Number(c.completed_mods || 0)} installed</span>
                  ${c.skipped_mods ? `<span class="pill pill-muted mono">${Number(c.skipped_mods)} skipped</span>` : ""}
                  ${c.failed_mods ? `<span class="pill pill-err mono">${Number(c.failed_mods)} failed</span>` : ""}
                  ${c.manual_mods ? `<span class="pill pill-warn mono">${Number(c.manual_mods)} manual</span>` : ""}
                </div>
              </div>
              <div class="progress-track" style="margin-top:6px;">
                <div class="progress-fill" style="width:${pct}%"></div>
              </div>
            </div>

            ${c.error ? `<div class="small" style="color:var(--crimson);">${escapeHtml(c.error)}</div>` : ""}
            ${activeHtml}
            ${itemsDrawerHtml}
          </div>
        `;
      })
      .join("");
  }

  async function pauseCollectionById(cid, btn) {
    setButtonLoading(btn, true, "Pausing...");
    try {
      const data = await apiFetch(`/api/collections/${encodeURIComponent(cid)}/pause`, { method: "POST" });
      if (data.collection) upsertCollectionInState(data.collection);
      toast("Collection Paused", "Active transfers paused. Resume anytime.", "info");
    } catch (err) {
      toast("Pause Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function resumeCollectionById(cid, btn) {
    setButtonLoading(btn, true, "Resuming...");
    try {
      const data = await apiFetch(`/api/collections/${encodeURIComponent(cid)}/resume`, {
        method: "POST",
        body: { retry_failed: true },
      });
      if (data.collection) upsertCollectionInState(data.collection);
      toast("Collection Resumed", "Continuing remaining & failed mods...", "ok");
    } catch (err) {
      toast("Resume Failed", err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function cancelCollectionById(cid, btn) {
    const conf = await confirmDialog({
      title: "Cancel Collection Install?",
      message: "Stops pending downloads for this collection. Already-installed mods stay in your mod list.",
      confirmText: "Cancel Install",
      danger: true,
    });
    if (!conf.confirmed) return;
    setButtonLoading(btn, true, "Cancelling...");
    try {
      const data = await apiFetch(`/api/collections/${encodeURIComponent(cid)}/cancel`, { method: "POST" });
      if (data.collection) upsertCollectionInState(data.collection);
      toast("Collection Cancelled", "Stopped remaining collection downloads.", "info");
    } catch (err) {
      toast("Cancel Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function deleteCollectionById(cid, btn) {
    const coll = state.collections.find((c) => c.id === cid);
    const cname = (coll && coll.name) || "this collection";
    const conf = await confirmDialog({
      title: "Remove Collection?",
      message: `Remove "${cname}" from your tracked collections list?`,
      confirmText: "Remove",
      checkboxLabel: "Also uninstall all mods installed by this collection",
      danger: true,
    });
    if (!conf.confirmed) return;
    setButtonLoading(btn, true, "Removing...");
    try {
      const qs = conf.checked ? "?uninstall_mods=1" : "?uninstall_mods=0";
      const res = await apiFetch(`/api/collections/${encodeURIComponent(cid)}${qs}`, { method: "DELETE" });
      state.collections = state.collections.filter((c) => c.id !== cid);
      state.collectionsExpandedIds.delete(cid);
      renderInstalledCollections();
      applyStatusUI();
      if (conf.checked) {
        toast("Collection Removed", `Removed collection and uninstalled ${Number(res.removed_mods || 0)} mod(s).`, "ok");
        loadMods();
        loadStatus();
        loadPlugins();
      } else {
        toast("Collection Removed", `"${cname}" removed from history.`, "info");
      }
    } catch (err) {
      toast("Remove Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  // ================= TAB 4: DOWNLOADS & MANUAL IMPORT =================

  function renderArchiveTools() {
    const strip = $("archive-tools-strip");
    if (!strip) return;
    const tools = state.archiveTools || {};
    const pills = [`<span class="pill pill-ok mono" title="Built-in Python zipfile">zip ✓</span>`];
    const has7z = Boolean(tools.supports_7z || tools["7zzs"] || tools["7zz"] || tools["7z"] || tools.bsdtar || tools.unar);
    const hasFullRar = Boolean(tools.has_full_rar || tools.unrar || tools["7zzs"] || tools["7zz"] || tools.unar);
    const hasAnyRar = Boolean(tools.supports_rar || hasFullRar || tools.bsdtar);
    pills.push(
      `<span class="pill ${has7z ? "pill-ok" : "pill-warn"} mono" title="${has7z ? ".7z extraction available" : "Install p7zip-full/7zip (Mint) or static 7zzs (SteamOS)"}">7z ${has7z ? "✓" : "✕"}</span>`
    );
    pills.push(
      `<span class="pill ${hasFullRar ? "pill-ok" : hasAnyRar ? "pill-blue" : "pill-warn"} mono" title="${hasFullRar ? "Full RAR/RAR5 extraction available" : hasAnyRar ? "Basic RAR4 via bsdtar (install unrar or 7zzs for RAR5)" : "Install unrar (Mint) or static 7zzs (SteamOS)"}">rar ${hasFullRar ? "✓" : hasAnyRar ? "~" : "✕"}</span>`
    );
    if (tools["7zzs"]) {
      pills.push(`<span class="pill pill-ok mono">7zzs ✓</span>`);
    } else if (tools.bsdtar) {
      pills.push(`<span class="pill pill-ok mono">bsdtar ✓</span>`);
    }
    strip.innerHTML = pills.join("");
  }

  async function loadDownloads() {
    try {
      const data = await apiFetch("/api/downloads");
      state.downloads = Array.isArray(data.downloads) ? data.downloads : [];
      state.localArchives = Array.isArray(data.local_archives) ? data.local_archives : [];
      renderDownloadsQueue();
      renderLocalArchives();
      applyStatusUI();
    } catch (err) {
      toast("Failed to Load Downloads", err.message, "error");
    }
  }

  function upsertDownloadInState(rec) {
    if (!rec || !rec.id) return;
    const idx = state.downloads.findIndex((d) => d.id === rec.id);
    const prevStatus = idx >= 0 ? state.downloads[idx].status : null;

    if (idx >= 0) {
      state.downloads[idx] = { ...state.downloads[idx], ...rec };
    } else {
      state.downloads.unshift(rec);
    }

    // Fast in-place progress update if status didn't change and row exists
    const escId = window.CSS && CSS.escape ? CSS.escape(rec.id) : String(rec.id).replace(/"/g, '\\"');
    const existingRow = document.querySelector(`[data-download-id="${escId}"]`);
    if (existingRow && prevStatus === rec.status && rec.status === "downloading") {
      const fill = existingRow.querySelector(".progress-fill");
      const stats = existingRow.querySelector(".download-stats");
      const pct = Number(rec.percent || 0);
      if (fill) fill.style.width = `${pct}%`;
      if (stats) {
        const spd = formatSpeed(rec.bytes_per_sec);
        stats.textContent = `${pct.toFixed(1)}% · ${formatBytes(rec.bytes_downloaded)}${rec.total_bytes ? " / " + formatBytes(rec.total_bytes) : ""}${spd ? " · " + spd : ""}`;
      }
      applyStatusUI();
      return;
    }

    renderDownloadsQueue();
    applyStatusUI();

    if (prevStatus && prevStatus !== "completed" && rec.status === "completed") {
      toast("Download Complete", `${rec.file_name || rec.mod_name} is ready to install.`, "ok");
      loadDownloads();
    } else if (prevStatus && prevStatus !== "failed" && rec.status === "failed") {
      toast("Download Failed", rec.error || rec.file_name || "Download error.", "error", 6000);
    }
  }

  function renderDownloadsQueue() {
    const list = $("downloads-queue-list");
    if (!state.downloads.length) {
      list.innerHTML = `<div class="empty-inline muted">No Nexus downloads in queue yet.</div>`;
      return;
    }

    list.innerHTML = state.downloads
      .map((dl) => {
        const st = String(dl.status || "queued").toLowerCase();
        const pct = Number(dl.percent || 0);
        const pillCls =
          st === "completed"
            ? "pill-ok"
            : st === "downloading" || st === "queued"
              ? "pill-warn"
              : st === "failed"
                ? "pill-err"
                : "pill-muted";
        const spd = st === "downloading" ? formatSpeed(dl.bytes_per_sec) : "";
        const statsText =
          st === "completed"
            ? `100% · ${formatBytes(dl.total_bytes || dl.bytes_downloaded)}`
            : `${pct.toFixed(1)}% · ${formatBytes(dl.bytes_downloaded)}${dl.total_bytes ? " / " + formatBytes(dl.total_bytes) : ""}${spd ? " · " + spd : ""}`;

        return `
          <div class="download-item" data-download-id="${escapeHtml(dl.id)}">
            <div class="download-top">
              <div class="download-meta">
                <div class="download-title-row">
                  <strong>${escapeHtml(dl.mod_name || dl.file_name || "Download")}</strong>
                  <span class="pill ${pillCls}">${escapeHtml(st.toUpperCase())}</span>
                </div>
                <div class="mono small muted truncate">${escapeHtml(dl.file_name || dl.dest_path || "")}</div>
                ${dl.error ? `<div class="small" style="color:var(--crimson);margin-top:3px;">${escapeHtml(dl.error)}</div>` : ""}
              </div>
              <div class="btn-group">
                ${
                  st === "downloading" || st === "queued"
                    ? `<button class="btn btn-danger-outline btn-sm btn-dl-cancel" data-dl-id="${escapeHtml(dl.id)}" type="button">Cancel</button>`
                    : ""
                }
                ${
                  st === "completed" && dl.dest_path && dl.file_exists !== false
                    ? `<button class="btn btn-primary btn-sm btn-dl-install" data-dl-id="${escapeHtml(dl.id)}" type="button">Install</button>`
                    : st === "completed" && dl.file_exists === false
                      ? `<span class="pill pill-warn" title="Archive file is no longer on disk — re-download from Nexus">File Missing</span>`
                      : ""
                }
                ${
                  st !== "downloading" && st !== "queued"
                    ? `<button class="btn btn-secondary btn-sm btn-dl-delete" data-dl-id="${escapeHtml(dl.id)}" type="button">Remove</button>`
                    : ""
                }
              </div>
            </div>
            ${
              st === "downloading" || st === "queued"
                ? `<div class="download-progress-row">
                    <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
                    <span class="download-stats mono">${escapeHtml(statsText)}</span>
                  </div>`
                : `<div class="download-stats mono">${escapeHtml(statsText)}</div>`
            }
          </div>
        `;
      })
      .join("");
  }

  function renderLocalArchives() {
    const list = $("local-archives-list");
    if (!state.localArchives.length) {
      list.innerHTML = `<div class="empty-inline muted">No mod archives found in your downloads folder. Drop a file above or set a Watch Folder in Settings.</div>`;
      return;
    }

    list.innerHTML = state.localArchives
      .map(
        (arch, idx) => `
        <div class="archive-item">
          <div class="download-meta">
            <div class="download-title-row">
              <strong class="mono">${escapeHtml(arch.name)}</strong>
              ${arch.source ? `<span class="pill pill-muted">${escapeHtml(arch.source)}</span>` : ""}
            </div>
            <div class="muted small">
              <span>${formatBytes(arch.size)}</span>
              ${arch.mtime ? ` · ${formatDate(arch.mtime)}` : ""}
              · <span class="mono">${escapeHtml(arch.path)}</span>
            </div>
          </div>
          <button class="btn btn-primary btn-sm btn-local-install" data-arch-idx="${idx}" type="button">Install</button>
        </div>
      `
      )
      .join("");
  }

  async function uploadArchiveFile(file) {
    if (!file) return;
    const progressWrap = $("upload-progress-wrap");
    const progressText = $("upload-progress-text");
    progressText.textContent = `Uploading & analyzing ${file.name} (${formatBytes(file.size)})...`;
    progressWrap.classList.remove("hidden");

    try {
      const token = getSessionToken();
      const res = await fetch("/api/install/upload", {
        method: "POST",
        headers: {
          "X-Filename": encodeURIComponent(file.name),
          "Content-Type": "application/octet-stream",
          ...(token ? { "X-VaultLink-Token": token } : {}),
        },
        body: file,
      });
      const text = await res.text();
      let data = {};
      try {
        data = text ? JSON.parse(text) : {};
      } catch (_e) {
        data = { error: text };
      }
      if (!res.ok) {
        throw new Error(data.error || `Upload failed (HTTP ${res.status})`);
      }
      handlePrepareResponse(data);
      loadDownloads();
    } catch (err) {
      toast("Archive Upload Failed", err.message, "error", 6500);
    } finally {
      progressWrap.classList.add("hidden");
      $("file-upload-input").value = "";
    }
  }

  async function prepareInstallFromArchive(payload, btn) {
    setButtonLoading(btn, true, "Analyzing...");
    try {
      const data = await apiFetch("/api/install/prepare", {
        method: "POST",
        body: payload,
      });
      handlePrepareResponse(data);
    } catch (err) {
      toast("Prepare Install Failed", err.message, "error", 6500);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function handlePrepareResponse(data) {
    if (!data) return;
    if (data.status === "f4se_detected") {
      handleF4seDetectedPrompt(data);
      return;
    }
    if (data.status === "installed") {
      toast("Mod Installed", `"${(data.mod && data.mod.name) || "Mod"}" installed successfully.`, "ok");
      loadMods();
      loadStatus();
      loadPlugins();
      return;
    }
    if (data.status === "ready" || data.status === "fomod_required") {
      openInstallModal(data);
    } else {
      toast("Unexpected Response", `Install status: ${data.status || "unknown"}`, "warn");
    }
  }

  // ================= TAB 5: PLUGINS (LOAD ORDER) =================

  function applyPluginsPayload(pPayload, { resetLootNotes = false, fallbackLocked } = {}) {
    const g = activeGame();
    const prev = state.pluginsMeta || {};
    if (Array.isArray(pPayload)) {
      state.plugins = pPayload;
      if (resetLootNotes) {
        state.pluginsMeta = { ...prev, lootNotes: [] };
      }
      return;
    }
    if (!pPayload || typeof pPayload !== "object") return;
    state.plugins = Array.isArray(pPayload.plugins) ? pPayload.plugins : [];
    const defaultLocked =
      fallbackLocked !== undefined
        ? Boolean(fallbackLocked)
        : Boolean(state.config && state.config.lock_plugins_txt);
    state.pluginsMeta = {
      ...prev,
      full_plugin_count: Number(pPayload.full_plugin_count ?? 0),
      medium_plugin_count: Number(pPayload.medium_plugin_count ?? prev.medium_plugin_count ?? 0),
      light_plugin_count: Number(pPayload.light_plugin_count ?? 0),
      limit: Number(pPayload.limit ?? prev.limit ?? g.max_full_plugins ?? 254),
      supports_esl:
        pPayload.supports_esl !== undefined
          ? Boolean(pPayload.supports_esl)
          : prev.supports_esl !== undefined
            ? Boolean(prev.supports_esl)
            : Boolean(g.supports_esl),
      supports_medium_masters:
        pPayload.supports_medium_masters !== undefined
          ? Boolean(pPayload.supports_medium_masters)
          : prev.supports_medium_masters !== undefined
            ? Boolean(prev.supports_medium_masters)
            : Boolean(g.supports_medium_masters),
      load_order_mode: pPayload.load_order_mode || prev.load_order_mode || g.load_order_mode || "text_asterisk",
      warnings: Array.isArray(pPayload.warnings) ? pPayload.warnings : [],
      plugins_txt_path: pPayload.plugins_txt_path ?? prev.plugins_txt_path ?? "",
      locked: pPayload.locked !== undefined ? Boolean(pPayload.locked) : defaultLocked,
      masterlist: pPayload.masterlist || prev.masterlist || null,
      lootNotes: resetLootNotes ? [] : Array.isArray(prev.lootNotes) ? prev.lootNotes : [],
    };
  }

  async function loadPlugins() {
    try {
      const data = await apiFetch("/api/plugins");
      applyPluginsPayload(data, { resetLootNotes: true });
      state.pluginsDirty = false;
      renderPlugins();
    } catch (err) {
      toast("Failed to Load Plugins", err.message, "error");
    }
  }

  function recomputeLocalPluginSlots() {
    const supportsEsl = Boolean(state.pluginsMeta.supports_esl);
    const supportsMed = Boolean(state.pluginsMeta.supports_medium_masters);
    let fullCount = 0;
    let mediumCount = 0;
    let lightCount = 0;
    for (let i = 0; i < state.plugins.length; i += 1) {
      const p = state.plugins[i];
      p.load_index = i;
      if (p.is_official) {
        p.enabled = true;
      }
      if (p.enabled) {
        if (supportsMed && p.is_medium) {
          p.load_slot = `FD ${mediumCount.toString(16).toUpperCase().padStart(2, "0")}`;
          mediumCount += 1;
        } else if (supportsEsl && p.is_light) {
          p.load_slot = `FE ${lightCount.toString(16).toUpperCase().padStart(3, "0")}`;
          lightCount += 1;
        } else {
          p.load_slot = fullCount.toString(16).toUpperCase().padStart(2, "0");
          fullCount += 1;
        }
      } else {
        p.load_slot = "";
      }
    }
    state.pluginsMeta.full_plugin_count = fullCount;
    state.pluginsMeta.medium_plugin_count = mediumCount;
    state.pluginsMeta.light_plugin_count = lightCount;
  }

  function renderPlugins() {
    const meta = state.pluginsMeta;
    const fullEl = $("plugin-full-count");
    fullEl.textContent = `${meta.full_plugin_count} / ${meta.limit}`;
    fullEl.className = `mono stat-val ${meta.full_plugin_count > meta.limit ? "err" : meta.full_plugin_count > 220 ? "warn" : ""}`;
    if ($("plugin-medium-count")) {
      $("plugin-medium-count").textContent = `${Number(meta.medium_plugin_count || 0)} / 256`;
    }
    $("plugin-light-count").textContent = String(meta.light_plugin_count);
    $("plugins-txt-path").textContent = meta.plugins_txt_path || "Proton prefix not configured";
    $("plugins-lock-toggle").checked = Boolean(meta.locked);
    const lootStatusEl = $("plugins-loot-status");
    if (lootStatusEl) {
      const ml = meta.masterlist;
      if (ml && ml.cached) {
        lootStatusEl.textContent = `LOOT (${ml.plugin_count} rules)`;
        lootStatusEl.title = `Cached ${ml.updated_at || ""} from ${ml.source_url || "LOOT"}`;
      } else {
        lootStatusEl.textContent = "Built-in + MAST";
        lootStatusEl.title = `Click 'Update LOOT List' to download full community ${activeGame().display_name} sorting rules`;
      }
    }

    // Sidebar badge
    const pBadge = $("badge-plugins");
    pBadge.textContent = String(meta.full_plugin_count + Number(meta.medium_plugin_count || 0) + meta.light_plugin_count);
    pBadge.className = `nav-badge mono ${meta.warnings.length > 0 || meta.full_plugin_count > meta.limit ? "badge-warn" : ""}`;

    // Unsaved banner
    $("plugins-unsaved-banner").classList.toggle("hidden", !state.pluginsDirty);

    // Warnings
    const warnWrap = $("plugins-warnings");
    if (meta.warnings.length > 0) {
      warnWrap.innerHTML = meta.warnings
        .map((w) => `<div class="alert-banner alert-err"><span>${escapeHtml(w)}</span></div>`)
        .join("");
      warnWrap.classList.remove("hidden");
    } else {
      warnWrap.innerHTML = "";
      warnWrap.classList.add("hidden");
    }

    const lootNotesWrap = $("plugins-loot-notes");
    if (lootNotesWrap) {
      const notes = Array.isArray(meta.lootNotes) ? meta.lootNotes : [];
      if (notes.length > 0) {
        lootNotesWrap.innerHTML = notes
          .map((n) => {
            const cls = n.level === "err" ? "alert-err" : n.level === "warn" ? "alert-warn" : "alert-info";
            return `<div class="alert-banner ${cls}"><span>${escapeHtml(n.text)}</span></div>`;
          })
          .join("");
        lootNotesWrap.classList.remove("hidden");
      } else {
        lootNotesWrap.innerHTML = "";
        lootNotesWrap.classList.add("hidden");
      }
    }

    const tbody = $("plugins-tbody");
    const emptyEl = $("plugins-empty");
    const tableWrap = $("plugins-table").closest(".table-wrap");

    if (state.plugins.length === 0) {
      tbody.innerHTML = "";
      tableWrap.classList.add("hidden");
      emptyEl.classList.remove("hidden");
      return;
    }

    tableWrap.classList.remove("hidden");
    emptyEl.classList.add("hidden");

    const len = state.plugins.length;
    tbody.innerHTML = state.plugins
      .map((p, idx) => {
        const isLockedOrder = Boolean(p.is_official);
        const missing = Array.isArray(p.missing_masters) ? p.missing_masters : [];
        const masters = Array.isArray(p.masters) ? p.masters : [];
        const slotCls = !p.enabled
          ? "off"
          : (meta.supports_esl && p.is_light) || (meta.supports_medium_masters && p.is_medium)
            ? "light"
            : "";
        const flags = [];
        if (p.is_official) flags.push(`<span class="pill pill-muted">OFFICIAL</span>`);
        if (p.is_cc) flags.push(`<span class="pill pill-blue">CC</span>`);
        if (p.is_master) flags.push(`<span class="pill pill-warn">MASTER</span>`);
        if (p.is_medium) flags.push(`<span class="pill pill-blue">MEDIUM</span>`);
        if (p.is_light) flags.push(`<span class="pill pill-blue">ESL</span>`);
        if (missing.length > 0) {
          flags.push(
            `<span class="pill pill-err" title="Missing or out-of-order masters: ${escapeHtml(missing.join(", "))}">MISSING MASTER</span>`
          );
        }

        const prevLocked = idx > 0 && Boolean(state.plugins[idx - 1].is_official);

        return `
          <tr class="${p.enabled ? "" : "row-disabled"}" draggable="${isLockedOrder ? "false" : "true"}" data-plugin-fn="${escapeHtml(p.filename)}">
            <td class="col-order">
              <div class="prio-cell">
                <span class="drag-handle ${isLockedOrder ? "locked" : ""}" title="${isLockedOrder ? "Official master order is locked" : "Drag to reorder"}">⋮⋮</span>
                <button class="icon-btn btn-plugin-up" data-idx="${idx}" ${isLockedOrder || idx <= 0 || prevLocked ? "disabled" : ""} type="button" title="Move Up">↑</button>
                <button class="icon-btn btn-plugin-down" data-idx="${idx}" ${isLockedOrder || idx >= len - 1 ? "disabled" : ""} type="button" title="Move Down">↓</button>
              </div>
            </td>
            <td class="col-check">
              <input type="checkbox" class="plugin-enable-cb" data-idx="${idx}" ${p.enabled ? "checked" : ""} ${p.is_official ? "disabled" : ""} />
            </td>
            <td class="col-slot">
              <span class="slot-badge mono ${slotCls}">${escapeHtml(p.load_slot || "—")}</span>
            </td>
            <td>
              <div class="mono" style="font-weight:600;">${escapeHtml(p.filename)}</div>
              ${masters.length > 0 ? `<div class="muted small mono">Masters: ${escapeHtml(masters.join(", "))}</div>` : ""}
              ${missing.length > 0 ? `<div class="small" style="color:var(--crimson);">Missing/unordered: ${escapeHtml(missing.join(", "))}</div>` : ""}
            </td>
            <td><div class="plugin-flags">${flags.join("")}</div></td>
            <td>${p.mod_name ? escapeHtml(p.mod_name) : `<span class="muted">Vanilla / Unmanaged</span>`}</td>
            <td class="col-size mono muted">${formatBytes(p.size || 0)}</td>
          </tr>
        `;
      })
      .join("");
  }

  function movePlugin(fromIdx, toIdx) {
    if (fromIdx < 0 || toIdx < 0 || fromIdx >= state.plugins.length || toIdx >= state.plugins.length) return;
    if (state.plugins[fromIdx].is_official || state.plugins[toIdx].is_official) return;
    const [item] = state.plugins.splice(fromIdx, 1);
    state.plugins.splice(toIdx, 0, item);
    state.pluginsDirty = true;
    recomputeLocalPluginSlots();
    renderPlugins();
  }

  async function updateLootMasterlist() {
    const btn = $("btn-plugins-loot-update");
    setButtonLoading(btn, true, "Updating LOOT...");
    try {
      const data = await apiFetch("/api/plugins/loot-update", { method: "POST" });
      if (data.masterlist) {
        state.pluginsMeta.masterlist = data.masterlist;
      }
      renderPlugins();
      const cnt = data.masterlist ? data.masterlist.plugin_count : 0;
      toast("LOOT Masterlist Updated", `Cached ${cnt} ${activeGame().display_name} LOOT plugin rules.`, "ok");
    } catch (err) {
      toast("LOOT Update Failed", err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function autoSortPlugins() {
    const btn = $("btn-plugins-autosort");
    setButtonLoading(btn, true, "Sorting...");
    try {
      const enabledMap = {};
      for (const p of state.plugins) {
        enabledMap[p.filename] = Boolean(p.enabled);
      }
      const data = await apiFetch("/api/plugins/sort", {
        method: "POST",
        body: { save: false, enabled_map: enabledMap },
      });
      if (Array.isArray(data.plugins)) {
        state.plugins = data.plugins;
      }
      if (data.masterlist) {
        state.pluginsMeta.masterlist = data.masterlist;
      }
      const lootNotes = [];
      for (const inc of data.incompatibilities || []) {
        lootNotes.push({
          level: "err",
          text: `LOOT Incompatibility: ${inc.plugin} is incompatible with ${inc.incompatible_with}.`,
        });
      }
      for (const req of data.missing_requirements || []) {
        lootNotes.push({
          level: "warn",
          text: `LOOT Requirement: ${req.plugin} requires ${req.requires} (not enabled).`,
        });
      }
      for (const msg of (data.messages || []).slice(0, 8)) {
        const lvl = msg.type === "error" ? "err" : msg.type === "warn" ? "warn" : "info";
        lootNotes.push({ level: lvl, text: `LOOT (${msg.plugin}): ${msg.text}` });
      }
      state.pluginsMeta.lootNotes = lootNotes;

      const moved = Number(data.moved_count || 0);
      if (moved > 0) {
        state.pluginsDirty = true;
      }
      recomputeLocalPluginSlots();
      renderPlugins();

      const modeLabel = data.used_loot_masterlist
        ? "LOOT masterlist + MAST"
        : `TES4 MAST + built-in ${activeGame().short_name || "game"} rules`;
      if (moved > 0) {
        toast(
          "Load Order Sorted",
          `Reordered ${moved} plugin(s) using ${modeLabel}. Review and click Save Load Order.`,
          "ok",
          5500
        );
      } else {
        toast("Load Order Already Optimal", `Checked with ${modeLabel} — no changes needed.`, "info");
      }
    } catch (err) {
      toast("Auto-Sort Failed", err.message, "error", 6000);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function savePluginsOrder() {
    const btn = $("btn-plugins-save");
    const bannerBtn = $("btn-plugins-banner-save");
    setButtonLoading(btn, true, "Saving...");
    setButtonLoading(bannerBtn, true, "Saving...");
    try {
      const lockVal = $("plugins-lock-toggle").checked;
      const data = await apiFetch("/api/plugins/save", {
        method: "POST",
        body: {
          plugins: state.plugins.map((p) => ({
            filename: p.filename,
            enabled: Boolean(p.enabled),
            mod_id: p.mod_id ?? null,
            is_official: Boolean(p.is_official),
          })),
          lock_plugins_txt: lockVal,
        },
      });
      state.pluginsDirty = false;
      if (state.config) {
        state.config.lock_plugins_txt = lockVal;
      }
      const pPayload = data.plugins;
      if (pPayload) {
        applyPluginsPayload(pPayload, { resetLootNotes: false, fallbackLocked: lockVal });
      }
      renderPlugins();
      const ptxtName = activeGame().plugins_txt_name || "plugins.txt";
      if (data.write && data.write.written === false) {
        toast("Load Order Not Written", data.write.error || `Could not write ${ptxtName}.`, "warn", 5500);
      } else {
        toast("Load Order Saved", `Updated ${ptxtName}${lockVal ? " (read-only lock enabled)" : ""}.`, "ok");
      }
    } catch (err) {
      toast("Failed to Save Plugins", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
      setButtonLoading(bannerBtn, false);
    }
  }

  // ================= TAB 6: SETTINGS =================

  function populateSettingsForm() {
    const cfg = state.config || {};
    $("cfg-install-path").value = cfg.install_path || "";
    $("cfg-proton-prefix").value = cfg.proton_prefix || "";
    $("cfg-staging-dir").value = cfg.staging_dir || "";
    $("cfg-downloads-dir").value = cfg.downloads_dir || "";
    $("cfg-watch-dir").value = cfg.watch_downloads_dir || "";

    $("cfg-staging-effective").textContent = cfg.effective_staging_dir ? `Effective: ${cfg.effective_staging_dir}` : "";
    $("cfg-downloads-effective").textContent = cfg.effective_downloads_dir ? `Effective: ${cfg.effective_downloads_dir}` : "";

    const method = cfg.deploy_method || "symlink";
    document.querySelectorAll('input[name="deploy_method"]').forEach((r) => {
      r.checked = r.value === method;
    });

    $("cfg-normalize-case").checked = cfg.normalize_case !== false;
    $("cfg-auto-deploy").checked = Boolean(cfg.auto_deploy_on_change);
    $("cfg-lock-plugins").checked = Boolean(cfg.lock_plugins_txt);
  }

  async function handleSaveSettings(e) {
    e.preventDefault();
    const btn = $("btn-settings-save");
    setButtonLoading(btn, true, "Saving...");
    try {
      const selectedMethod =
        (document.querySelector('input[name="deploy_method"]:checked') || {}).value || "symlink";
      const payload = {
        install_path: $("cfg-install-path").value.trim(),
        proton_prefix: $("cfg-proton-prefix").value.trim(),
        staging_dir: $("cfg-staging-dir").value.trim(),
        downloads_dir: $("cfg-downloads-dir").value.trim(),
        watch_downloads_dir: $("cfg-watch-dir").value.trim(),
        deploy_method: selectedMethod,
        normalize_case: $("cfg-normalize-case").checked,
        auto_deploy_on_change: $("cfg-auto-deploy").checked,
        lock_plugins_txt: $("cfg-lock-plugins").checked,
      };
      const data = await apiFetch("/api/config", {
        method: "POST",
        body: payload,
      });
      state.config = data.config || state.config;
      state.health = data.health || state.health;
      populateSettingsForm();
      populateSetupInputs();
      renderHealth();
      applyStatusUI();
      loadF4seStatus();
      loadF4seReleases(false);
      toast("Settings Saved", "Configuration updated.", "ok");
    } catch (err) {
      toast("Save Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function registerNxmHandler() {
    const btn = $("btn-register-nxm");
    const checks = (state.health && state.health.checks) || [];
    const nxmCheck = checks.find((c) => String(c.id || "").toLowerCase().includes("nxm"));
    const checkId = nxmCheck ? nxmCheck.id : "nxm_handler";
    await runHealthFix(checkId, btn);
  }

  // ================= MODAL 1: DIRECTORY & FILE BROWSER =================

  async function openFsBrowser({ targetInputId = null, onSelect = null, mode = "dir", title = "Browse Directory", startPath = "" }) {
    const input = targetInputId ? $(targetInputId) : null;
    const initialPath = startPath || (input ? input.value.trim() : "");

    state.fsModal = {
      open: true,
      targetInputId,
      onSelect: typeof onSelect === "function" ? onSelect : null,
      mode,
      title,
      currentPath: initialPath,
      parentPath: "",
      selectedFile: "",
    };

    $("modal-fs-title").textContent = title;
    $("btn-fs-select").textContent = mode === "file" ? "Select File" : "Select This Directory";
    $("modal-fs").classList.remove("hidden");

    await browseFsPath(initialPath);
  }

  async function browseFsPath(path) {
    const listEl = $("fs-entries-list");
    listEl.innerHTML = `<div class="empty-inline muted">Loading directory...</div>`;
    try {
      const filesFlag = state.fsModal.mode === "file" ? "1" : "0";
      const qs = new URLSearchParams({ path: path || "", files: filesFlag });
      const data = await apiFetch(`/api/fs/browse?${qs.toString()}`);

      state.fsModal.currentPath = data.path || "";
      state.fsModal.parentPath = data.parent || "";
      state.fsModal.selectedFile = "";

      $("fs-path-input").value = state.fsModal.currentPath;
      $("fs-selected-preview").textContent = state.fsModal.currentPath;
      $("btn-fs-up").disabled = !state.fsModal.parentPath || state.fsModal.parentPath === state.fsModal.currentPath;

      // Quick links
      const qlWrap = $("fs-quick-links");
      const links = Array.isArray(data.quick_links) ? data.quick_links : [];
      qlWrap.innerHTML = links
        .map(
          (l) =>
            `<button class="quick-link-btn" data-fs-quick="${escapeHtml(l.path)}" type="button">${escapeHtml(l.label)}</button>`
        )
        .join("");

      // Entries
      const entries = Array.isArray(data.entries) ? data.entries : [];
      if (entries.length === 0) {
        listEl.innerHTML = `<div class="empty-inline muted">This directory is empty.</div>`;
        return;
      }

      listEl.innerHTML = entries
        .map((ent) => {
          const icon = ent.is_dir ? "📁" : ent.is_archive ? "📦" : "📄";
          return `
            <button class="fs-entry" data-fs-path="${escapeHtml(ent.path)}" data-is-dir="${ent.is_dir ? "1" : "0"}" type="button">
              <span class="fs-entry-left">
                <span>${icon}</span>
                <span class="mono truncate">${escapeHtml(ent.name)}</span>
              </span>
              <span class="btn-group">
                ${ent.is_valid_game ? `<span class="pill pill-ok">${escapeHtml(ent.detected_game_name || "Game")} Detected</span>` : ent.is_valid_fo4 ? `<span class="pill pill-ok">Fallout 4 Detected</span>` : ""}
                ${ent.is_archive ? `<span class="pill pill-blue">Archive</span>` : ""}
                ${!ent.is_dir && ent.size ? `<span class="muted small mono">${formatBytes(ent.size)}</span>` : ""}
              </span>
            </button>
          `;
        })
        .join("");
    } catch (err) {
      listEl.innerHTML = `<div class="empty-inline" style="color:var(--crimson);">${escapeHtml(err.message)}</div>`;
    }
  }

  async function runNativePicker() {
    const btn = $("btn-fs-native");
    setButtonLoading(btn, true, "Opening...");
    try {
      const data = await apiFetch("/api/fs/native-pick", {
        method: "POST",
        body: {
          mode: state.fsModal.mode,
          title: state.fsModal.title,
          start_path: state.fsModal.currentPath,
        },
      });
      if (!data.available) {
        toast("System Picker Unavailable", "No desktop file dialog (zenity/kdialog/tkinter) found; continue using the built-in browser.", "info");
        return;
      }
      if (!data.cancelled && data.path) {
        applyFsSelection(data.path);
      }
    } catch (err) {
      toast("System Picker Error", err.message, "warn");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function applyFsSelection(chosenPath) {
    const cb = state.fsModal.onSelect;
    const targetId = state.fsModal.targetInputId;
    state.fsModal.onSelect = null;
    $("modal-fs").classList.add("hidden");
    state.fsModal.open = false;

    if (targetId) {
      const target = $(targetId);
      if (target) {
        target.value = chosenPath;
        target.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    if (typeof cb === "function") {
      cb(chosenPath);
    }
  }

  // ================= MODAL 2: MOD INSTALL & FOMOD WIZARD =================

  function initFomodSelections(fomod) {
    const selections = {};
    const steps = (fomod && Array.isArray(fomod.steps)) ? fomod.steps : [];
    steps.forEach((step, sIdx) => {
      const groups = Array.isArray(step.groups) ? step.groups : [];
      groups.forEach((group, gIdx) => {
        const key = `${sIdx}:${gIdx}`;
        const plugins = Array.isArray(group.plugins) ? group.plugins : [];
        const chosen = [];
        if (group.type === "SelectAll") {
          plugins.forEach((p, pIdx) => {
            if (p.type_descriptor !== "NotUsable") chosen.push(pIdx);
          });
        } else {
          plugins.forEach((p, pIdx) => {
            if (p.default_selected) chosen.push(pIdx);
          });
          if (group.type === "SelectExactlyOne" && chosen.length === 0) {
            const firstUsable = plugins.findIndex((p) => p.type_descriptor !== "NotUsable");
            if (firstUsable >= 0) chosen.push(firstUsable);
          }
          if ((group.type === "SelectExactlyOne" || group.type === "SelectAtMostOne") && chosen.length > 1) {
            chosen.splice(1);
          }
        }
        selections[key] = chosen;
      });
    });
    return selections;
  }

  function openInstallModal(prepareData) {
    const meta = prepareData.metadata || {};
    const fomod = prepareData.fomod || null;
    const defaultName = meta.name || (fomod && fomod.module_name) || "Unnamed Mod";

    state.installModal = {
      open: true,
      sessionId: prepareData.session_id || "",
      status: prepareData.status || "ready",
      analysis: prepareData.analysis || {},
      fomod,
      metadata: meta,
      dependencyCheck: prepareData.dependency_check || null,
      ignoreMissingDeps: false,
      stepIndex: 0,
      selections: fomod ? initFomodSelections(fomod) : {},
      previewedPlugin: null,
      name: defaultName,
      version: meta.version || "",
      author: meta.author || "",
    };

    renderInstallModal();
    $("modal-install").classList.remove("hidden");
  }

  function getFirstPluginInStep(step) {
    if (!step || !Array.isArray(step.groups)) return null;
    for (const g of step.groups) {
      if (Array.isArray(g.plugins) && g.plugins.length > 0) {
        return g.plugins[0];
      }
    }
    return null;
  }

  function validateFomodStep(stepIdx) {
    const fomod = state.installModal.fomod;
    if (!fomod || !Array.isArray(fomod.steps) || !fomod.steps[stepIdx]) {
      return { valid: true, invalidGroups: new Set() };
    }
    const step = fomod.steps[stepIdx];
    const invalidGroups = new Set();
    (step.groups || []).forEach((group, gIdx) => {
      const key = `${stepIdx}:${gIdx}`;
      const sel = state.installModal.selections[key] || [];
      const usableCount = (group.plugins || []).filter((p) => p.type_descriptor !== "NotUsable").length;
      if (group.type === "SelectExactlyOne" && usableCount > 0 && sel.length !== 1) {
        invalidGroups.add(gIdx);
      }
      if (group.type === "SelectAtLeastOne" && usableCount > 0 && sel.length < 1) {
        invalidGroups.add(gIdx);
      }
    });
    return { valid: invalidGroups.size === 0, invalidGroups };
  }

  function renderInstallModal() {
    const im = state.installModal;
    const body = $("install-modal-body");
    const footer = $("install-modal-footer");

    const isFomod = im.status === "fomod_required" && im.fomod;
    const steps = isFomod && Array.isArray(im.fomod.steps) ? im.fomod.steps : [];

    const dep = im.dependencyCheck || {};
    const hasMissingDeps = Boolean(dep.has_missing);
    const hasHardMissingDeps = Boolean(dep.has_hard_missing);
    let depWarningHtml = "";
    if (hasMissingDeps) {
      const items = [];
      for (const mm of dep.missing_masters || []) {
        items.push(`
          <div class="advisor-req-row missing">
            <div class="flex-1">
              <strong class="mono">${escapeHtml(mm.master)}</strong>
              <span class="pill pill-err" style="margin-left:6px;">Missing Master</span>
              <div class="muted small">Required by <span class="mono">${escapeHtml(mm.plugin)}</span></div>
            </div>
          </div>
        `);
      }
      if (dep.missing_f4se) {
        const g = activeGame();
        const seName = g.se_name || "Script Extender";
        const seFull = g.se_full_name || seName;
        items.push(`
          <div class="advisor-req-row missing">
            <div class="flex-1">
              <strong>${escapeHtml(seFull)} (${escapeHtml(seName)})</strong>
              <span class="pill pill-err" style="margin-left:6px;">Required</span>
              <div class="muted small">This mod includes ${escapeHtml(seName)} plugin DLL(s) or requires ${escapeHtml(seName)}.</div>
            </div>
            <button class="btn btn-amber btn-xs btn-install-dep-f4se" type="button">Open ${escapeHtml(seName)} Setup →</button>
          </div>
        `);
      }
      for (const d of dep.missing_dlcs || []) {
        items.push(`
          <div class="advisor-req-row missing">
            <div class="flex-1">
              <strong>${escapeHtml(d.name)}</strong>
              <span class="pill pill-err" style="margin-left:6px;">Missing DLC</span>
              ${d.notes ? `<div class="muted small">${escapeHtml(d.notes)}</div>` : ""}
            </div>
          </div>
        `);
      }
      for (const nr of dep.missing_nexus_reqs || []) {
        items.push(`
          <div class="advisor-req-row missing">
            <div class="flex-1">
              <strong>${escapeHtml(nr.name)}</strong>
              <span class="pill pill-warn" style="margin-left:6px;">Missing Nexus Mod</span>
              ${nr.notes ? `<div class="muted small">${escapeHtml(nr.notes)}</div>` : ""}
            </div>
            ${
              nr.mod_id && !nr.external
                ? `<button class="btn btn-amber btn-xs btn-install-dep-lookup" data-dep-mod-id="${escapeHtml(String(nr.mod_id))}" type="button">Lookup #${escapeHtml(String(nr.mod_id))} →</button>`
                : nr.url && safeUrl(nr.url)
                  ? `<a class="btn btn-secondary btn-xs" href="${escapeHtml(safeUrl(nr.url))}" target="_blank" rel="noopener noreferrer">Open Link ↗</a>`
                  : ""
            }
          </div>
        `);
      }

      depWarningHtml = `
        <div class="advisor-card level-warn">
          <div class="advisor-header">
            <span class="advisor-verdict" style="color:var(--amber);">⚠ ${escapeHtml(dep.summary || "Missing Required Dependencies")}</span>
            <span class="pill pill-err">${Number(dep.missing_count || items.length)} Missing</span>
          </div>
          <div class="advisor-req-list">${items.join("")}</div>
          ${
            hasHardMissingDeps
              ? `<label class="confirm-check" style="margin-top:2px;">
                  <input id="install-ignore-deps" type="checkbox" ${im.ignoreMissingDeps ? "checked" : ""} />
                  <span>Install anyway despite missing master/${escapeHtml(activeGame().se_name || "SE")}/DLC (you can install dependencies before deploying)</span>
                </label>`
              : `<div class="muted small">You can install this mod now and install any missing Nexus requirements before deploying.</div>`
          }
        </div>
      `;
    }

    // Common editable metadata inputs
    const metaFieldsHtml = `
      <div class="install-meta-grid">
        <div class="form-field">
          <label for="install-mod-name">Mod Name</label>
          <input id="install-mod-name" type="text" class="input" value="${escapeHtml(im.name)}" />
        </div>
        <div class="form-field">
          <label for="install-mod-version">Version</label>
          <input id="install-mod-version" type="text" class="input mono" value="${escapeHtml(im.version)}" placeholder="1.0" />
        </div>
        <div class="form-field">
          <label for="install-mod-author">Author</label>
          <input id="install-mod-author" type="text" class="input" value="${escapeHtml(im.author)}" placeholder="Optional" />
        </div>
      </div>
    `;

    if (!isFomod || steps.length === 0) {
      $("modal-install-title").textContent = isFomod ? "FOMOD Installer (Ready)" : "Install Mod Archive";
      const archName = (im.metadata && im.metadata.archive_path)
        ? String(im.metadata.archive_path).split("/").pop()
        : "";
      $("modal-install-subtitle").textContent =
        (archName ? `Archive: ${archName} · ` : "") +
        (isFomod
          ? "This FOMOD installer has no optional steps — required files are ready to install."
          : "Review detected layout and plugins before staging this mod.");

      const analysis = im.analysis || {};
      const plugins = Array.isArray(analysis.detected_plugins) ? analysis.detected_plugins : [];
      const previewFiles = Array.isArray(analysis.preview_files) ? analysis.preview_files : [];
      const fileCount = Number(analysis.file_count || previewFiles.length || 0);

      body.innerHTML = `
        ${depWarningHtml}
        ${metaFieldsHtml}
        <div class="game-meta-strip">
          <span class="pill pill-ok mono">${fileCount} files detected</span>
          ${
            plugins.length > 0
              ? plugins.map((p) => `<span class="pill pill-blue mono">${escapeHtml(p)}</span>`).join("")
              : `<span class="pill pill-muted">Asset-only mod (no .esp/.esm/.esl)</span>`
          }
        </div>
        <div class="form-field">
          <label>Archive Contents Preview ${fileCount > previewFiles.length ? `<span class="muted">(first ${previewFiles.length} of ${fileCount})</span>` : ""}</label>
          <div class="preview-files-box mono">
            ${
              previewFiles.length > 0
                ? previewFiles.map((f) => `<div>${escapeHtml(f)}</div>`).join("")
                : `<div class="muted">No files listed in preview.</div>`
            }
          </div>
        </div>
      `;

      const autoDep = Boolean(state.config && state.config.auto_deploy_on_change);
      footer.innerHTML = `
        <label class="switch-row flex-1">
          <input id="install-auto-deploy" type="checkbox" class="switch-input" ${autoDep ? "checked" : ""} />
          <span class="switch-track"></span>
          <span>Deploy immediately after install</span>
        </label>
        <button id="btn-install-cancel" class="btn btn-secondary" type="button">Cancel</button>
        <button id="btn-install-commit" class="btn ${hasHardMissingDeps ? "btn-amber" : "btn-primary"}" ${hasHardMissingDeps && !im.ignoreMissingDeps ? "disabled" : ""} type="button">${hasHardMissingDeps ? "Install Anyway" : "Install Mod"}</button>
      `;
      return;
    }

    // FOMOD multi-step wizard
    const step = steps[im.stepIndex] || steps[0];
    if (!im.previewedPlugin) {
      im.previewedPlugin = getFirstPluginInStep(step);
    }
    const validation = validateFomodStep(im.stepIndex);

    $("modal-install-title").textContent = `FOMOD Installer — ${im.fomod.module_name || im.name}`;
    $("modal-install-subtitle").textContent = `Step ${im.stepIndex + 1} of ${steps.length}: ${step.name || "Configure Options"}`;

    const dotsHtml = steps
      .map(
        (_, i) =>
          `<span class="fomod-step-dot ${i < im.stepIndex ? "done" : i === im.stepIndex ? "current" : ""}"></span>`
      )
      .join("");

    const groupsHtml = (step.groups || [])
      .map((group, gIdx) => {
        const key = `${im.stepIndex}:${gIdx}`;
        const selectedArr = im.selections[key] || [];
        const selectedSet = new Set(selectedArr);
        const gType = group.type || "SelectAny";
        const isRadio = gType === "SelectExactlyOne" || gType === "SelectAtMostOne";
        const isSelectAll = gType === "SelectAll";
        const isInvalid = validation.invalidGroups.has(gIdx);
        const radioName = `fomod_s${im.stepIndex}_g${gIdx}`;

        let optionsHtml = "";

        if (gType === "SelectAtMostOne") {
          const noneSelected = selectedSet.size === 0;
          optionsHtml += `
            <label class="fomod-option ${noneSelected ? "selected" : ""}" data-fomod-none="1" data-group-idx="${gIdx}">
              <input type="radio" name="${radioName}" value="" class="fomod-input" data-group-idx="${gIdx}" data-plugin-idx="-1" ${noneSelected ? "checked" : ""} />
              <span class="muted">None (skip this group)</span>
            </label>
          `;
        }

        optionsHtml += (group.plugins || [])
          .map((plugin, pIdx) => {
            const checked = selectedSet.has(pIdx);
            const td = plugin.type_descriptor || "Optional";
            const isNotUsable = td === "NotUsable";
            const badgeHtml =
              td === "Recommended"
                ? `<span class="pill pill-ok">Recommended</span>`
                : td === "Required"
                  ? `<span class="pill pill-blue">Required</span>`
                  : td === "NotUsable"
                    ? `<span class="pill pill-err">Not Usable</span>`
                    : "";

            return `
              <label class="fomod-option ${checked ? "selected" : ""}" data-group-idx="${gIdx}" data-plugin-idx="${pIdx}">
                <input
                  type="${isRadio ? "radio" : "checkbox"}"
                  name="${radioName}"
                  value="${pIdx}"
                  class="fomod-input"
                  data-group-idx="${gIdx}"
                  data-plugin-idx="${pIdx}"
                  ${checked ? "checked" : ""}
                  ${isSelectAll || isNotUsable ? "disabled" : ""}
                />
                <span class="flex-1">${escapeHtml(plugin.name)}</span>
                ${badgeHtml}
              </label>
            `;
          })
          .join("");

        return `
          <div class="fomod-group ${isInvalid ? "invalid" : ""}">
            <div class="fomod-group-header">
              <span class="fomod-group-title">${escapeHtml(group.name)}</span>
              <span class="pill pill-muted">${escapeHtml(FOMOD_GROUP_LABELS[gType] || gType)}</span>
            </div>
            ${optionsHtml}
            ${isInvalid ? `<div class="fomod-validation-msg">Please select ${gType === "SelectExactlyOne" ? "an option" : "at least one option"} to continue.</div>` : ""}
          </div>
        `;
      })
      .join("");

    body.innerHTML = `
      ${depWarningHtml}
      ${im.stepIndex === 0 ? metaFieldsHtml : ""}
      <div class="fomod-step-bar">
        <div><strong>Step ${im.stepIndex + 1} of ${steps.length}:</strong> ${escapeHtml(step.name || "Options")}</div>
        <div class="fomod-step-dots">${dotsHtml}</div>
      </div>
      <div class="fomod-split">
        <div class="fomod-groups-pane">${groupsHtml}</div>
        <div class="fomod-preview-pane" id="fomod-preview-pane">${renderFomodPreviewInner(im.previewedPlugin)}</div>
      </div>
    `;

    const isLast = im.stepIndex >= steps.length - 1;
    const autoDep = Boolean(state.config && state.config.auto_deploy_on_change);
    footer.innerHTML = `
      ${
        isLast
          ? `<label class="switch-row flex-1">
              <input id="install-auto-deploy" type="checkbox" class="switch-input" ${autoDep ? "checked" : ""} />
              <span class="switch-track"></span>
              <span>Deploy after install</span>
            </label>`
          : `<span class="muted small flex-1">Hover or click any option to preview its description and screenshot.</span>`
      }
      <button id="btn-install-cancel" class="btn btn-secondary" type="button">Cancel</button>
      <button id="btn-fomod-back" class="btn btn-secondary" ${im.stepIndex <= 0 ? "disabled" : ""} type="button">← Back</button>
      ${
        isLast
          ? `<button id="btn-install-commit" class="btn ${hasHardMissingDeps ? "btn-amber" : "btn-primary"}" ${!validation.valid || (hasHardMissingDeps && !im.ignoreMissingDeps) ? "disabled" : ""} type="button">${hasHardMissingDeps ? "Finish &amp; Install Anyway" : "Finish &amp; Install"}</button>`
          : `<button id="btn-fomod-next" class="btn btn-primary" ${!validation.valid ? "disabled" : ""} type="button">Next →</button>`
      }
    `;
  }

  function renderFomodPreviewInner(plugin) {
    if (!plugin) {
      return `<div class="empty-inline muted">Hover over an option to inspect its details and preview image.</div>`;
    }
    const imgUrl = plugin.image
      ? `/api/fomod-image?session=${encodeURIComponent(state.installModal.sessionId)}&path=${encodeURIComponent(plugin.image)}`
      : "";
    return `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <strong>${escapeHtml(plugin.name)}</strong>
        ${plugin.type_descriptor ? `<span class="pill pill-muted">${escapeHtml(plugin.type_descriptor)}</span>` : ""}
      </div>
      <div class="fomod-preview-img-wrap">
        ${
          imgUrl
            ? `<img class="fomod-preview-img" data-fomod-img="1" src="${escapeHtml(imgUrl)}" alt="${escapeHtml(plugin.name)}" />`
            : `<span class="muted small">No preview image</span>`
        }
      </div>
      <div class="fomod-preview-desc">${escapeHtml(plugin.description || "No description provided by mod author.")}</div>
    `;
  }

  function syncInstallMetaInputs() {
    const nameEl = $("install-mod-name");
    const verEl = $("install-mod-version");
    const authEl = $("install-mod-author");
    if (nameEl) state.installModal.name = nameEl.value;
    if (verEl) state.installModal.version = verEl.value;
    if (authEl) state.installModal.author = authEl.value;
  }

  function handleFomodSelectionChange(inputEl) {
    syncInstallMetaInputs();
    const im = state.installModal;
    const gIdx = Number(inputEl.dataset.groupIdx);
    const pIdx = Number(inputEl.dataset.pluginIdx);
    const step = im.fomod.steps[im.stepIndex];
    const group = step.groups[gIdx];
    const key = `${im.stepIndex}:${gIdx}`;
    const gType = group.type || "SelectAny";

    if (gType === "SelectExactlyOne") {
      im.selections[key] = pIdx >= 0 ? [pIdx] : [];
    } else if (gType === "SelectAtMostOne") {
      im.selections[key] = pIdx >= 0 ? [pIdx] : [];
    } else if (gType !== "SelectAll") {
      const cur = new Set(im.selections[key] || []);
      if (inputEl.checked) cur.add(pIdx);
      else cur.delete(pIdx);
      im.selections[key] = Array.from(cur).sort((a, b) => a - b);
    }

    if (pIdx >= 0 && group.plugins[pIdx]) {
      im.previewedPlugin = group.plugins[pIdx];
    }
    renderInstallModal();
  }

  async function commitInstallModal() {
    syncInstallMetaInputs();
    const im = state.installModal;
    const btn = $("btn-install-commit");
    const autoDeployEl = $("install-auto-deploy");
    const autoDeploy = autoDeployEl ? autoDeployEl.checked : Boolean(state.config.auto_deploy_on_change);

    setButtonLoading(btn, true, "Installing...");
    try {
      const payload = {
        session_id: im.sessionId,
        name: im.name.trim() || "Unnamed Mod",
        version: im.version.trim(),
        author: im.author.trim(),
        auto_deploy: autoDeploy,
        ignore_missing_dependencies: Boolean(im.ignoreMissingDeps),
      };
      if (im.status === "fomod_required" && im.fomod) {
        payload.fomod_selections = im.selections;
      }

      const data = await apiFetch("/api/install/commit", {
        method: "POST",
        body: payload,
      });

      $("modal-install").classList.add("hidden");
      state.installModal.open = false;
      state.installModal.sessionId = "";

      const installedName = (data.mod && data.mod.name) || payload.name;
      toast("Mod Installed", `"${installedName}" staged successfully.${autoDeploy ? " Deployed to Data/." : ""}`, "ok");
      await Promise.all([loadMods(), loadStatus(), loadPlugins()]);
    } catch (err) {
      toast("Install Failed", err.message, "error", 6500);
      setButtonLoading(btn, false);
    }
  }

  async function cancelInstallModal() {
    const sid = state.installModal.sessionId;
    $("modal-install").classList.add("hidden");
    state.installModal.open = false;
    state.installModal.sessionId = "";
    if (sid) {
      try {
        await apiFetch(`/api/install/session/${encodeURIComponent(sid)}`, { method: "DELETE" });
      } catch (_err) {
        // Ignore cleanup errors
      }
    }
  }

  // ================= MODAL 3: CONFLICT INSPECTOR =================

  async function openConflictsModal(filterModId = null) {
    const mod = filterModId !== null ? state.mods.find((m) => m.id === filterModId) : null;
    state.conflictsModal = {
      open: true,
      filterModId,
      filterModName: mod ? mod.name : "",
      search: "",
      data: state.conflicts,
    };
    $("conflicts-search").value = "";
    $("modal-conflicts").classList.remove("hidden");
    $("conflicts-list").innerHTML = `<div class="empty-inline muted">Loading conflicts...</div>`;

    try {
      const raw = await apiFetch("/api/conflicts");
      const data = raw.conflicts || raw;
      state.conflictsModal.data = data;
      state.conflicts = data;
      renderConflictsModal();
    } catch (err) {
      $("conflicts-list").innerHTML = `<div class="empty-inline" style="color:var(--crimson);">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderConflictsModal() {
    const cm = state.conflictsModal;
    const all = (cm.data && Array.isArray(cm.data.file_conflicts)) ? cm.data.file_conflicts : [];
    const q = cm.search.trim().toLowerCase();

    const filterWrap = $("conflicts-active-filter");
    if (cm.filterModId !== null) {
      filterWrap.innerHTML = `
        <span class="pill pill-amber pill-warn">
          Mod: ${escapeHtml(cm.filterModName || `#${cm.filterModId}`)}
          <button id="btn-clear-conflict-mod-filter" class="toast-close" type="button" style="color:inherit;margin-left:4px;">✕</button>
        </span>
      `;
      filterWrap.classList.remove("hidden");
    } else {
      filterWrap.classList.add("hidden");
      filterWrap.innerHTML = "";
    }

    const filtered = all.filter((c) => {
      if (cm.filterModId !== null) {
        const wMatch = c.winner && c.winner.mod_id === cm.filterModId;
        const lMatch = Array.isArray(c.losers) && c.losers.some((l) => l.mod_id === cm.filterModId);
        if (!wMatch && !lMatch) return false;
      }
      if (q) {
        const names = [c.norm_path, c.winner && c.winner.mod_name, ...(c.losers || []).map((l) => l.mod_name)]
          .join(" ")
          .toLowerCase();
        if (!names.includes(q)) return false;
      }
      return true;
    });

    const overrideCount = Number((cm.data && cm.data.override_count) || 0);
    const clearBtn = $("btn-conflicts-clear-overrides");
    if (clearBtn) {
      clearBtn.classList.toggle("hidden", overrideCount === 0);
      clearBtn.textContent = `Reset All Overrides (${overrideCount})`;
    }

    $("conflicts-summary-text").textContent =
      `Showing ${filtered.length} of ${all.length} conflicting file path(s)` +
      (overrideCount > 0 ? ` · ${overrideCount} per-file override(s) pinned.` : ".");

    const listEl = $("conflicts-list");
    if (filtered.length === 0) {
      listEl.innerHTML = `<div class="empty-inline muted">${all.length === 0 ? "No file conflicts across enabled mods!" : "No conflicts match your filter."}</div>`;
      return;
    }

    listEl.innerHTML = filtered
      .map((c) => {
        const w = c.winner || {};
        const losers = Array.isArray(c.losers) ? c.losers : [];
        const providers = Array.isArray(c.providers) && c.providers.length > 0
          ? c.providers
          : [w, ...losers];
        const defaultWinner = providers[0] || w;
        const isOverridden = Boolean(c.is_overridden);
        const selectedVal = isOverridden && c.pinned_mod_id ? String(c.pinned_mod_id) : "";

        const optionsHtml = [
          `<option value="" ${!selectedVal ? "selected" : ""}>Auto (Priority: ${escapeHtml(defaultWinner.mod_name || `Mod #${defaultWinner.mod_id}`)})</option>`,
          ...providers.map((p) => {
            const val = String(p.mod_id);
            const sel = selectedVal === val ? "selected" : "";
            return `<option value="${escapeHtml(val)}" ${sel}>Pin: ${escapeHtml(p.mod_name || `Mod #${p.mod_id}`)} (#${Number(p.priority || 0) + 1})</option>`;
          }),
        ].join("");

        return `
          <div class="conflict-item ${isOverridden ? "is-overridden" : ""}">
            <div class="conflict-item-top">
              <div class="conflict-path mono">${escapeHtml(c.norm_path)}</div>
              <div class="conflict-override-ctrl">
                ${isOverridden ? `<span class="pill pill-blue">Pinned Override</span>` : ""}
                <select class="input mono conflict-winner-select" data-norm-path="${escapeHtml(c.norm_path)}" aria-label="Choose winning mod for ${escapeHtml(c.norm_path)}">
                  ${optionsHtml}
                </select>
              </div>
            </div>
            <div class="conflict-chain">
              <span class="pill pill-ok">Winner: ${escapeHtml(w.mod_name || `Mod #${w.mod_id}`)} (#${Number(w.priority || 0) + 1})</span>
              <span class="muted">overrides →</span>
              ${losers
                .map(
                  (l) =>
                    `<span class="pill pill-warn">${escapeHtml(l.mod_name || `Mod #${l.mod_id}`)} (#${Number(l.priority || 0) + 1})</span>`
                )
                .join("")}
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function setConflictFileOverride(normPath, modIdRaw) {
    try {
      const modId = modIdRaw ? Number(modIdRaw) : null;
      const data = await apiFetch("/api/conflicts/override", {
        method: "POST",
        body: { norm_path: normPath, mod_id: modId },
      });
      if (data.conflicts) {
        state.conflicts = data.conflicts;
        state.conflictsModal.data = data.conflicts;
      }
      if (typeof data.needs_deploy === "boolean") {
        state.needsDeploy = data.needs_deploy;
      }
      renderConflictsModal();
      renderMods();
      applyStatusUI();
      toast(
        modId ? "File Winner Pinned" : "Override Cleared",
        modId
          ? `Pinned winner for ${normPath}. Click Deploy Mods to apply.`
          : `Restored priority order for ${normPath}.`,
        "ok",
        3500
      );
    } catch (err) {
      toast("Override Failed", err.message, "error");
    }
  }

  async function clearAllConflictOverrides() {
    try {
      const data = await apiFetch("/api/conflicts/overrides", { method: "DELETE" });
      if (data.conflicts) {
        state.conflicts = data.conflicts;
        state.conflictsModal.data = data.conflicts;
      }
      if (typeof data.needs_deploy === "boolean") {
        state.needsDeploy = data.needs_deploy;
      }
      renderConflictsModal();
      renderMods();
      applyStatusUI();
      toast("Overrides Reset", `Cleared ${data.cleared || 0} per-file override(s).`, "info");
    } catch (err) {
      toast("Reset Failed", err.message, "error");
    }
  }

  // ================= MODAL 4: MOD FILES & DETAILS =================

  async function openModFilesModal(modId) {
    state.modFilesModal = { open: true, mod: null, files: [], search: "" };
    $("mod-files-search").value = "";
    $("modal-mod-files-title").textContent = "Loading Mod...";
    $("modal-mod-files-sub").textContent = "";
    $("mod-details-form-wrap").innerHTML = "";
    $("mod-files-list").innerHTML = `<div class="empty-inline muted">Loading staged files...</div>`;
    $("modal-mod-files").classList.remove("hidden");

    try {
      const data = await apiFetch(`/api/mods/${modId}`);
      state.modFilesModal.mod = data.mod;
      state.modFilesModal.files = Array.isArray(data.files) ? data.files : [];
      renderModFilesModal();
    } catch (err) {
      $("mod-files-list").innerHTML = `<div class="empty-inline" style="color:var(--crimson);">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderModFilesModal() {
    const mf = state.modFilesModal;
    const mod = mf.mod;
    if (!mod) return;

    $("modal-mod-files-title").textContent = mod.name || `Mod #${mod.id}`;
    $("modal-mod-files-sub").textContent = mod.staging_path || "";

    $("mod-details-form-wrap").innerHTML = `
      <div class="install-meta-grid">
        <div class="form-field">
          <label for="edit-mod-name">Mod Name</label>
          <input id="edit-mod-name" type="text" class="input" value="${escapeHtml(mod.name || "")}" />
        </div>
        <div class="form-field">
          <label for="edit-mod-version">Version</label>
          <input id="edit-mod-version" type="text" class="input mono" value="${escapeHtml(mod.version || "")}" />
        </div>
        <div class="form-field">
          <label for="edit-mod-notes">Notes</label>
          <input id="edit-mod-notes" type="text" class="input" value="${escapeHtml(mod.notes || "")}" placeholder="Optional personal notes" />
        </div>
      </div>
      <div style="display:flex;justify-content:flex-end;">
        <button id="btn-save-mod-meta" class="btn btn-secondary btn-sm" type="button">Save Metadata</button>
      </div>
    `;

    renderModFilesListOnly();
  }

  function renderModFilesListOnly() {
    const mf = state.modFilesModal;
    const q = mf.search.trim().toLowerCase();
    const filtered = mf.files.filter((f) => !q || String(f.rel_path || "").toLowerCase().includes(q));
    $("mod-files-count").textContent = `${filtered.length} / ${mf.files.length} files`;

    const listEl = $("mod-files-list");
    if (filtered.length === 0) {
      listEl.innerHTML = `<div class="empty-inline muted">No matching files.</div>`;
      return;
    }
    listEl.innerHTML = filtered
      .map(
        (f) => `
        <div class="mod-file-row">
          <span class="truncate" title="${escapeHtml(f.rel_path)}">${escapeHtml(f.rel_path)}</span>
          <span class="muted">${formatBytes(f.size)}</span>
        </div>
      `
      )
      .join("");
  }

  async function saveModMetadata() {
    const mod = state.modFilesModal.mod;
    if (!mod) return;
    const btn = $("btn-save-mod-meta");
    setButtonLoading(btn, true, "Saving...");
    try {
      const updated = await apiFetch(`/api/mods/${mod.id}`, {
        method: "PATCH",
        body: {
          name: $("edit-mod-name").value.trim() || mod.name,
          version: $("edit-mod-version").value.trim(),
          notes: $("edit-mod-notes").value.trim(),
        },
      });
      state.modFilesModal.mod = updated.mod || updated;
      $("modal-mod-files-title").textContent = state.modFilesModal.mod.name;
      await loadMods();
      toast("Metadata Saved", "Mod details updated.", "ok", 2500);
    } catch (err) {
      toast("Update Failed", err.message, "error");
    } finally {
      setButtonLoading(btn, false);
    }
  }

  // ================= SSE LIVE EVENTS =================

  function connectSSE() {
    if (state.eventSource) {
      state.eventSource.close();
    }
    const ind = $("sse-indicator");
    const indText = ind.querySelector(".sse-text");
    const es = new EventSource("/api/events");
    state.eventSource = es;

    es.onopen = () => {
      ind.classList.add("connected");
      indText.textContent = "Live";
      if (state.sseConnectedOnce) {
        loadCollections();
        loadDownloads();
      }
      state.sseConnectedOnce = true;
    };

    es.onerror = () => {
      ind.classList.remove("connected");
      indText.textContent = "Reconnecting";
    };

    es.addEventListener("download_update", (ev) => {
      try {
        const rec = JSON.parse(ev.data);
        if (rec && rec.game_id && rec.game_id !== state.activeGameId) return;
        upsertDownloadInState(rec);
      } catch (_e) {
        // ignore malformed event
      }
    });

    es.addEventListener("download_deleted", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.game_id && payload.game_id !== state.activeGameId) return;
        if (payload && payload.id) {
          state.downloads = state.downloads.filter((d) => d.id !== payload.id);
          renderDownloadsQueue();
          applyStatusUI();
        }
      } catch (_e) {
        // ignore
      }
    });

    es.addEventListener("install_complete", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        const modName = (payload && payload.mod && payload.mod.name) || (payload && payload.name);
        toast("Install Complete", modName ? `"${modName}" installed.` : "Mod installed.", "ok");
      } catch (_e) {
        // ignore
      }
      loadMods();
      loadStatus();
      loadPlugins();
    });

    es.addEventListener("deploy_complete", () => {
      loadStatus();
      loadMods();
      loadPlugins();
    });

    es.addEventListener("nxm_received", (ev) => {
      let detail = "Starting Nexus Mod Manager download...";
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.download && payload.download.mod_name) {
          detail = `Downloading ${payload.download.mod_name}`;
        } else if (payload && payload.uri) {
          detail = payload.uri;
        }
      } catch (_e) {
        // ignore
      }
      toast("NXM Link Received", detail, "info", 5000);
      loadDownloads();
    });

    es.addEventListener("nxm_error", (ev) => {
      let detail = "Failed to process NXM link.";
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.error) {
          detail = payload.error;
        }
      } catch (_e) {
        // ignore
      }
      toast("NXM Download Error", detail, "error", 6500);
    });

    es.addEventListener("collection_nxm_received", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.inspect) {
          applyCollectionInspectData(payload.inspect);
          switchTab("collections");
          const cname = (payload.collection && payload.collection.name) || "Nexus Collection";
          toast("Collection Link Received", `Loaded "${cname}" in Collections.`, "info", 5500);
        }
      } catch (_e) {
        // ignore
      }
    });

    es.addEventListener("collection_update", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.game_id && payload.game_id !== state.activeGameId) return;
        upsertCollectionInState(payload);
      } catch (_e) {
        // ignore
      }
    });

    es.addEventListener("collection_item_update", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.game_id && payload.game_id !== state.activeGameId) return;
        handleCollectionItemProgress(payload);
      } catch (_e) {
        // ignore
      }
    });

    es.addEventListener("collection_deleted", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.game_id && payload.game_id !== state.activeGameId) return;
        if (payload && payload.id) {
          state.collections = state.collections.filter((c) => c.id !== payload.id);
          state.collectionsExpandedIds.delete(payload.id);
          delete state.collectionsItemFilter[payload.id];
          delete state.collectionsItemSearch[payload.id];
          delete state.collectionsItemLimit[payload.id];
          renderInstalledCollections();
          applyStatusUI();
        }
      } catch (_e) {
        // ignore
      }
    });

    es.addEventListener("game_changed", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.game_id && payload.game_id !== state.activeGameId) {
          state.activeGameId = payload.game_id;
          if (payload.game) state.activeGame = payload.game;
          state.collections = [];
          state.collectionsBrowse = [];
          state.collectionsBrowseLoaded = false;
          state.collectionsExpandedIds = new Set();
          state.collectionsItemFilter = {};
          state.collectionsItemSearch = {};
          state.collectionsItemLimit = {};
          applyGameBranding();
          renderGameSwitcher();
          renderCollectionsPremiumBanner();
          Promise.allSettled([
            loadStatus(),
            loadMods(),
            loadDownloads(),
            loadCollections(),
            loadPlugins(),
            loadDisplaySettings(false),
          ]);
        }
      } catch (_e) {
        loadStatus();
      }
    });

    es.addEventListener("f4se_updated", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload && payload.status && typeof payload.status === "object") {
          state.f4se = payload.status;
          renderF4se();
        } else if (payload && payload.installed !== undefined) {
          state.f4se = payload;
          renderF4se();
        } else {
          loadF4seStatus();
        }
      } catch (_e) {
        loadF4seStatus();
      }
      loadHealth();
    });
  }

  // ================= EVENT BINDING =================

  function bindEvents() {
    // Game switcher dropdown
    const gsBtn = $("game-switcher-btn");
    const gsMenu = $("game-switcher-menu");
    if (gsBtn && gsMenu) {
      gsBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const isOpen = !gsMenu.classList.contains("hidden");
        gsMenu.classList.toggle("hidden", isOpen);
        gsBtn.setAttribute("aria-expanded", isOpen ? "false" : "true");
      });
      gsMenu.addEventListener("click", (e) => {
        const scanBtn = e.target.closest("#btn-game-switcher-scan-all");
        if (scanBtn) {
          openGamesScanModal();
          return;
        }
        const opt = e.target.closest("[data-switch-game]");
        if (opt) {
          switchGame(opt.dataset.switchGame);
        }
      });
    }

    document.addEventListener("click", (e) => {
      if (!e.target.closest("#game-switcher")) {
        closeGameSwitcherMenu();
      }
    });

    // Scan All Bethesda Games Modal
    if ($("btn-scan-all-games")) {
      $("btn-scan-all-games").addEventListener("click", openGamesScanModal);
    }
    if ($("btn-games-scan-refresh")) {
      $("btn-games-scan-refresh").addEventListener("click", scanAllBethesdaGames);
    }
    if ($("btn-games-auto-configure")) {
      $("btn-games-auto-configure").addEventListener("click", (e) => autoConfigureGames(null, e.currentTarget));
    }
    const gamesScanList = $("games-scan-list");
    if (gamesScanList) {
      gamesScanList.addEventListener("click", (e) => {
        const cfgBtn = e.target.closest(".btn-scan-configure-one");
        if (cfgBtn && cfgBtn.dataset.gameId) {
          autoConfigureGames([cfgBtn.dataset.gameId], cfgBtn);
          return;
        }
        const swBtn = e.target.closest(".btn-scan-switch-game");
        if (swBtn && swBtn.dataset.gameId) {
          closeGamesScanModal();
          switchGame(swBtn.dataset.gameId);
        }
      });
    }

    // Sidebar navigation
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Global jump-tab buttons (delegated)
    document.addEventListener("click", (e) => {
      const jumpBtn = e.target.closest("[data-jump-tab]");
      if (jumpBtn) {
        switchTab(jumpBtn.dataset.jumpTab);
        return;
      }

      const closeModalBtn = e.target.closest("[data-close-modal]");
      if (closeModalBtn) {
        const mId = closeModalBtn.dataset.closeModal;
        const mEl = $(mId);
        if (mEl) mEl.classList.add("hidden");
        if (mId === "modal-fs") {
          state.fsModal.open = false;
          state.fsModal.onSelect = null;
        }
        if (mId === "modal-conflicts") state.conflictsModal.open = false;
        if (mId === "modal-mod-files") state.modFilesModal.open = false;
        if (mId === "modal-games-scan") state.gamesScanModal.open = false;
        return;
      }

      const browseBtn = e.target.closest(".btn-browse");
      if (browseBtn) {
        openFsBrowser({
          targetInputId: browseBtn.dataset.target,
          mode: browseBtn.dataset.mode || "dir",
          title: browseBtn.dataset.title || "Browse Directory",
        });
      }
    });

    // Topbar actions
    const profilePillBtn = $("pill-game-profile");
    if (profilePillBtn) profilePillBtn.addEventListener("click", () => switchTab("setup"));
    $("pill-install-status").addEventListener("click", () => switchTab("setup"));
    $("pill-nexus-status").addEventListener("click", () => switchTab("nexus"));
    $("btn-launch-f4se-top").addEventListener("click", (e) => launchGameViaF4se(e.currentTarget));
    $("btn-launch-f4se-card").addEventListener("click", (e) => launchGameViaF4se(e.currentTarget));
    $("btn-top-deploy").addEventListener("click", (e) => deployMods(e.currentTarget));

    // Setup & Health
    $("btn-discover").addEventListener("click", runDiscover);
    $("discover-results").addEventListener("click", (e) => {
      const useBtn = e.target.closest(".btn-use-discovered");
      if (!useBtn) return;
      const installs = $("discover-results")._installs || [];
      const inst = installs[Number(useBtn.dataset.idx)];
      if (!inst) return;
      $("setup-install-path").value = inst.install_path || "";
      $("setup-proton-prefix").value = inst.proton_prefix || "";
      saveSetupPaths(inst.install_path || "", inst.proton_prefix || "", useBtn);
    });
    $("btn-setup-save-paths").addEventListener("click", (e) => {
      saveSetupPaths($("setup-install-path").value, $("setup-proton-prefix").value, e.currentTarget);
    });
    $("btn-health-refresh").addEventListener("click", loadHealth);
    $("btn-health-fix-all").addEventListener("click", (e) => runHealthFix("all", e.currentTarget));
    $("health-checklist").addEventListener("click", (e) => {
      const fixBtn = e.target.closest(".btn-fix-check");
      if (fixBtn) {
        runHealthFix(fixBtn.dataset.checkId, fixBtn);
      }
    });

    // F4SE Installer & Steam Proton Launch Panel
    $("btn-f4se-fetch-releases").addEventListener("click", () => loadF4seReleases(true));
    $("f4se-release-select").addEventListener("change", () => {
      showF4seActionNotice("");
      updateF4seInstallButtonState();
    });
    $("btn-f4se-install-official").addEventListener("click", () => installF4seOfficial(false));
    $("btn-f4se-uninstall").addEventListener("click", uninstallF4se);
    $("btn-f4se-upload-local").addEventListener("click", () => $("f4se-file-input").click());
    $("f4se-file-input").addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) uploadF4seArchive(file);
    });
    $("btn-f4se-browse-archive").addEventListener("click", () => {
      const g = activeGame();
      const seName = g.se_name || "Script Extender";
      openFsBrowser({
        mode: "file",
        title: `Select ${seName} Archive (.7z / .zip)`,
        startPath: (state.config && state.config.effective_downloads_dir) || "",
        onSelect: (chosenPath) => {
          const curGame = activeGame();
          const supportsShim = Boolean(curGame.se_supports_launcher_shim && curGame.launcher_exe_name);
          const shimCb = $("f4se-install-enable-shim");
          installF4seFromArchive(chosenPath, {
            enableSteamShim: supportsShim && Boolean(shimCb && shimCb.checked),
            btn: $("btn-f4se-browse-archive"),
          });
        },
      });
    });
    $("btn-f4se-nexus-lookup").addEventListener("click", lookupF4seOnNexus);
    $("f4se-steam-shim-toggle").addEventListener("change", (e) => {
      toggleF4seSteamShim(e.currentTarget.checked);
    });
    const f4seNotice = $("f4se-action-notice");
    if (f4seNotice) {
      f4seNotice.addEventListener("click", (e) => {
        const actBtn = e.target.closest("[data-action]");
        if (!actBtn) return;
        const act = actBtn.dataset.action;
        if (act === "f4se-goto-nexus") {
          switchTab("nexus");
        } else if (act === "f4se-trigger-local-upload") {
          const inp = $("f4se-file-input");
          if (inp) inp.click();
        }
      });
    }
    $("btn-f4se-copy-launch").addEventListener("click", copyF4seLaunchOption);

    // Display & Resolution card
    const displayPreset = $("display-preset");
    if (displayPreset) {
      displayPreset.addEventListener("change", () => {
        const val = displayPreset.value;
        if (val && val !== "custom" && val.includes("x")) {
          const [w, h] = val.split("x");
          if ($("display-width")) $("display-width").value = w;
          if ($("display-height")) $("display-height").value = h;
        }
      });
    }
    if ($("display-width")) {
      $("display-width").addEventListener("input", syncDisplayPresetFromInputs);
    }
    if ($("display-height")) {
      $("display-height").addEventListener("input", syncDisplayPresetFromInputs);
    }
    if ($("btn-display-use-native")) {
      $("btn-display-use-native").addEventListener("click", () => {
        const det = (state.display && state.display.detected_monitor) || {};
        if (det.width > 0 && det.height > 0) {
          if ($("display-width")) $("display-width").value = String(det.width);
          if ($("display-height")) $("display-height").value = String(det.height);
          syncDisplayPresetFromInputs();
          toast("Monitor Native Filled", `Set to ${det.width}×${det.height}. Click Save Display Settings to apply.`, "info");
        }
      });
    }
    if ($("btn-display-refresh")) {
      $("btn-display-refresh").addEventListener("click", () => loadDisplaySettings(true));
    }
    if ($("btn-display-save")) {
      $("btn-display-save").addEventListener("click", saveDisplaySettings);
    }

    // Mods tab
    $("mods-search").addEventListener("input", (e) => {
      state.modsSearch = e.target.value;
      renderMods();
    });
    $("mods-filter-group").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      state.modsFilter = btn.dataset.filter;
      $("mods-filter-group").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderMods();
    });
    const checkDepsBtn = $("btn-mods-check-deps");
    if (checkDepsBtn) {
      checkDepsBtn.addEventListener("click", checkAllModsDependencies);
    }
    const depGateBody = $("dep-gate-body");
    if (depGateBody) {
      depGateBody.addEventListener("click", async (e) => {
        const lk = e.target.closest(".btn-dep-gate-lookup");
        if (lk && lk.dataset.depModId) {
          $("modal-dep-gate").classList.add("hidden");
          switchTab("nexus");
          handleNexusLookup(lk.dataset.depModId);
          return;
        }
        if (e.target.closest(".btn-dep-gate-f4se")) {
          $("modal-dep-gate").classList.add("hidden");
          switchTab("setup");
          return;
        }
        const disBtn = e.target.closest(".btn-dep-gate-disable");
        if (disBtn && disBtn.dataset.modId) {
          const mid = Number(disBtn.dataset.modId);
          const mname = disBtn.dataset.modName || `Mod #${mid}`;
          setButtonLoading(disBtn, true, "Disabling...");
          try {
            await apiFetch(`/api/mods/${mid}`, { method: "PATCH", body: { enabled: false } });
            toast("Mod Disabled", `"${mname}" disabled.`, "info");
            await Promise.all([loadMods(), loadStatus()]);
            const refreshed = await apiFetch("/api/mods/dependencies");
            if (!refreshed.has_missing) {
              $("modal-dep-gate").classList.add("hidden");
              toast("Dependencies Clear", "All remaining enabled mods passed dependency checks.", "ok");
            } else {
              openDependencyGateModal(refreshed, {
                title: $("modal-dep-gate-title").textContent,
                proceedLabel: depGateProceedCallback ? $("btn-dep-gate-proceed").textContent : "",
                onProceed: depGateProceedCallback,
              });
            }
          } catch (err) {
            toast("Disable Failed", err.message, "error");
            setButtonLoading(disBtn, false);
          }
          return;
        }
        const unBtn = e.target.closest(".btn-dep-gate-uninstall");
        if (unBtn && unBtn.dataset.modId) {
          const mid = Number(unBtn.dataset.modId);
          const mname = unBtn.dataset.modName || `Mod #${mid}`;
          setButtonLoading(unBtn, true, "Removing...");
          try {
            await apiFetch(`/api/mods/${mid}?delete_archive=0`, { method: "DELETE" });
            toast("Mod Uninstalled", `"${mname}" removed.`, "ok");
            await Promise.all([loadMods(), loadStatus(), loadPlugins()]);
            const refreshed = await apiFetch("/api/mods/dependencies");
            if (!refreshed.has_missing) {
              $("modal-dep-gate").classList.add("hidden");
              toast("Dependencies Clear", "All remaining enabled mods passed dependency checks.", "ok");
            } else {
              openDependencyGateModal(refreshed, {
                title: $("modal-dep-gate-title").textContent,
                proceedLabel: depGateProceedCallback ? $("btn-dep-gate-proceed").textContent : "",
                onProceed: depGateProceedCallback,
              });
            }
          } catch (err) {
            toast("Uninstall Failed", err.message, "error");
            setButtonLoading(unBtn, false);
          }
        }
      });
    }
    const depGateProceedBtn = $("btn-dep-gate-proceed");
    if (depGateProceedBtn) {
      depGateProceedBtn.addEventListener("click", () => {
        $("modal-dep-gate").classList.add("hidden");
        const cb = depGateProceedCallback;
        depGateProceedCallback = null;
        if (cb) cb();
      });
    }
    $("btn-open-conflicts").addEventListener("click", () => openConflictsModal(null));
    $("btn-mods-purge").addEventListener("click", purgeMods);
    $("btn-mods-deploy").addEventListener("click", (e) => deployMods(e.currentTarget));
    $("btn-banner-deploy").addEventListener("click", (e) => deployMods(e.currentTarget));

    const modsTbody = $("mods-tbody");
    modsTbody.addEventListener("change", (e) => {
      const cb = e.target.closest(".mod-toggle-cb");
      if (cb) {
        toggleModEnabled(Number(cb.dataset.modId), cb.checked);
      }
    });
    modsTbody.addEventListener("click", (e) => {
      const upBtn = e.target.closest(".btn-mod-up");
      if (upBtn) return moveModStep(Number(upBtn.dataset.modId), -1);
      const downBtn = e.target.closest(".btn-mod-down");
      if (downBtn) return moveModStep(Number(downBtn.dataset.modId), 1);
      const filesBtn = e.target.closest(".btn-mod-files");
      if (filesBtn) return openModFilesModal(Number(filesBtn.dataset.modId));
      const conflictBtn = e.target.closest(".btn-mod-conflict");
      if (conflictBtn) return openConflictsModal(Number(conflictBtn.dataset.modId));
      const delBtn = e.target.closest(".btn-mod-uninstall");
      if (delBtn) return uninstallModById(Number(delBtn.dataset.modId));
    });

    // Mods drag & drop reordering
    modsTbody.addEventListener("dragstart", (e) => {
      const row = e.target.closest("tr[data-mod-id]");
      if (!row) return;
      state.dragModId = Number(row.dataset.modId);
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
    });
    modsTbody.addEventListener("dragover", (e) => {
      const row = e.target.closest("tr[data-mod-id]");
      if (!row || state.dragModId === null) return;
      e.preventDefault();
      modsTbody.querySelectorAll("tr.drag-over").forEach((r) => r.classList.remove("drag-over"));
      row.classList.add("drag-over");
    });
    modsTbody.addEventListener("drop", (e) => {
      const row = e.target.closest("tr[data-mod-id]");
      if (!row || state.dragModId === null) return;
      e.preventDefault();
      const targetId = Number(row.dataset.modId);
      const draggedId = state.dragModId;
      state.dragModId = null;
      modsTbody.querySelectorAll("tr.drag-over, tr.dragging").forEach((r) => r.classList.remove("drag-over", "dragging"));
      if (draggedId === targetId) return;
      const ids = state.mods.map((m) => m.id);
      const fromIdx = ids.indexOf(draggedId);
      const toIdx = ids.indexOf(targetId);
      if (fromIdx < 0 || toIdx < 0) return;
      ids.splice(fromIdx, 1);
      ids.splice(toIdx, 0, draggedId);
      reorderModsByIds(ids);
    });
    modsTbody.addEventListener("dragend", () => {
      state.dragModId = null;
      modsTbody.querySelectorAll("tr.drag-over, tr.dragging").forEach((r) => r.classList.remove("drag-over", "dragging"));
    });

    // Nexus tab
    $("btn-toggle-key-vis").addEventListener("click", () => {
      const inp = $("nexus-api-key-input");
      const btn = $("btn-toggle-key-vis");
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      btn.textContent = show ? "Hide" : "Show";
    });
    $("nexus-login-form").addEventListener("submit", handleNexusLogin);
    $("btn-nexus-logout").addEventListener("click", handleNexusLogout);
    $("nexus-lookup-form").addEventListener("submit", (e) => {
      e.preventDefault();
      handleNexusLookup();
    });
    $("nexus-lookup-result").addEventListener("click", (e) => {
      const switchBtn = e.target.closest(".btn-switch-mismatch-game");
      if (switchBtn && switchBtn.dataset.switchGame) {
        switchGame(switchBtn.dataset.switchGame);
        return;
      }
      const depBtn = e.target.closest(".btn-lookup-dep");
      if (depBtn && depBtn.dataset.depModId) {
        handleNexusLookup(depBtn.dataset.depModId);
        return;
      }
      const jumpBtn = e.target.closest("[data-jump-tab]");
      if (jumpBtn && jumpBtn.dataset.jumpTab) {
        switchTab(jumpBtn.dataset.jumpTab);
        return;
      }
      const dlBtn = e.target.closest(".btn-nexus-direct-dl");
      if (dlBtn) {
        startNexusDirectDownload(dlBtn);
      }
    });
    $("btn-nexus-trending").addEventListener("click", () => loadNexusTrending(true));
    $("nexus-trending-grid").addEventListener("click", (e) => {
      const card = e.target.closest(".trending-card");
      if (!card) return;
      const mid = card.dataset.trendingModId;
      if (mid) {
        handleNexusLookup(mid);
        $("nexus-lookup-input").scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });

    // Collections tab
    if ($("collections-lookup-form")) {
      $("collections-lookup-form").addEventListener("submit", (e) => {
        e.preventDefault();
        inspectCollection();
      });
    }
    if ($("btn-collections-refresh")) {
      $("btn-collections-refresh").addEventListener("click", loadCollections);
    }
    if ($("btn-collections-browse")) {
      $("btn-collections-browse").addEventListener("click", () => loadBrowseCollections({ reset: true, showFeedback: true }));
    }
    if ($("collections-browse-form")) {
      $("collections-browse-form").addEventListener("submit", (e) => {
        e.preventDefault();
        loadBrowseCollections({ reset: true, showFeedback: false });
      });
    }
    if ($("collections-browse-sort")) {
      $("collections-browse-sort").addEventListener("change", () => loadBrowseCollections({ reset: true, showFeedback: false }));
    }
    if ($("collections-browse-adult")) {
      $("collections-browse-adult").addEventListener("change", () => loadBrowseCollections({ reset: true, showFeedback: false }));
    }
    if ($("btn-collections-load-more")) {
      $("btn-collections-load-more").addEventListener("click", () => loadBrowseCollections({ reset: false, showFeedback: false }));
    }
    if ($("collections-browse-grid")) {
      $("collections-browse-grid").addEventListener("click", (e) => {
        const card = e.target.closest(".coll-browse-card");
        if (!card) return;
        const slug = card.dataset.collSlug;
        const dom = card.dataset.collDomain || null;
        if (slug) {
          if ($("collections-revision-input")) $("collections-revision-input").value = "";
          inspectCollection(slug, { revision: null, domain: dom, useRevInput: false });
          $("collections-lookup-input").scrollIntoView({ behavior: "smooth", block: "center" });
        }
      });
    }
    const collInspectEl = $("collections-inspect-result");
    let collPreviewSearchTimer = null;
    if (collInspectEl) {
      collInspectEl.addEventListener("click", (e) => {
        if (e.target.closest("#btn-coll-inspect-close")) {
          state.collectionsInspect = null;
          renderCollectionInspect();
          return;
        }
        if (e.target.closest("#btn-coll-start-install")) {
          startCollectionInstall();
          return;
        }
        if (e.target.closest("#btn-coll-preview-more")) {
          state.collectionsInspectLimit = Number(state.collectionsInspectLimit || 100) + 150;
          renderCollectionPreviewList();
          return;
        }
        const swBtn = e.target.closest(".btn-coll-switch-game");
        if (swBtn && swBtn.dataset.switchGame) {
          switchGame(swBtn.dataset.switchGame);
          return;
        }
        const fltBtn = e.target.closest("[data-coll-filter]");
        if (fltBtn) {
          state.collectionsInspectFilter = fltBtn.dataset.collFilter;
          state.collectionsInspectLimit = 100;
          const group = $("coll-preview-filter-group");
          if (group) {
            group.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === fltBtn));
          }
          renderCollectionPreviewList();
        }
      });
      collInspectEl.addEventListener("change", (e) => {
        if (e.target && e.target.id === "coll-opt-include-optional") {
          const items = (state.collectionsInspect && state.collectionsInspect.items) || [];
          const include = Boolean(e.target.checked);
          for (const it of items) {
            if (it.optional && it.item_key) {
              if (include) state.collectionsSelectedKeys.add(String(it.item_key));
              else state.collectionsSelectedKeys.delete(String(it.item_key));
            }
          }
          syncOptionalMasterCheckbox();
          renderCollectionPreviewList();
          updateCollectionInstallButtonSummary();
          return;
        }
        if (e.target && e.target.id === "coll-opt-skip-installed") {
          updateCollectionInstallButtonSummary();
          return;
        }
        const cb = e.target.closest(".coll-preview-item-cb");
        if (cb) {
          const key = String(cb.dataset.itemKey || "");
          if (key) {
            if (cb.checked) state.collectionsSelectedKeys.add(key);
            else state.collectionsSelectedKeys.delete(key);
          }
          syncOptionalMasterCheckbox();
          updateCollectionInstallButtonSummary();
        }
      });
      collInspectEl.addEventListener("input", (e) => {
        if (e.target && e.target.id === "coll-preview-search") {
          const val = e.target.value;
          clearTimeout(collPreviewSearchTimer);
          collPreviewSearchTimer = setTimeout(() => {
            state.collectionsInspectSearch = val;
            state.collectionsInspectLimit = 100;
            renderCollectionPreviewList();
          }, 160);
        }
      });
    }
    const collInstalledList = $("collections-installed-list");
    let collDrawerSearchTimer = null;
    if (collInstalledList) {
      collInstalledList.addEventListener("click", (e) => {
        const pauseBtn = e.target.closest(".btn-coll-pause");
        if (pauseBtn) return pauseCollectionById(pauseBtn.dataset.cid, pauseBtn);
        const resumeBtn = e.target.closest(".btn-coll-resume");
        if (resumeBtn) return resumeCollectionById(resumeBtn.dataset.cid, resumeBtn);
        const cancelBtn = e.target.closest(".btn-coll-cancel");
        if (cancelBtn) return cancelCollectionById(cancelBtn.dataset.cid, cancelBtn);
        const delBtn = e.target.closest(".btn-coll-delete");
        if (delBtn) return deleteCollectionById(delBtn.dataset.cid, delBtn);
        const toggleBtn = e.target.closest(".btn-coll-toggle-items");
        if (toggleBtn) {
          toggleCollectionItemsDrawer(toggleBtn.dataset.cid);
          return;
        }
        const moreBtn = e.target.closest(".btn-coll-drawer-more");
        if (moreBtn && moreBtn.dataset.cid) {
          const cid = moreBtn.dataset.cid;
          state.collectionsItemLimit[cid] = Number(state.collectionsItemLimit[cid] || 100) + 150;
          renderInstalledCollections();
          return;
        }
        const fltBtn = e.target.closest("[data-coll-item-filter-cid] .seg-btn");
        if (fltBtn) {
          const wrap = fltBtn.closest("[data-coll-item-filter-cid]");
          const cid = wrap && wrap.dataset.collItemFilterCid;
          if (cid) {
            state.collectionsItemFilter[cid] = fltBtn.dataset.flt || "all";
            state.collectionsItemLimit[cid] = 100;
            renderInstalledCollections();
          }
        }
      });
      collInstalledList.addEventListener("input", (e) => {
        const inp = e.target.closest(".coll-drawer-search");
        if (!inp || !inp.dataset.cid) return;
        const cid = inp.dataset.cid;
        const val = inp.value;
        clearTimeout(collDrawerSearchTimer);
        collDrawerSearchTimer = setTimeout(() => {
          state.collectionsItemSearch[cid] = val;
          state.collectionsItemLimit[cid] = 100;
          renderInstalledCollections();
        }, 160);
      });
    }

    // Downloads & Manual Import
    const dropzone = $("dropzone");
    const fileInput = $("file-upload-input");
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files[0]) {
        uploadArchiveFile(fileInput.files[0]);
      }
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) uploadArchiveFile(f);
    });

    $("btn-downloads-refresh").addEventListener("click", loadDownloads);
    $("btn-local-archives-refresh").addEventListener("click", loadDownloads);

    $("downloads-queue-list").addEventListener("click", async (e) => {
      const cancelBtn = e.target.closest(".btn-dl-cancel");
      if (cancelBtn) {
        const id = cancelBtn.dataset.dlId;
        setButtonLoading(cancelBtn, true, "Cancelling...");
        try {
          await apiFetch(`/api/downloads/${encodeURIComponent(id)}/cancel`, { method: "POST" });
          toast("Download Cancelled", "Active transfer stopped.", "info");
          loadDownloads();
        } catch (err) {
          toast("Cancel Failed", err.message, "error");
        } finally {
          setButtonLoading(cancelBtn, false);
        }
        return;
      }

      const instBtn = e.target.closest(".btn-dl-install");
      if (instBtn) {
        const dl = state.downloads.find((d) => d.id === instBtn.dataset.dlId);
        if (!dl) return;
        prepareInstallFromArchive(
          {
            archive_path: dl.dest_path,
            download_id: dl.id,
            name: dl.mod_name || "",
            nexus_mod_id: dl.nexus_mod_id || undefined,
            nexus_file_id: dl.nexus_file_id || undefined,
          },
          instBtn
        );
        return;
      }

      const delBtn = e.target.closest(".btn-dl-delete");
      if (delBtn) {
        const id = delBtn.dataset.dlId;
        const dl = state.downloads.find((d) => d.id === id);
        const st = dl ? String(dl.status || "").toLowerCase() : "";
        const delFileFlag = st === "failed" || st === "cancelled" ? "0" : "1";
        setButtonLoading(delBtn, true, "Removing...");
        try {
          await apiFetch(`/api/downloads/${encodeURIComponent(id)}?delete_file=${delFileFlag}`, { method: "DELETE" });
          loadDownloads();
        } catch (err) {
          toast("Remove Failed", err.message, "error");
        } finally {
          setButtonLoading(delBtn, false);
        }
      }
    });

    $("local-archives-list").addEventListener("click", (e) => {
      const btn = e.target.closest(".btn-local-install");
      if (!btn) return;
      const arch = state.localArchives[Number(btn.dataset.archIdx)];
      if (!arch) return;
      prepareInstallFromArchive({ archive_path: arch.path }, btn);
    });

    // Plugins tab
    $("btn-plugins-loot-update").addEventListener("click", updateLootMasterlist);
    $("btn-plugins-autosort").addEventListener("click", autoSortPlugins);
    $("btn-plugins-refresh").addEventListener("click", loadPlugins);
    $("btn-plugins-save").addEventListener("click", savePluginsOrder);
    $("btn-plugins-banner-save").addEventListener("click", savePluginsOrder);
    $("plugins-lock-toggle").addEventListener("change", (e) => {
      state.pluginsMeta.locked = Boolean(e.target.checked);
      state.pluginsDirty = true;
      renderPlugins();
    });

    const pluginsTbody = $("plugins-tbody");
    pluginsTbody.addEventListener("change", (e) => {
      const cb = e.target.closest(".plugin-enable-cb");
      if (!cb) return;
      const idx = Number(cb.dataset.idx);
      if (state.plugins[idx] && !state.plugins[idx].is_official) {
        state.plugins[idx].enabled = cb.checked;
        state.pluginsDirty = true;
        recomputeLocalPluginSlots();
        renderPlugins();
      }
    });
    pluginsTbody.addEventListener("click", (e) => {
      const upBtn = e.target.closest(".btn-plugin-up");
      if (upBtn) {
        const idx = Number(upBtn.dataset.idx);
        movePlugin(idx, idx - 1);
        return;
      }
      const downBtn = e.target.closest(".btn-plugin-down");
      if (downBtn) {
        const idx = Number(downBtn.dataset.idx);
        movePlugin(idx, idx + 1);
      }
    });

    pluginsTbody.addEventListener("dragstart", (e) => {
      const row = e.target.closest("tr[data-plugin-fn]");
      if (!row || row.getAttribute("draggable") !== "true") return;
      state.dragPluginFilename = row.dataset.pluginFn;
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
    });
    pluginsTbody.addEventListener("dragover", (e) => {
      const row = e.target.closest("tr[data-plugin-fn]");
      if (!row || !state.dragPluginFilename || row.getAttribute("draggable") !== "true") return;
      e.preventDefault();
      pluginsTbody.querySelectorAll("tr.drag-over").forEach((r) => r.classList.remove("drag-over"));
      row.classList.add("drag-over");
    });
    pluginsTbody.addEventListener("drop", (e) => {
      const row = e.target.closest("tr[data-plugin-fn]");
      if (!row || !state.dragPluginFilename) return;
      e.preventDefault();
      const targetFn = row.dataset.pluginFn;
      const draggedFn = state.dragPluginFilename;
      state.dragPluginFilename = null;
      pluginsTbody.querySelectorAll("tr.drag-over, tr.dragging").forEach((r) => r.classList.remove("drag-over", "dragging"));
      if (draggedFn === targetFn) return;
      const fromIdx = state.plugins.findIndex((p) => p.filename === draggedFn);
      const toIdx = state.plugins.findIndex((p) => p.filename === targetFn);
      movePlugin(fromIdx, toIdx);
    });
    pluginsTbody.addEventListener("dragend", () => {
      state.dragPluginFilename = null;
      pluginsTbody.querySelectorAll("tr.drag-over, tr.dragging").forEach((r) => r.classList.remove("drag-over", "dragging"));
    });

    // Settings tab
    $("settings-form").addEventListener("submit", handleSaveSettings);
    $("btn-register-nxm").addEventListener("click", registerNxmHandler);

    // FS Browser Modal
    $("fs-quick-links").addEventListener("click", (e) => {
      const btn = e.target.closest(".quick-link-btn");
      if (btn) browseFsPath(btn.dataset.fsQuick);
    });
    $("btn-fs-up").addEventListener("click", () => {
      if (state.fsModal.parentPath) browseFsPath(state.fsModal.parentPath);
    });
    $("btn-fs-go").addEventListener("click", () => browseFsPath($("fs-path-input").value.trim()));
    $("fs-path-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        browseFsPath($("fs-path-input").value.trim());
      }
    });
    $("btn-fs-native").addEventListener("click", runNativePicker);
    $("fs-entries-list").addEventListener("click", (e) => {
      const row = e.target.closest(".fs-entry");
      if (!row) return;
      const p = row.dataset.fsPath;
      const isDir = row.dataset.isDir === "1";
      if (isDir) {
        browseFsPath(p);
      } else if (state.fsModal.mode === "file") {
        state.fsModal.selectedFile = p;
        $("fs-selected-preview").textContent = p;
        $("fs-entries-list").querySelectorAll(".fs-entry").forEach((el) => el.classList.toggle("selected", el === row));
      }
    });
    $("btn-fs-select").addEventListener("click", () => {
      const chosen = state.fsModal.mode === "file" ? state.fsModal.selectedFile : state.fsModal.currentPath;
      if (!chosen) {
        toast("Nothing Selected", "Please select a valid path.", "warn");
        return;
      }
      applyFsSelection(chosen);
    });

    // Install / FOMOD Wizard Modal
    $("btn-install-close").addEventListener("click", cancelInstallModal);
    const installBody = $("install-modal-body");
    installBody.addEventListener("click", async (e) => {
      const depLookupBtn = e.target.closest(".btn-install-dep-lookup");
      if (depLookupBtn && depLookupBtn.dataset.depModId) {
        const depId = depLookupBtn.dataset.depModId;
        await cancelInstallModal();
        switchTab("nexus");
        handleNexusLookup(depId);
        return;
      }
      if (e.target.closest(".btn-install-dep-f4se")) {
        await cancelInstallModal();
        switchTab("setup");
        return;
      }
    });
    installBody.addEventListener("change", (e) => {
      if (e.target && e.target.id === "install-ignore-deps") {
        syncInstallMetaInputs();
        state.installModal.ignoreMissingDeps = Boolean(e.target.checked);
        renderInstallModal();
        return;
      }
      const inp = e.target.closest(".fomod-input");
      if (inp) handleFomodSelectionChange(inp);
    });
    const updateFomodHoverPreview = (e) => {
      const opt = e.target.closest(".fomod-option[data-plugin-idx]");
      if (!opt || !state.installModal.fomod) return;
      const gIdx = Number(opt.dataset.groupIdx);
      const pIdx = Number(opt.dataset.pluginIdx);
      const step = state.installModal.fomod.steps[state.installModal.stepIndex];
      const plugin = step && step.groups[gIdx] && step.groups[gIdx].plugins[pIdx];
      if (plugin && plugin !== state.installModal.previewedPlugin) {
        state.installModal.previewedPlugin = plugin;
        const pane = $("fomod-preview-pane");
        if (pane) pane.innerHTML = renderFomodPreviewInner(plugin);
      }
    };
    installBody.addEventListener("mouseover", updateFomodHoverPreview);
    installBody.addEventListener("focusin", updateFomodHoverPreview);

    // Graceful image error handling without inline JS attributes
    document.addEventListener(
      "error",
      (e) => {
        const img = e.target;
        if (!(img instanceof HTMLImageElement)) return;
        if (img.dataset.fallbackHide) {
          img.style.display = "none";
          const hero = img.closest(".nexus-mod-hero");
          if (hero) hero.classList.add("no-thumb");
        } else if (img.dataset.fomodImg && img.parentNode) {
          const span = document.createElement("span");
          span.className = "muted small";
          span.textContent = "Preview image unavailable";
          img.parentNode.replaceChild(span, img);
        }
      },
      true
    );

    $("install-modal-footer").addEventListener("click", (e) => {
      if (e.target.closest("#btn-install-cancel")) return cancelInstallModal();
      if (e.target.closest("#btn-install-commit")) return commitInstallModal();
      if (e.target.closest("#btn-fomod-back")) {
        syncInstallMetaInputs();
        if (state.installModal.stepIndex > 0) {
          state.installModal.stepIndex -= 1;
          state.installModal.previewedPlugin = getFirstPluginInStep(
            state.installModal.fomod.steps[state.installModal.stepIndex]
          );
          renderInstallModal();
        }
        return;
      }
      if (e.target.closest("#btn-fomod-next")) {
        syncInstallMetaInputs();
        const check = validateFomodStep(state.installModal.stepIndex);
        if (!check.valid) {
          renderInstallModal();
          return;
        }
        const steps = state.installModal.fomod.steps || [];
        if (state.installModal.stepIndex < steps.length - 1) {
          state.installModal.stepIndex += 1;
          state.installModal.previewedPlugin = getFirstPluginInStep(steps[state.installModal.stepIndex]);
          renderInstallModal();
        }
      }
    });

    // Conflicts Modal
    $("conflicts-list").addEventListener("change", (e) => {
      const sel = e.target.closest(".conflict-winner-select");
      if (!sel) return;
      setConflictFileOverride(sel.dataset.normPath, sel.value);
    });
    const clearOverridesBtn = $("btn-conflicts-clear-overrides");
    if (clearOverridesBtn) {
      clearOverridesBtn.addEventListener("click", clearAllConflictOverrides);
    }
    $("conflicts-search").addEventListener("input", (e) => {
      state.conflictsModal.search = e.target.value;
      renderConflictsModal();
    });
    $("conflicts-active-filter").addEventListener("click", (e) => {
      if (e.target.closest("#btn-clear-conflict-mod-filter")) {
        state.conflictsModal.filterModId = null;
        state.conflictsModal.filterModName = "";
        renderConflictsModal();
      }
    });

    // Mod Files Modal
    $("mod-files-search").addEventListener("input", (e) => {
      state.modFilesModal.search = e.target.value;
      renderModFilesListOnly();
    });
    $("mod-details-form-wrap").addEventListener("click", (e) => {
      if (e.target.closest("#btn-save-mod-meta")) {
        saveModMetadata();
      }
    });

    // Confirm Modal
    $("btn-confirm-ok").addEventListener("click", () => closeConfirmDialog(true));
    $("btn-confirm-cancel").addEventListener("click", () => closeConfirmDialog(false));
    $("btn-confirm-x").addEventListener("click", () => closeConfirmDialog(false));

    // Close modals & dropdowns with Escape key
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (!$("modal-confirm").classList.contains("hidden")) {
        closeConfirmDialog(false);
      } else if (state.fsModal.open) {
        $("modal-fs").classList.add("hidden");
        state.fsModal.open = false;
        state.fsModal.onSelect = null;
      } else if (state.conflictsModal.open) {
        $("modal-conflicts").classList.add("hidden");
        state.conflictsModal.open = false;
      } else if (state.modFilesModal.open) {
        $("modal-mod-files").classList.add("hidden");
        state.modFilesModal.open = false;
      } else if (state.gamesScanModal.open) {
        closeGamesScanModal();
      } else if (state.installModal.open) {
        cancelInstallModal();
      } else {
        closeGameSwitcherMenu();
      }
    });
  }

  // ================= BOOTSTRAP =================

  async function init() {
    bindEvents();
    connectSSE();
    await loadStatus();
    // Pre-fetch core datasets in parallel so badges & tables are immediately warm
    const warmTasks = [loadMods(), loadDownloads(), loadCollections(), loadPlugins(), loadF4seReleases(false), loadDisplaySettings(false)];
    if (!state.f4se) {
      warmTasks.push(loadF4seStatus());
    }
    await Promise.allSettled(warmTasks);
    applyStatusUI();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
