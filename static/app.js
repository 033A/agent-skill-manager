(() => {
  "use strict";

  const TIER_LABELS = {
    "extra-high": "Extra High",
    high: "High",
    medium: "Medium",
    low: "Low",
  };

  const TIER_BADGE_CLASS = {
    "extra-high": "badge-purple",
    high: "badge-blue",
    medium: "badge-warn",
    low: "",
  };

  const STATUS_LABELS = {
    "up-to-date": "Up to date",
    "update-available": "Update available",
    "manual-ready": "Ready",
    unknown: "Unpinned",
    unchecked: "Unchecked",
    error: "Error",
    missing: "Missing",
  };

  const SUPPORTED_AGENTS_FALLBACK = ["antigravity", "codex", "claude"];

  const state = {
    agent: null,
    validAgents: new Set(SUPPORTED_AGENTS_FALLBACK),
    app: null,
    catalog: null,
    sources: null,
    freefallPreflight: null,
    activeTab: "manage",
    search: "",
    skillFilter: "all",
    tierFilter: "all",
    categoryFilter: "all",
    selectedPresets: new Set(),
    unionPreview: null,
    instantApply: localStorage.getItem("asm_instant_apply") === "1",
    expandedPlugins: new Set(),
    eventSource: null,
    jobRunning: false,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatKb(chars) {
    if (!chars) return "0 KB";
    return `${(chars / 1024).toFixed(1)} KB`;
  }

  function formatTime(iso) {
    if (!iso) return "Never checked.";
    try {
      return `Last checked ${new Date(iso).toLocaleString()}.`;
    } catch {
      return `Last checked ${iso}.`;
    }
  }

  function toast(message, kind = "ok") {
    const stack = $("#toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function api(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function isValidAgentId(value) {
    return (
      typeof value === "string" &&
      value.trim() !== "" &&
      value !== "undefined" &&
      value !== "null" &&
      state.validAgents.has(value)
    );
  }

  function persistAgent(agentId) {
    if (isValidAgentId(agentId)) {
      localStorage.setItem("asm_agent", agentId);
    } else {
      localStorage.removeItem("asm_agent");
    }
  }

  function agentQuery() {
    const active = isValidAgentId(state.agent) ? state.agent : "antigravity";
    return `?agent=${encodeURIComponent(active)}`;
  }

  async function initAgent() {
    try {
      const data = await api("/api/agents");
      const agents = Array.isArray(data?.agents) ? data.agents : [];
      const ids = agents
        .map((a) => a?.id)
        .filter((id) => typeof id === "string" && id.trim() !== "");
      if (ids.length > 0) {
        state.validAgents = new Set(ids);
      }

      const stored = localStorage.getItem("asm_agent");
      let chosen = null;
      if (isValidAgentId(stored)) {
        chosen = stored;
      } else {
        const firstDetected = agents.find((a) => a?.detected && isValidAgentId(a?.id));
        if (firstDetected) {
          chosen = firstDetected.id;
        } else if (isValidAgentId(data?.default_agent)) {
          chosen = data.default_agent;
        } else if (isValidAgentId("antigravity")) {
          chosen = "antigravity";
        } else if (ids.length > 0) {
          chosen = ids[0];
        } else {
          chosen = "antigravity";
        }
      }
      state.agent = chosen;
      persistAgent(chosen);
    } catch {
      const fallback = "antigravity";
      state.agent = fallback;
      persistAgent(fallback);
    }
  }

  async function loadState() {
    const data = await api(`/api/state${agentQuery()}`);
    state.app = data;
    if (isValidAgentId(data?.agent)) {
      state.agent = data.agent;
      persistAgent(data.agent);
    } else if (!isValidAgentId(state.agent)) {
      state.agent = "antigravity";
      persistAgent("antigravity");
    }
    renderAll();
    if (state.selectedPresets.size > 0) {
      refreshUnionPreview().catch(() => {});
    }
  }

  async function loadCatalog() {
    const data = await api(`/api/catalog${agentQuery()}`);
    state.catalog = data;
    renderCatalog();
  }

  async function loadSources() {
    const data = await api("/api/updates/sources");
    state.sources = data;
    renderSources();
  }

  async function loadFreefallPreflight() {
    try {
      const data = await api("/api/preflight/freefall");
      state.freefallPreflight = data;
      renderMcps();
      renderUnionPreview();
      if (state.catalog) renderCatalog();
    } catch {
      // Non-fatal: preflight card simply stays hidden if endpoint fails
    }
  }

  function preflightStatusBadge(pf) {
    if (!pf) return "";
    if (pf.status === "ready") return `<span class="badge badge-green">Ready</span>`;
    if (pf.status === "missing_deps") return `<span class="badge badge-danger">Missing deps</span>`;
    return `<span class="badge badge-warn">Check notes</span>`;
  }

  function renderPreflightHtml(pf) {
    if (!pf) return "";
    const envBits = [pf.platform, pf.session_type, pf.desktop].filter(Boolean);
    if (pf.distro?.name && pf.platform === "linux") envBits.push(pf.distro.name);
    const checksHtml = (pf.checks || [])
      .map((c) => {
        const dotCls =
          c.status === "ok" ? "ok" : c.status === "missing" ? "missing" : "warn";
        const cmdHtml = c.install_cmd
          ? `<div class="preflight-cmd"><code>${escapeHtml(c.install_cmd)}</code></div>`
          : "";
        return `
          <div class="preflight-row">
            <span class="preflight-dot ${dotCls}" title="${escapeHtml(c.status)}"></span>
            <div class="preflight-row-body">
              <div><strong>${escapeHtml(c.label)}</strong> — <span class="preflight-detail">${escapeHtml(c.detail)}</span></div>
              ${cmdHtml}
            </div>
          </div>
        `;
      })
      .join("");
    const notesHtml = (pf.notes || [])
      .map((n) => `<li>${escapeHtml(n)}</li>`)
      .join("");
    return `
      <div class="preflight-box">
        <div class="preflight-head">
          <span>Readiness: ${escapeHtml(envBits.join(" · "))}</span>
          ${preflightStatusBadge(pf)}
        </div>
        <div class="preflight-list">${checksHtml}</div>
        ${notesHtml ? `<ul class="preflight-notes">${notesHtml}</ul>` : ""}
      </div>
    `;
  }

  async function switchAgent(agentId) {
    if (!isValidAgentId(agentId) || agentId === state.agent) return;
    state.agent = agentId;
    persistAgent(agentId);
    state.expandedPlugins.clear();
    state.unionPreview = null;
    try {
      await Promise.all([loadState(), loadCatalog()]);
      toast(`Switched to ${state.app?.agent_info?.label || agentId}.`);
    } catch (err) {
      toast(`Failed to switch agent: ${err.message}`, "error");
    }
  }

  function renderAgentSwitcher() {
    const bar = $("#agent-switcher");
    const agents = state.app?.agents || [];
    bar.innerHTML = "";
    for (const a of agents) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `agent-btn${a.id === state.agent ? " active" : ""}`;
      const tok = a.summary?.total_est_tokens ?? 0;
      const meta = a.detected ? `~${tok.toLocaleString()} tok` : "Not detected";
      btn.innerHTML = `
        <span class="agent-btn-top">
          <span class="agent-dot${a.detected ? " detected" : ""}"></span>
          <span>${escapeHtml(a.label)}</span>
        </span>
        <span class="agent-btn-meta">${escapeHtml(meta)}</span>
      `;
      btn.addEventListener("click", () => switchAgent(a.id));
      bar.appendChild(btn);
    }

    const info = state.app?.agent_info;
    if (info) {
      $("#agent-status-note").textContent = info.detected
        ? `${info.label} detected`
        : `${info.label} not detected locally (showing empty/configured state)`;
      $("#plugins-hint").innerHTML = info.hints?.plugins || "";
      $("#skills-hint").innerHTML = info.hints?.skills || "";
      $("#mcps-hint").innerHTML = info.hints?.mcps || "";
      $("#backup-hint").textContent = info.hints?.backup || "agent config";
      $("#catalog-agent-label").textContent = info.label;
      $("#plugins-card").classList.toggle("hidden", !info.supports_plugins);
    }
  }

  function renderBudget() {
    const s = state.app?.summary;
    if (!s) return;
    const parts = [];
    if (state.app?.agent_info?.supports_plugins) {
      parts.push(`${s.plugins_enabled}/${s.plugins_total} plugins`);
    }
    parts.push(`${s.skills_enabled}/${s.skills_total} skills`);
    parts.push(`${s.mcps_enabled}/${s.mcps_total} MCPs`);
    parts.push(`~${s.total_est_tokens.toLocaleString()} tok`);
    $("#budget-text").textContent = parts.join(" · ");
    $("#budget-pill").title =
      `Plugin skill metadata: ~${s.plugin_meta_tokens} tok\n` +
      `Plugin always-on rules: ~${s.plugin_rule_tokens} tok\n` +
      `Standalone skill metadata: ~${s.skill_meta_tokens} tok\n` +
      `MCP servers enabled: ${s.mcps_enabled}/${s.mcps_total}\n` +
      `Total estimated always-on footprint: ~${s.total_est_tokens} tok`;
  }

  function renderPresets() {
    const bar = $("#presets-bar");
    const presets = state.app?.presets || [];
    const activeSet = new Set(state.app?.active_presets || []);
    bar.innerHTML = "";

    // Drop any selected preset IDs that no longer exist
    const validIds = new Set(presets.map((p) => p.id));
    for (const id of Array.from(state.selectedPresets)) {
      if (!validIds.has(id)) state.selectedPresets.delete(id);
    }

    for (const preset of presets) {
      const isSelected = state.selectedPresets.has(preset.id);
      const isActive = activeSet.has(preset.id);
      const missingCount = (preset.missing_items || []).length;

      const wrap = document.createElement("div");
      wrap.className = `preset-chip${isSelected ? " selected" : ""}${isActive ? " active" : ""}`;
      wrap.title = preset.description || preset.name;

      const applyBtn = document.createElement("button");
      applyBtn.type = "button";
      applyBtn.className = "preset-apply";
      applyBtn.setAttribute("aria-pressed", String(isSelected));
      const missingBadge =
        missingCount > 0
          ? `<span class="preset-missing-tag" title="${missingCount} item(s) not installed">${missingCount} missing</span>`
          : "";
      const counts = preset.display_counts || {
        plugins: (preset.plugins || []).length,
        skills: (preset.skills || []).length,
        mcps: (preset.mcps || []).length,
      };
      applyBtn.innerHTML = `
        <span class="preset-check">${isSelected || isActive ? "✓" : ""}</span>
        <span>${escapeHtml(preset.name)}</span>
        <span class="preset-meta">${counts.plugins}p·${counts.skills}s·${counts.mcps}m</span>
        ${missingBadge}
      `;
      applyBtn.addEventListener("click", () => onPresetChipClick(preset.id));

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "preset-edit";
      editBtn.title = `Edit ${preset.name}`;
      editBtn.innerHTML = `
        <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5">
          <path d="M11.5 2.5l2 2L5 13H3v-2l8.5-8.5z" stroke-linejoin="round"/>
        </svg>
      `;
      editBtn.addEventListener("click", () => openPresetModal(preset));

      wrap.appendChild(applyBtn);
      wrap.appendChild(editBtn);
      bar.appendChild(wrap);
    }

    renderUnionPreview();
  }

  async function onPresetChipClick(presetId) {
    if (state.selectedPresets.has(presetId)) {
      state.selectedPresets.delete(presetId);
    } else {
      state.selectedPresets.add(presetId);
    }
    renderPresets();

    if (state.selectedPresets.size === 0) {
      state.unionPreview = null;
      renderUnionPreview();
      if (state.instantApply) {
        await applySelectedPresets([]);
      }
      return;
    }

    await refreshUnionPreview();
    if (state.instantApply) {
      await applySelectedPresets(Array.from(state.selectedPresets));
    }
  }

  async function refreshUnionPreview() {
    const ids = Array.from(state.selectedPresets);
    if (!ids.length) {
      state.unionPreview = null;
      renderUnionPreview();
      return;
    }
    const preview = await api("/api/presets/preview", {
      method: "POST",
      body: JSON.stringify({ agent: state.agent, ids }),
    });
    state.unionPreview = preview;
    renderUnionPreview();
  }

  function renderUnionPreview() {
    const box = $("#union-preview");
    const preview = state.unionPreview;
    if (!state.selectedPresets.size || !preview) {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    $("#union-names").textContent = (preview.preset_names || []).join(" + ");

    const delta = preview.delta_tokens || 0;
    const deltaText =
      delta === 0
        ? "no token change"
        : delta > 0
        ? `<span class="delta-up">+${delta.toLocaleString()} tok</span>`
        : `<span class="delta-down">${delta.toLocaleString()} tok</span>`;
    $("#union-meta").innerHTML =
      `${preview.plugins.length} plugins · ${preview.skills.length} skills · ${preview.mcps.length} MCPs · ` +
      `~${preview.est_tokens.toLocaleString()} tok (${deltaText}) · ` +
      `${preview.changes_needed} toggle${preview.changes_needed === 1 ? "" : "s"} needed`;

    const missingBox = $("#union-missing");
    const installAllBtn = $("#union-install-all-btn");
    const missing = preview.missing_items || [];
    const installableCatalogIds = Array.from(
      new Set(missing.filter((m) => m.installable && m.catalog_id).map((m) => m.catalog_id))
    );

    if (installableCatalogIds.length > 0) {
      installAllBtn.classList.remove("hidden");
      installAllBtn.textContent = `Install All Missing (${installableCatalogIds.length})`;
      installAllBtn.onclick = () => installCatalogItems(installableCatalogIds);
    } else {
      installAllBtn.classList.add("hidden");
    }

    if (!missing.length) {
      missingBox.classList.add("hidden");
      missingBox.innerHTML = "";
    } else {
      missingBox.classList.remove("hidden");
      missingBox.innerHTML = "";
      for (const item of missing) {
        const pill = document.createElement("div");
        pill.className = "missing-pill";
        const label = escapeHtml(item.label || item.id);
        const installBtnHtml = item.installable && item.catalog_id
          ? `<button type="button" class="btn btn-xs" data-install-cat="${escapeHtml(item.catalog_id)}">Install</button>`
          : `<a class="btn btn-xs btn-ghost" href="${escapeHtml(item.repo || "#")}" target="_blank" rel="noopener">Docs</a>`;
        pill.innerHTML = `
          <span class="missing-lbl">Not installed</span>
          <span>${label}</span>
          ${installBtnHtml}
        `;
        const btn = pill.querySelector("[data-install-cat]");
        if (btn) {
          btn.addEventListener("click", () => installCatalogItems([item.catalog_id]));
        }
        missingBox.appendChild(pill);
      }
    }

    let pfBox = $("#union-preflight");
    if (!pfBox) {
      pfBox = document.createElement("div");
      pfBox.id = "union-preflight";
      box.appendChild(pfBox);
    }
    if (state.selectedPresets.has("desktop-control") && state.freefallPreflight) {
      pfBox.classList.remove("hidden");
      pfBox.innerHTML = renderPreflightHtml(state.freefallPreflight);
    } else {
      pfBox.classList.add("hidden");
      pfBox.innerHTML = "";
    }
  }

  async function applySelectedPresets(ids) {
    try {
      const data = await api("/api/presets/apply", {
        method: "POST",
        body: JSON.stringify({ agent: state.agent, ids }),
      });
      state.app = data.state;
      renderAll();
      await refreshUnionPreview();
      const res = data.result;
      const changes =
        (res.changed_plugins?.length || 0) +
        (res.changed_skills?.length || 0) +
        (res.changed_mcps?.length || 0);
      const label = (res.preset_names || []).join(" + ") || "Minimal";
      const missNote = res.missing_items?.length ? ` · ${res.missing_items.length} not installed` : "";
      if (res.errors?.length) {
        toast(`Applied "${label}" with errors: ${res.errors[0]}`, "error");
      } else {
        toast(`Applied "${label}" (${changes} change${changes === 1 ? "" : "s"}${missNote}).`);
      }
      if (state.catalog) loadCatalog().catch(() => {});
    } catch (err) {
      toast(`Apply failed: ${err.message}`, "error");
    }
  }

  function matchesSearch(haystack) {
    if (!state.search) return true;
    return haystack.toLowerCase().includes(state.search);
  }

  function renderPlugins() {
    const list = $("#plugins-list");
    const allPlugins = state.app?.plugins || [];
    const enabledCount = allPlugins.filter((p) => p.enabled).length;
    $("#plugins-count").textContent = `${enabledCount}/${allPlugins.length}`;

    const filtered = allPlugins.filter((p) =>
      matchesSearch(`${p.name} ${p.description} ${(p.skills || []).join(" ")}`)
    );

    if (!filtered.length) {
      list.innerHTML = `<div class="empty-state">${allPlugins.length ? "No plugins match your filter." : "No plugins installed for this agent."}</div>`;
      return;
    }

    list.innerHTML = "";
    for (const p of filtered) {
      const row = document.createElement("div");
      row.className = `item-row${p.enabled ? "" : " disabled"}`;
      const expanded = state.expandedPlugins.has(p.name);

      const badges = [];
      if (p.version) badges.push(`<span class="badge">v${escapeHtml(p.version)}</span>`);
      badges.push(`<span class="badge">${p.skill_count} skill${p.skill_count === 1 ? "" : "s"}</span>`);
      if (p.mcp_count > 0) badges.push(`<span class="badge badge-blue">MCP</span>`);
      if (p.rule_count > 0) badges.push(`<span class="badge badge-warn">Rule (~${p.est_rule_tokens} tok)</span>`);
      badges.push(p.enabled ? `<span class="badge badge-green">Enabled</span>` : `<span class="badge">Disabled</span>`);

      const totalTok = (p.est_meta_tokens || 0) + (p.est_rule_tokens || 0);
      const expandBtn =
        p.skill_count > 0
          ? `<button type="button" class="expand-btn" data-expand="${escapeHtml(p.name)}">${expanded ? "▾ Hide skills" : "▸ Show skills"}</button>`
          : "";
      const drawer =
        expanded && p.skill_count > 0
          ? `<div class="plugin-skills-drawer">${p.skills.map((s) => `<span class="skill-chip">${escapeHtml(s)}</span>`).join("")}</div>`
          : "";

      row.innerHTML = `
        <div class="item-main">
          <div class="item-info">
            <div class="item-title-line">
              <span class="item-name">${escapeHtml(p.name)}</span>
              ${badges.join("")}
              ${expandBtn}
            </div>
            ${p.description ? `<p class="item-desc">${escapeHtml(p.description)}</p>` : ""}
          </div>
          <div class="item-right">
            <span class="footprint" title="Skill metadata ~${p.est_meta_tokens} tok · Rules ~${p.est_rule_tokens} tok">~${totalTok} tok</span>
            <label class="switch" title="Toggle ${escapeHtml(p.name)}">
              <input type="checkbox" ${p.enabled ? "checked" : ""} data-plugin-toggle="${escapeHtml(p.name)}" />
              <span class="slider"></span>
            </label>
          </div>
        </div>
        ${drawer}
      `;

      const expEl = row.querySelector("[data-expand]");
      if (expEl) {
        expEl.addEventListener("click", () => {
          if (state.expandedPlugins.has(p.name)) state.expandedPlugins.delete(p.name);
          else state.expandedPlugins.add(p.name);
          renderPlugins();
        });
      }
      const checkbox = row.querySelector("[data-plugin-toggle]");
      checkbox.addEventListener("change", () => togglePlugin(p.name, checkbox.checked, checkbox));
      list.appendChild(row);
    }
  }

  function renderSkills() {
    const list = $("#skills-list");
    const allSkills = state.app?.skills || [];
    const enabledCount = allSkills.filter((s) => s.enabled).length;
    $("#skills-count").textContent = `${enabledCount}/${allSkills.length}`;

    const filtered = allSkills.filter((s) => {
      if (state.skillFilter === "enabled" && !s.enabled) return false;
      if (state.skillFilter === "disabled" && s.enabled) return false;
      return matchesSearch(`${s.id} ${s.name} ${s.description} ${s.scope || ""}`);
    });

    if (!filtered.length) {
      list.innerHTML = `<div class="empty-state">${allSkills.length ? "No skills match your filter." : "No standalone skills found for this agent."}</div>`;
      return;
    }

    list.innerHTML = "";
    for (const s of filtered) {
      const row = document.createElement("div");
      row.className = `item-row${s.enabled ? "" : " disabled"}`;

      const badges = [];
      if (s.scope && state.agent === "codex") {
        badges.push(`<span class="badge">${escapeHtml(s.scope)}</span>`);
      }
      if (s.is_symlink) {
        badges.push(
          `<span class="badge badge-blue" title="Symlink → ${escapeHtml(s.symlink_target || "")}">symlink</span>`
        );
      }
      badges.push(s.enabled ? `<span class="badge badge-green">Enabled</span>` : `<span class="badge">Disabled</span>`);

      row.innerHTML = `
        <div class="item-main">
          <div class="item-info">
            <div class="item-title-line">
              <span class="item-name">${escapeHtml(s.id)}</span>
              ${badges.join("")}
            </div>
            <p class="item-desc">${escapeHtml(s.description || "No description in SKILL.md frontmatter.")}</p>
          </div>
          <div class="item-right">
            <span class="footprint" title="Frontmatter metadata: ${s.meta_chars} chars · Full SKILL.md: ${s.full_chars} chars">~${s.est_tokens} tok · ${formatKb(s.full_chars)}</span>
            <label class="switch" title="Toggle ${escapeHtml(s.id)}">
              <input type="checkbox" ${s.enabled ? "checked" : ""} data-skill-toggle="${escapeHtml(s.id)}" />
              <span class="slider"></span>
            </label>
          </div>
        </div>
      `;
      const checkbox = row.querySelector("[data-skill-toggle]");
      checkbox.addEventListener("change", () => toggleSkill(s.id, checkbox.checked, checkbox));
      list.appendChild(row);
    }
  }

  function renderMcps() {
    const list = $("#mcps-list");
    const allMcps = state.app?.mcps || [];
    const enabledCount = allMcps.filter((m) => m.enabled).length;
    $("#mcps-count").textContent = `${enabledCount}/${allMcps.length}`;

    const filtered = allMcps.filter((m) =>
      matchesSearch(`${m.name} ${m.type} ${m.target}`)
    );

    if (!filtered.length) {
      list.innerHTML = `<div class="empty-state">${allMcps.length ? "No MCP servers match your filter." : "No MCP servers configured for this agent."}</div>`;
      return;
    }

    list.innerHTML = "";
    for (const m of filtered) {
      const row = document.createElement("div");
      row.className = `item-row${m.enabled ? "" : " disabled"}`;

      const badges = [`<span class="badge badge-blue">${escapeHtml(m.type)}</span>`];
      if (m.env_keys && m.env_keys.length > 0) {
        badges.push(
          `<span class="badge" title="Env keys: ${escapeHtml(m.env_keys.join(", "))}">${m.env_keys.length} env</span>`
        );
      }
      badges.push(m.enabled ? `<span class="badge badge-green">Enabled</span>` : `<span class="badge">Disabled</span>`);

      const argsText = m.args && m.args.length ? ` ${m.args.join(" ")}` : "";
      const pfHtml =
        m.name === "freefall" && state.freefallPreflight
          ? `<details class="preflight-details"><summary>Freefall OS readiness ${preflightStatusBadge(state.freefallPreflight)}</summary>${renderPreflightHtml(state.freefallPreflight)}</details>`
          : "";
      row.innerHTML = `
        <div class="item-main">
          <div class="item-info">
            <div class="item-title-line">
              <span class="item-name">${escapeHtml(m.name)}</span>
              ${badges.join("")}
            </div>
            <p class="item-sub-mono">${escapeHtml((m.target || "") + argsText)}</p>
          </div>
          <div class="item-right">
            <label class="switch" title="Toggle ${escapeHtml(m.name)}">
              <input type="checkbox" ${m.enabled ? "checked" : ""} data-mcp-toggle="${escapeHtml(m.name)}" />
              <span class="slider"></span>
            </label>
          </div>
        </div>
        ${pfHtml}
      `;
      const checkbox = row.querySelector("[data-mcp-toggle]");
      checkbox.addEventListener("change", () => toggleMcp(m.name, checkbox.checked, checkbox));
      list.appendChild(row);
    }
  }

  function renderCatalog() {
    const container = $("#catalog-container");
    const items = state.catalog?.items || [];
    const categories = state.catalog?.categories || [];

    const missingTotal = items.filter((i) => !i.installed).length;
    const catBadge = $("#catalog-badge");
    if (missingTotal > 0) {
      catBadge.textContent = String(missingTotal);
      catBadge.classList.remove("hidden");
    } else {
      catBadge.classList.add("hidden");
    }

    // Update category dropdown preserving selection
    const select = $("#category-select");
    const currentVal = state.categoryFilter;
    select.innerHTML = `<option value="all">All categories</option>`;
    for (const cat of categories) {
      const opt = document.createElement("option");
      opt.value = cat;
      opt.textContent = cat;
      select.appendChild(opt);
    }
    select.value = categories.includes(currentVal) ? currentVal : "all";
    state.categoryFilter = select.value;

    const filtered = items.filter((item) => {
      if (state.tierFilter !== "all" && item.tier !== state.tierFilter) return false;
      if (state.categoryFilter !== "all" && item.category !== state.categoryFilter) return false;
      return matchesSearch(
        `${item.id} ${item.label} ${item.description} ${item.category} ${item.kind} ${(item.provides || []).join(" ")}`
      );
    });

    if (!filtered.length) {
      container.innerHTML = `<div class="empty-state">No catalog items match your filter.</div>`;
      return;
    }

    const groups = new Map();
    for (const item of filtered) {
      const key = item.category || "General";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }

    container.innerHTML = "";
    for (const [category, groupItems] of groups.entries()) {
      const section = document.createElement("div");
      const installableMissing = groupItems
        .filter((i) => !i.installed && i.installable)
        .map((i) => i.id);

      const head = document.createElement("div");
      head.className = "catalog-group-head";
      head.innerHTML = `
        <h3 class="catalog-group-title">${escapeHtml(category)} <span class="count-tag">${groupItems.length}</span></h3>
        ${
          installableMissing.length > 0
            ? `<button type="button" class="btn btn-xs" data-install-group>Install Group (${installableMissing.length})</button>`
            : `<span class="badge badge-green">All installed</span>`
        }
      `;
      const groupBtn = head.querySelector("[data-install-group]");
      if (groupBtn) {
        groupBtn.addEventListener("click", () => installCatalogItems(installableMissing));
      }
      section.appendChild(head);

      const grid = document.createElement("div");
      grid.className = "catalog-grid";
      for (const item of groupItems) {
        const card = document.createElement("div");
        card.className = "catalog-card";

        const tierLbl = TIER_LABELS[item.tier] || item.tier;
        const tierCls = TIER_BADGE_CLASS[item.tier] || "";
        const statusBadge = item.installed
          ? item.enabled
            ? `<span class="badge badge-green">Installed · Enabled</span>`
            : `<span class="badge badge-blue">Installed · Disabled</span>`
          : item.partially_installed
          ? `<span class="badge badge-warn">Partial</span>`
          : `<span class="badge">Not installed</span>`;

        const actionBtn = item.installed
          ? `<span class="footprint">~${item.est_tokens || 0} tok</span>`
          : item.installable
          ? `<button type="button" class="btn btn-sm btn-primary" data-install-id="${escapeHtml(item.id)}" ${state.jobRunning ? "disabled" : ""}>Install</button>`
          : `<a class="btn btn-sm btn-ghost" href="${escapeHtml(item.repo || "#")}" target="_blank" rel="noopener">Manual Setup</a>`;

        const pfData =
          item.id === "freefall" || item.install_method === "freefall-release"
            ? item.preflight || state.freefallPreflight
            : null;
        const cardPreflightHtml = pfData ? renderPreflightHtml(pfData) : "";

        card.innerHTML = `
          <div class="catalog-card-top">
            <div class="catalog-card-head">
              <span class="item-name">${escapeHtml(item.label || item.id)}</span>
              ${statusBadge}
            </div>
            <div class="catalog-badges">
              <span class="badge ${tierCls}">${escapeHtml(tierLbl)}</span>
              <span class="badge">${escapeHtml(item.kind)}</span>
              <span class="badge">${escapeHtml(item.install_method)}</span>
            </div>
            <p class="item-desc">${escapeHtml(item.description || "")}</p>
            ${cardPreflightHtml}
          </div>
          <div class="catalog-card-foot">
            ${item.repo ? `<a href="${escapeHtml(item.repo)}" target="_blank" rel="noopener">GitHub / Docs ↗</a>` : `<span></span>`}
            ${actionBtn}
          </div>
        `;
        const instBtn = card.querySelector("[data-install-id]");
        if (instBtn) {
          instBtn.addEventListener("click", () => installCatalogItems([item.id]));
        }
        grid.appendChild(card);
      }
      section.appendChild(grid);
      container.appendChild(section);
    }
  }

  function renderAll() {
    renderAgentSwitcher();
    renderBudget();
    renderPresets();
    renderPlugins();
    renderMcps();
    renderSkills();
  }

  function renderSources() {
    const tbody = $("#sources-tbody");
    const sources = state.sources?.sources || [];
    $("#last-checked").textContent = formatTime(state.sources?.last_checked);

    const updatesCount = sources.filter((s) => s.status === "update-available").length;
    const badge = $("#updates-badge");
    if (updatesCount > 0) {
      badge.textContent = String(updatesCount);
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }

    tbody.innerHTML = "";
    for (const s of sources) {
      const tr = document.createElement("tr");
      const label = STATUS_LABELS[s.status] || s.status;
      tr.innerHTML = `
        <td>
          <strong>${escapeHtml(s.label)}</strong>
          <span class="source-msg">${escapeHtml(s.message || "")}</span>
        </td>
        <td><span class="badge">${escapeHtml(s.type)}</span></td>
        <td class="mono">${escapeHtml(s.current || "—")}</td>
        <td class="mono">${escapeHtml(s.latest || "—")}</td>
        <td><span class="status-pill status-${escapeHtml(s.status)}">${escapeHtml(label)}</span></td>
        <td class="col-action">
          <button type="button" class="btn btn-sm" data-update-one="${escapeHtml(s.id)}" ${state.jobRunning ? "disabled" : ""}>Update</button>
        </td>
      `;
      tr.querySelector("[data-update-one]").addEventListener("click", () => runUpdate([s.id]));
      tbody.appendChild(tr);
    }
  }

  async function togglePlugin(name, enabled, checkbox) {
    checkbox.disabled = true;
    try {
      const data = await api(`/api/plugins/${encodeURIComponent(name)}/toggle`, {
        method: "POST",
        body: JSON.stringify({ agent: state.agent, enabled }),
      });
      state.app = data.state;
      renderAll();
      toast(`Plugin "${name}" ${enabled ? "enabled" : "disabled"}.`);
    } catch (err) {
      checkbox.checked = !enabled;
      checkbox.disabled = false;
      toast(`Failed to toggle "${name}": ${err.message}`, "error");
    }
  }

  async function toggleSkill(id, enabled, checkbox) {
    checkbox.disabled = true;
    try {
      const data = await api(`/api/skills/${encodeURIComponent(id)}/toggle`, {
        method: "POST",
        body: JSON.stringify({ agent: state.agent, enabled }),
      });
      state.app = data.state;
      renderAll();
      toast(`Skill "${id}" ${enabled ? "enabled" : "disabled"}.`);
    } catch (err) {
      checkbox.checked = !enabled;
      checkbox.disabled = false;
      toast(`Failed to toggle "${id}": ${err.message}`, "error");
    }
  }

  async function toggleMcp(name, enabled, checkbox) {
    checkbox.disabled = true;
    try {
      const data = await api(`/api/mcps/${encodeURIComponent(name)}/toggle`, {
        method: "POST",
        body: JSON.stringify({ agent: state.agent, enabled }),
      });
      state.app = data.state;
      renderAll();
      toast(`MCP "${name}" ${enabled ? "enabled" : "disabled"}.`);
    } catch (err) {
      checkbox.checked = !enabled;
      checkbox.disabled = false;
      toast(`Failed to toggle "${name}": ${err.message}`, "error");
    }
  }

  function appendLogTo(el, entry) {
    const line = document.createElement("div");
    line.className = `log-${entry.level || "out"}`;
    const timePart = (entry.ts || "").slice(11, 19);
    line.textContent = timePart ? `[${timePart}] ${entry.message}` : entry.message;
    el.appendChild(line);
    el.scrollTop = el.scrollHeight;
  }

  function setPill(el, status, text) {
    el.className = `status-pill status-${status}`;
    el.textContent = text;
  }

  async function installCatalogItems(ids) {
    if (!ids.length || state.jobRunning) return;
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }

    state.jobRunning = true;
    $("#install-modal-title").textContent = `Installing ${ids.length} item${ids.length === 1 ? "" : "s"}…`;
    $("#install-log").innerHTML = "";
    setPill($("#install-status-pill"), "running", "Running…");
    $("#install-modal").classList.remove("hidden");
    renderCatalog();

    try {
      const res = await api("/api/catalog/install", {
        method: "POST",
        body: JSON.stringify({ agent: state.agent, ids, enable: false }),
      });
      const es = new EventSource(`/api/jobs/${encodeURIComponent(res.job_id)}/stream`);
      state.eventSource = es;

      es.addEventListener("log", (ev) => {
        try {
          const entry = JSON.parse(ev.data);
          appendLogTo($("#install-log"), entry);
          appendLogTo($("#update-log"), entry);
        } catch {
          appendLogTo($("#install-log"), { level: "out", message: ev.data });
        }
      });

      es.addEventListener("done", async (ev) => {
        es.close();
        state.eventSource = null;
        state.jobRunning = false;
        const done = JSON.parse(ev.data);
        setPill(
          $("#install-status-pill"),
          done.status,
          done.status === "done"
            ? "Done"
            : done.status === "partial"
            ? `Partial (${done.failed.length} failed)`
            : "Failed"
        );
        $("#install-modal-title").textContent =
          done.status === "done" ? "Install Complete" : "Install Finished";
        await Promise.all([loadState(), loadCatalog()]);
        toast(
          `Install ${done.status}: ${done.succeeded.length} ok, ${done.failed.length} failed.`,
          done.failed.length ? "error" : "ok"
        );
      });

      es.onerror = () => {
        if (state.jobRunning) {
          es.close();
          state.eventSource = null;
          state.jobRunning = false;
          setPill($("#install-status-pill"), "error", "Stream lost");
          renderCatalog();
        }
      };
    } catch (err) {
      state.jobRunning = false;
      setPill($("#install-status-pill"), "error", "Failed");
      appendLogTo($("#install-log"), { level: "error", message: err.message });
      renderCatalog();
      toast(`Install failed: ${err.message}`, "error");
    }
  }

  function openPresetModal(preset = null) {
    const isEdit = Boolean(preset);
    $("#modal-title").textContent = isEdit ? `Edit Preset: ${preset.name}` : "Save Current as Preset";
    $("#preset-id-input").value = isEdit ? preset.id : "";
    $("#preset-name-input").value = isEdit ? preset.name : "";
    $("#preset-desc-input").value = isEdit ? preset.description || "" : "";
    $("#preset-delete-btn").classList.toggle("hidden", !isEdit);

    const selectedPlugins = new Set(
      isEdit ? preset.plugins || [] : (state.app?.plugins || []).filter((p) => p.enabled).map((p) => p.name)
    );
    const selectedSkills = new Set(
      isEdit ? preset.skills || [] : (state.app?.skills || []).filter((s) => s.enabled).map((s) => s.id)
    );
    const selectedMcps = new Set(
      isEdit ? preset.mcps || [] : (state.app?.mcps || []).filter((m) => m.enabled).map((m) => m.name)
    );

    const fillChecks = (boxSel, allNames, selectedSet) => {
      const box = $(boxSel);
      box.innerHTML = "";
      const union = Array.from(new Set([...allNames, ...selectedSet])).sort((a, b) => a.localeCompare(b));
      if (!union.length) {
        box.innerHTML = `<span class="section-hint">None</span>`;
        return;
      }
      for (const name of union) {
        const lbl = document.createElement("label");
        lbl.className = "check-item";
        lbl.innerHTML = `<input type="checkbox" value="${escapeHtml(name)}" ${selectedSet.has(name) ? "checked" : ""} /> <span>${escapeHtml(name)}</span>`;
        box.appendChild(lbl);
      }
    };

    fillChecks("#preset-plugins-checks", (state.app?.plugins || []).map((p) => p.name), selectedPlugins);
    fillChecks("#preset-skills-checks", (state.app?.skills || []).map((s) => s.id), selectedSkills);
    fillChecks("#preset-mcps-checks", (state.app?.mcps || []).map((m) => m.name), selectedMcps);

    $("#preset-modal").classList.remove("hidden");
    $("#preset-name-input").focus();
  }

  function closePresetModal() {
    $("#preset-modal").classList.add("hidden");
  }

  async function savePreset(event) {
    event.preventDefault();
    const id = $("#preset-id-input").value.trim();
    const payload = {
      agent: state.agent,
      name: $("#preset-name-input").value.trim(),
      description: $("#preset-desc-input").value.trim(),
      plugins: $$("#preset-plugins-checks input:checked").map((el) => el.value),
      skills: $$("#preset-skills-checks input:checked").map((el) => el.value),
      mcps: $$("#preset-mcps-checks input:checked").map((el) => el.value),
    };
    try {
      const data = id
        ? await api(`/api/presets/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify(payload) })
        : await api("/api/presets", { method: "POST", body: JSON.stringify(payload) });
      state.app = data.state;
      renderAll();
      closePresetModal();
      toast(`Preset "${payload.name}" saved.`);
    } catch (err) {
      toast(`Failed to save preset: ${err.message}`, "error");
    }
  }

  async function deleteCurrentPreset() {
    const id = $("#preset-id-input").value.trim();
    if (!id) return;
    if (!confirm(`Delete preset "${$("#preset-name-input").value}"?`)) return;
    try {
      const data = await api(`/api/presets/${encodeURIComponent(id)}${agentQuery()}`, { method: "DELETE" });
      state.selectedPresets.delete(id);
      state.app = data.state;
      renderAll();
      closePresetModal();
      toast("Preset deleted.");
    } catch (err) {
      toast(`Failed to delete preset: ${err.message}`, "error");
    }
  }

  async function checkUpdates() {
    const btn = $("#check-updates-btn");
    btn.disabled = true;
    btn.textContent = "Checking…";
    try {
      state.sources = await api("/api/updates/check", {
        method: "POST",
        body: JSON.stringify({ agent: state.agent }),
      });
      renderSources();
      toast("Update check complete.");
    } catch (err) {
      toast(`Check failed: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Check for Updates";
    }
  }

  async function runUpdate(ids) {
    if (state.jobRunning) return;
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }

    state.jobRunning = true;
    $("#update-all-btn").disabled = true;
    renderSources();
    $("#update-log").innerHTML = "";
    setPill($("#job-status-pill"), "running", "Running…");

    try {
      const res = await api("/api/updates/run", {
        method: "POST",
        body: JSON.stringify({ agent: state.agent, ...(ids ? { ids } : {}) }),
      });
      const es = new EventSource(`/api/jobs/${encodeURIComponent(res.job_id)}/stream`);
      state.eventSource = es;

      es.addEventListener("log", (ev) => {
        try {
          appendLogTo($("#update-log"), JSON.parse(ev.data));
        } catch {
          appendLogTo($("#update-log"), { level: "out", message: ev.data });
        }
      });

      es.addEventListener("done", async (ev) => {
        es.close();
        state.eventSource = null;
        state.jobRunning = false;
        $("#update-all-btn").disabled = false;
        const done = JSON.parse(ev.data);
        setPill(
          $("#job-status-pill"),
          done.status,
          done.status === "done"
            ? "Done"
            : done.status === "partial"
            ? `Partial (${done.failed.length} failed)`
            : "Failed"
        );
        await Promise.all([loadSources(), loadState(), loadCatalog()]);
        toast(
          `Update ${done.status}: ${done.succeeded.length} ok, ${done.failed.length} failed.`,
          done.failed.length ? "error" : "ok"
        );
      });

      es.onerror = () => {
        if (state.jobRunning) {
          es.close();
          state.eventSource = null;
          state.jobRunning = false;
          $("#update-all-btn").disabled = false;
          setPill($("#job-status-pill"), "error", "Stream lost");
          renderSources();
        }
      };
    } catch (err) {
      state.jobRunning = false;
      $("#update-all-btn").disabled = false;
      setPill($("#job-status-pill"), "error", "Failed");
      renderSources();
      toast(`Could not start update: ${err.message}`, "error");
    }
  }

  function openSyncModal() {
    const agents = state.app?.agents || [];
    const sourceSel = $("#sync-source-select");
    sourceSel.innerHTML = "";
    for (const a of agents) {
      const opt = document.createElement("option");
      opt.value = a.id;
      opt.textContent = `${a.label}${a.detected ? "" : " (not detected)"}`;
      sourceSel.appendChild(opt);
    }
    if (agents.some((a) => a.id === state.agent)) {
      sourceSel.value = state.agent;
    }
    populateSyncTargets();
    $("#sync-modal").classList.remove("hidden");
    refreshSyncPreview();
  }

  function closeSyncModal() {
    $("#sync-modal").classList.add("hidden");
  }

  function populateSyncTargets() {
    const sourceId = $("#sync-source-select").value;
    const box = $("#sync-targets-checks");
    const agents = state.app?.agents || [];
    box.innerHTML = "";
    for (const a of agents) {
      if (a.id === sourceId) continue;
      const lbl = document.createElement("label");
      lbl.className = "check-item";
      lbl.innerHTML = `<input type="checkbox" value="${escapeHtml(a.id)}" ${a.detected ? "checked" : ""} /> <span>${escapeHtml(a.label)}${a.detected ? "" : " (not detected)"}</span>`;
      lbl.querySelector("input").addEventListener("change", () => refreshSyncPreview());
      box.appendChild(lbl);
    }
  }

  function getSyncPayload() {
    const source_agent = $("#sync-source-select").value;
    const target_agents = $$("#sync-targets-checks input:checked").map((el) => el.value);
    const include_plugin_skills = $("#sync-include-plugins").checked;
    const overwrite = $("#sync-overwrite").checked;
    const dest_state = document.querySelector('input[name="sync-dest-state"]:checked')?.value || "disabled";
    const mode = document.querySelector('input[name="sync-mode"]:checked')?.value || "copy";
    return { source_agent, target_agents, include_plugin_skills, overwrite, dest_state, mode };
  }

  async function refreshSyncPreview() {
    const body = $("#sync-preview-body");
    const note = $("#sync-summary-note");
    const applyBtn = $("#sync-apply-btn");
    const payload = getSyncPayload();
    if (!payload.target_agents.length) {
      body.innerHTML = `<div class="empty-state">Select at least one target agent to preview sync changes.</div>`;
      note.textContent = "";
      applyBtn.disabled = true;
      return;
    }

    body.innerHTML = `<div class="empty-state">Calculating dry-run diff…</div>`;
    applyBtn.disabled = true;
    try {
      const preview = await api("/api/sync/preview", {
        method: "POST",
        body: JSON.stringify(payload),
      });

      const symlinkInput = $("#sync-mode-symlink");
      const symlinkLbl = $("#sync-symlink-label");
      if (preview.symlink_supported === false) {
        symlinkInput.disabled = true;
        if (symlinkInput.checked) {
          document.querySelector('input[name="sync-mode"][value="copy"]').checked = true;
        }
        symlinkLbl.title = "Symlink mode is disabled on Windows; Copy is used instead.";
      } else {
        symlinkInput.disabled = false;
        symlinkLbl.title = "Create symbolic links to the source skill directory.";
      }

      const t = preview.totals || {};
      note.textContent =
        `${t.to_add || 0} to add · ${t.skipped || 0} skipped · ${t.incompatible || 0} incompatible · ` +
        `+${(t.est_added_tokens || 0).toLocaleString()} active tok`;
      applyBtn.disabled = (t.to_add || 0) === 0;
      applyBtn.textContent = (t.to_add || 0) > 0 ? `Sync Skills (${t.to_add})` : "Nothing to Sync";

      body.innerHTML = (preview.targets || [])
        .map((tp) => {
          const addRows = (tp.to_add || [])
            .map(
              (r) =>
                `<div class="sync-item-row"><span class="badge badge-green">${r.overwrite ? "Overwrite" : "Will add"}</span> <span class="mono">${escapeHtml(r.id)}</span> <span class="sync-src-tag">${escapeHtml(r.source_label)}</span> <span class="sync-row-right">${r.target_enabled ? "enabled" : "disabled"} · ~${r.est_tokens} tok</span></div>`
            )
            .join("");
          const skipRows = (tp.skipped || [])
            .map(
              (r) =>
                `<div class="sync-item-row"><span class="badge">Skipped</span> <span class="mono">${escapeHtml(r.id)}</span> <span class="sync-src-tag">${escapeHtml(r.reason)}</span></div>`
            )
            .join("");
          const incompatRows = (tp.incompatible || [])
            .map(
              (r) =>
                `<div class="sync-item-row"><span class="badge badge-warn">Incompatible</span> <span class="mono">${escapeHtml(r.label)}</span> <span class="sync-src-tag">${escapeHtml(r.reason)}${r.details ? ` (${escapeHtml(r.details)})` : ""}</span></div>`
            )
            .join("");
          const content =
            addRows + skipRows + incompatRows ||
            `<div class="section-hint">No skills found in source agent.</div>`;
          return `
            <div class="sync-target-block">
              <div class="sync-target-head">
                <strong>${escapeHtml(preview.source_label)} → ${escapeHtml(tp.label)}</strong>
                <span class="footprint">${tp.to_add.length} add · ${tp.skipped.length} skip · ${tp.incompatible.length} incompatible</span>
              </div>
              <div class="sync-item-list">${content}</div>
            </div>
          `;
        })
        .join("");
    } catch (err) {
      body.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
      note.textContent = "";
      applyBtn.disabled = true;
    }
  }

  async function applySync() {
    const applyBtn = $("#sync-apply-btn");
    const payload = getSyncPayload();
    if (!payload.target_agents.length) return;
    applyBtn.disabled = true;
    applyBtn.textContent = "Syncing…";
    try {
      const data = await api("/api/sync/apply", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.app = data.state;
      renderAll();
      if (state.catalog) loadCatalog().catch(() => {});
      const totals = data.result?.totals || {};
      const errCount = totals.errors || 0;
      toast(
        `Synced ${totals.added || 0} skill(s) (${totals.skipped || 0} skipped${errCount ? `, ${errCount} error(s)` : ""}). Backups created.`,
        errCount ? "error" : "ok"
      );
      closeSyncModal();
    } catch (err) {
      toast(`Sync failed: ${err.message}`, "error");
      applyBtn.disabled = false;
      applyBtn.textContent = "Sync Skills";
    }
  }

  function wireEvents() {
    $$(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.tab;
        state.activeTab = target;
        $$(".tab").forEach((t) => {
          const active = t.dataset.tab === target;
          t.classList.toggle("active", active);
          t.setAttribute("aria-selected", String(active));
        });
        $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${target}`));
        if (target === "catalog" && !state.catalog) {
          loadCatalog().catch((err) => toast(err.message, "error"));
        }
        if (target === "updater" && !state.sources) {
          loadSources().catch((err) => toast(err.message, "error"));
        }
      });
    });

    $("#search-input").addEventListener("input", (e) => {
      state.search = e.target.value.trim().toLowerCase();
      renderPlugins();
      renderMcps();
      renderSkills();
      if (state.catalog) renderCatalog();
    });

    $$("[data-skill-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.skillFilter = btn.dataset.skillFilter;
        $$("[data-skill-filter]").forEach((b) =>
          b.classList.toggle("active", b.dataset.skillFilter === state.skillFilter)
        );
        renderSkills();
      });
    });

    $$("[data-tier-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tierFilter = btn.dataset.tierFilter;
        $$("[data-tier-filter]").forEach((b) =>
          b.classList.toggle("active", b.dataset.tierFilter === state.tierFilter)
        );
        renderCatalog();
      });
    });

    $("#category-select").addEventListener("change", (e) => {
      state.categoryFilter = e.target.value;
      renderCatalog();
    });

    const instantToggle = $("#instant-apply-toggle");
    instantToggle.checked = state.instantApply;
    instantToggle.addEventListener("change", (e) => {
      state.instantApply = e.target.checked;
      localStorage.setItem("asm_instant_apply", state.instantApply ? "1" : "0");
    });

    $("#clear-minimal-btn").addEventListener("click", async () => {
      const hasMinimal = (state.app?.presets || []).some((p) => p.id === "minimal");
      state.selectedPresets.clear();
      if (hasMinimal) {
        state.selectedPresets.add("minimal");
        await applySelectedPresets(["minimal"]);
      } else {
        await applySelectedPresets([]);
      }
    });

    $("#union-clear-btn").addEventListener("click", () => {
      state.selectedPresets.clear();
      state.unionPreview = null;
      renderPresets();
    });

    $("#union-apply-btn").addEventListener("click", () => {
      applySelectedPresets(Array.from(state.selectedPresets));
    });

    $("#refresh-btn").addEventListener("click", async () => {
      try {
        await Promise.all([loadState(), loadCatalog(), loadSources(), loadFreefallPreflight()]);
        toast("State refreshed.");
      } catch (err) {
        toast(`Refresh failed: ${err.message}`, "error");
      }
    });

    $("#sync-skills-btn").addEventListener("click", openSyncModal);
    $("#sync-source-select").addEventListener("change", () => {
      populateSyncTargets();
      refreshSyncPreview();
    });
    $("#sync-include-plugins").addEventListener("change", refreshSyncPreview);
    $("#sync-overwrite").addEventListener("change", refreshSyncPreview);
    $$('input[name="sync-dest-state"]').forEach((el) => el.addEventListener("change", refreshSyncPreview));
    $$('input[name="sync-mode"]').forEach((el) => el.addEventListener("change", refreshSyncPreview));
    $("#sync-preview-btn").addEventListener("click", refreshSyncPreview);
    $("#sync-apply-btn").addEventListener("click", applySync);
    $$("[data-close-sync]").forEach((el) => el.addEventListener("click", closeSyncModal));

    $("#save-current-btn").addEventListener("click", () => openPresetModal(null));
    $("#preset-form").addEventListener("submit", savePreset);
    $("#preset-delete-btn").addEventListener("click", deleteCurrentPreset);
    $$("[data-close-modal]").forEach((el) => el.addEventListener("click", closePresetModal));
    $$("[data-close-install]").forEach((el) =>
      el.addEventListener("click", () => $("#install-modal").classList.add("hidden"))
    );

    $("#check-updates-btn").addEventListener("click", checkUpdates);
    $("#update-all-btn").addEventListener("click", () => runUpdate(null));
    $("#clear-log-btn").addEventListener("click", () => {
      $("#update-log").textContent = "Cleared.";
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!$("#preset-modal").classList.contains("hidden")) closePresetModal();
        if (!$("#install-modal").classList.contains("hidden")) $("#install-modal").classList.add("hidden");
        if (!$("#sync-modal").classList.contains("hidden")) closeSyncModal();
      } else if (e.key === "/" && document.activeElement?.tagName !== "INPUT") {
        e.preventDefault();
        $("#search-input").focus();
      }
    });
  }

  async function init() {
    wireEvents();
    try {
      await initAgent();
      await Promise.all([loadState(), loadSources(), loadFreefallPreflight()]);
      await loadCatalog();
    } catch (err) {
      toast(`Failed to load state: ${err.message}`, "error");
    }
  }

  init();
})();
