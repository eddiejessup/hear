import { apiFetch, sanitizeProfileId, setActiveProfile, setAutoTriggerEnabled } from "./api.js";
import {
  escapeHtml,
  formatUptime,
  GpsState,
  isGenerating,
  parseNonNegativeFloat,
  patchSection,
  setTopLevelState,
} from "./state.js";

function setSelectValuePreservingCustom(selectEl, value, fallback) {
  const resolved = value || fallback;
  if (resolved && !Array.from(selectEl.options).some((opt) => opt.value === resolved)) {
    const customOpt = document.createElement("option");
    customOpt.value = resolved;
    customOpt.textContent = `${resolved} (Custom)`;
    selectEl.appendChild(customOpt);
  }
  selectEl.value = resolved;
}

export function renderDebugInfo(
  info,
  { sessionId = null, activeProfile = null, deviceId = null } = {}
) {
  if (!info) return;
  const badge = document.getElementById("versionBadge");
  if (badge) {
    const revShort =
      info.cloud_run_revision && info.cloud_run_revision !== "local"
        ? ` • ${info.cloud_run_revision.replace(/^hear-/, "")}`
        : " • local";
    badge.textContent = `${info.git_commit}${revShort}`;
  }
  const box = document.getElementById("debugInfoBox");
  if (box) {
    const profileLabel = activeProfile ? activeProfile : "Guest (anonymous)";
    box.innerHTML = [
      `<div><strong>Profile:</strong> ${escapeHtml(profileLabel)}</div>`,
      `<div><strong>Device ID:</strong> ${escapeHtml(deviceId || "--")}</div>`,
      `<div><strong>Session ID:</strong> ${escapeHtml(sessionId || "--")}</div>`,
      `<div><strong>Git Commit:</strong> ${escapeHtml(info.git_commit)} (${escapeHtml(info.git_commit_time)})</div>`,
      `<div><strong>Built At:</strong> ${escapeHtml(info.build_time)}</div>`,
      `<div><strong>Revision:</strong> ${escapeHtml(info.cloud_run_revision)} (${escapeHtml(info.cloud_run_service)})</div>`,
      `<div><strong>Server Boot:</strong> ${escapeHtml(info.server_started_at)} (up ${formatUptime(info.server_uptime_seconds)})</div>`,
      `<div><strong>Python:</strong> ${escapeHtml(info.python_version)}</div>`,
    ].join("");
  }
}

export function updateAutoTriggerButton(enabled) {
  const btn = document.getElementById("autoToggleBtn");
  btn.textContent = enabled ? "Auto: ON" : "Auto: OFF";
  btn.className = enabled ? "icon-btn active" : "icon-btn";
}

export function updateProfileBadge(activeProfile) {
  const badge = document.getElementById("profileBadge");
  if (!badge) return;
  if (activeProfile) {
    badge.textContent = activeProfile;
    badge.className = "badge clickable profile-badge tone-active";
    badge.title = `Active profile: ${activeProfile} (tap to switch or configure)`;
  } else {
    badge.textContent = "Guest";
    badge.className = "badge clickable profile-badge";
    badge.title = "Guest mode (this device only — tap to select or create a profile)";
  }
}

export function createDrawersController({
  state,
  audio,
  telemetry,
  renderLensesStrip,
  sendPing,
  startGpsWatch,
  syncStateFromServer,
  bumpProfileEpoch,
  recordSessionReset,
}) {
  function setProfileCreateError(message = "") {
    const el = document.getElementById("profileCreateError");
    if (!el) return;
    el.textContent = message;
    el.classList.toggle("visible", Boolean(message));
  }

  function setConfigActionError(message = "") {
    const el = document.getElementById("configActionError");
    if (!el) return;
    el.textContent = message;
    el.classList.toggle("visible", Boolean(message));
  }

  function formatApiErrorDetail(data, fallback) {
    if (!data) return fallback;
    if (typeof data.detail === "string" && data.detail.trim()) return data.detail;
    if (Array.isArray(data.detail) && data.detail.length > 0) {
      const first = data.detail[0];
      if (first && typeof first.msg === "string") {
        const loc = Array.isArray(first.loc) ? `${first.loc.slice(-1)[0]}: ` : "";
        return `${loc}${first.msg}`;
      }
    }
    return fallback;
  }

  function renderProfileDropdown() {
    const select = document.getElementById("profileSelect");
    if (!select) return;
    select.innerHTML = "";

    const guestOpt = document.createElement("option");
    guestOpt.value = "";
    guestOpt.textContent = "Guest (this device only)";
    select.appendChild(guestOpt);

    for (const prof of state.profiles || []) {
      const opt = document.createElement("option");
      opt.value = prof.profile_id;
      opt.textContent = prof.has_custom_config
        ? `${prof.profile_id} (custom config)`
        : prof.profile_id;
      select.appendChild(opt);
    }

    select.value = state.activeProfile || "";
  }

  function createLensRowElement({ id, name, enabled, prompt }) {
    const div = document.createElement("div");
    div.className = "lens-editor-item";
    div.innerHTML = `
      <div style="display:flex; gap:8px; align-items:center;">
        <input type="checkbox" class="lens-enabled" ${enabled ? "checked" : ""} />
        <input type="text" class="lens-name" value="${escapeHtml(name)}" placeholder="Lens Name" style="flex:1;" />
        <button type="button" class="icon-btn lens-remove-btn">🗑️</button>
      </div>
      <input type="hidden" class="lens-id" value="${escapeHtml(id)}" />
      <textarea class="lens-prompt" style="min-height:54px;" placeholder="Prompt instructions for this lens…">${escapeHtml(prompt)}</textarea>
    `;
    return div;
  }

  function renderConfigLenses(lenses) {
    const container = document.getElementById("cfgLensesList");
    container.innerHTML = "";
    lenses.forEach((lens, idx) => {
      container.appendChild(
        createLensRowElement({
          id: lens.id || `lens_${idx}`,
          name: lens.name || "",
          enabled: lens.enabled !== false,
          prompt: lens.prompt || "",
        })
      );
    });
  }

  function populateConfigDrawerUI() {
    renderProfileDropdown();
    setProfileCreateError("");
    setConfigActionError("");

    const editable = Boolean(state.configEditable && state.activeProfile);
    const hasCustom = Boolean(state.hasCustomConfig);
    const notice = document.getElementById("configModeNotice");
    if (notice) {
      if (!editable) {
        notice.textContent =
          "Viewing read-only server default configuration. Select or create a profile above to customize settings and sync walks across devices.";
        notice.className = "config-notice readonly";
      } else if (hasCustom) {
        notice.textContent = `Profile "${state.activeProfile}" uses a custom configuration saved for this profile.`;
        notice.className = "config-notice custom";
      } else {
        notice.textContent = `Profile "${state.activeProfile}" is inheriting the server default configuration. Save changes below to customize it.`;
        notice.className = "config-notice";
      }
    }

    const fieldset = document.getElementById("configFields");
    if (fieldset) {
      fieldset.disabled = !editable;
    }

    const actions = document.getElementById("configActions");
    if (actions) {
      actions.classList.toggle("hidden", !editable);
    }
    const resetBtn = document.getElementById("resetConfigBtn");
    if (resetBtn) {
      resetBtn.classList.toggle("hidden", !(editable && hasCustom));
    }

    if (!state.currentConfig) return;
    const g = state.currentConfig.gemini || {};
    const t = state.currentConfig.triggers || {};

    setSelectValuePreservingCustom(
      document.getElementById("cfgModel"),
      g.model,
      "gemini-4-hydrogen"
    );
    document.getElementById("cfgThinkingLevel").value = g.thinking_level || "";
    setSelectValuePreservingCustom(document.getElementById("cfgVoice"), g.tts_voice, "Charon");
    document.getElementById("cfgTtsEnabled").value = String(g.tts_enabled ?? true);
    document.getElementById("cfgTtsStyle").value = g.tts_style_prompt || "";
    document.getElementById("cfgMinDist").value = t.min_distance_meters ?? 120;
    document.getElementById("cfgMinCooldown").value = t.min_cooldown_seconds ?? 90;
    document.getElementById("cfgMaxSilence").value = t.max_silence_seconds ?? 300;
    document.getElementById("cfgSystemPrompt").value = state.currentConfig.system_prompt || "";

    renderConfigLenses(state.currentConfig.lenses || []);
  }

  function openSimDrawer() {
    syncStateFromServer();
    if (state.gps.coords) {
      document.getElementById("simLat").value = state.gps.coords.lat.toFixed(5);
      document.getElementById("simLon").value = state.gps.coords.lon.toFixed(5);
    }
    document.getElementById("simBackdrop").classList.add("open");
  }

  function closeSimDrawer() {
    document.getElementById("simBackdrop").classList.remove("open");
  }

  function applySimCoords() {
    const lat = parseFloat(document.getElementById("simLat").value);
    const lon = parseFloat(document.getElementById("simLon").value);
    if (Number.isNaN(lat) || Number.isNaN(lon)) return;
    patchSection(
      "gps",
      {
        simulated: true,
        status: GpsState.SIMULATED,
        coords: { lat, lon, accuracy: 5 },
        lastFixAt: Date.now(),
        lastError: null,
      },
      "gps_simulated"
    );
    sendPing(false);
    closeSimDrawer();
  }

  function setSimPreset(lat, lon) {
    document.getElementById("simLat").value = lat;
    document.getElementById("simLon").value = lon;
    applySimCoords();
  }

  function nudgeSim(northMeters, eastMeters) {
    const baseLat = state.gps.coords ? state.gps.coords.lat : 51.5142;
    const baseLon = state.gps.coords ? state.gps.coords.lon : -0.0885;
    const dLat = northMeters / 111320;
    const dLon = eastMeters / (111320 * Math.cos((baseLat * Math.PI) / 180));
    document.getElementById("simLat").value = (baseLat + dLat).toFixed(5);
    document.getElementById("simLon").value = (baseLon + dLon).toFixed(5);
    applySimCoords();
  }

  function resumeRealGps() {
    patchSection(
      "gps",
      {
        simulated: false,
        status: GpsState.WAITING,
        coords: null,
        lastFixAt: null,
        lastError: null,
      },
      "gps_real"
    );
    closeSimDrawer();
    startGpsWatch();
  }

  async function startNewWalk() {
    if (isGenerating(state)) return;
    const hasMessages = document.querySelectorAll("#feed .msg-card").length > 0;
    if (hasMessages && !confirm("Start a new walk? Your current walk remains saved in history.")) {
      return;
    }
    const res = await apiFetch("/api/session/reset", { method: "POST" });
    if (res.ok) {
      const data = await res.json();
      bumpProfileEpoch();
      audio.stopAndReset();
      setTopLevelState({ sessionId: data.session_id }, "session_reset");
      patchSection("network", { lastPingSnapshot: null }, "session_reset");
      patchSection(
        "trigger",
        { status: data.trigger_status, updatedAt: Date.now() },
        "session_reset"
      );
      document.getElementById("feed").innerHTML =
        `<div id="emptyState" class="empty-state">New walk started. Previous walk saved in history.</div>`;
      recordSessionReset(data.session_id);
      closeSimDrawer();
    }
  }

  function toggleAutoTrigger() {
    const nextEnabled = !state.device.autoTriggerEnabled;
    setAutoTriggerEnabled(nextEnabled);
    patchSection("device", { autoTriggerEnabled: nextEnabled }, "auto_trigger_toggled");
    updateAutoTriggerButton(nextEnabled);
    sendPing(false);
  }

  function addLensRow() {
    if (!state.configEditable) return;
    const container = document.getElementById("cfgLensesList");
    const id = `custom_${Math.random().toString(36).slice(2, 7)}`;
    container.appendChild(
      createLensRowElement({
        id,
        name: "",
        enabled: true,
        prompt: "",
      })
    );
  }

  async function switchProfile(nextProfileId) {
    if (isGenerating(state)) {
      renderProfileDropdown();
      setProfileCreateError("Wait for the current narration or reply to finish before switching.");
      return;
    }
    const cleanNext = sanitizeProfileId(nextProfileId);
    const previous = state.activeProfile || "";
    if (cleanNext === previous) return;

    setProfileCreateError("");
    setConfigActionError("");
    const select = document.getElementById("profileSelect");
    if (select) select.disabled = true;

    try {
      await telemetry.flush();
      bumpProfileEpoch();
      setActiveProfile(cleanNext);

      const ok = await syncStateFromServer({ forceFeedRender: true });
      if (!ok) {
        bumpProfileEpoch();
        setActiveProfile(previous);
        renderProfileDropdown();
        setProfileCreateError(
          "Could not switch profiles (server unreachable). Stayed on previous profile."
        );
        return;
      }

      audio.stopAndReset();
      setTopLevelState({ selectedLensId: "" }, "profile_switched");
      patchSection("network", { lastPingSnapshot: null }, "profile_switched");
      if (document.getElementById("configBackdrop").classList.contains("open")) {
        populateConfigDrawerUI();
      }
    } finally {
      if (select) select.disabled = false;
    }
  }

  async function createProfileFromInput() {
    const input = document.getElementById("newProfileInput");
    const raw = input.value.trim();
    const cleaned = sanitizeProfileId(raw);
    if (!cleaned) {
      setProfileCreateError("Enter a profile name using letters, numbers, '-' or '_'.");
      return;
    }
    if (isGenerating(state)) {
      setProfileCreateError("Wait for the current narration or reply to finish first.");
      return;
    }
    setProfileCreateError("");

    const createBtn = document.getElementById("createProfileBtn");
    createBtn.disabled = true;
    try {
      const res = await apiFetch("/api/profiles", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ profile_id: cleaned }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setProfileCreateError(data.detail || `Failed to create profile (HTTP ${res.status}).`);
        return;
      }
      input.value = "";
      await switchProfile(data.profile_id);
    } catch (err) {
      setProfileCreateError(err?.message || "Network error creating profile.");
    } finally {
      createBtn.disabled = false;
    }
  }

  async function openConfigDrawer() {
    await syncStateFromServer();
    populateConfigDrawerUI();
    document.getElementById("configBackdrop").classList.add("open");
  }

  function closeConfigDrawer() {
    document.getElementById("configBackdrop").classList.remove("open");
  }

  async function saveConfigToServer() {
    if (!state.configEditable || !state.activeProfile) return;
    setConfigActionError("");

    const updated = JSON.parse(JSON.stringify(state.currentConfig || {}));
    updated.gemini = updated.gemini || {};
    updated.gemini.model =
      document.getElementById("cfgModel").value || updated.gemini.model || "gemini-4-hydrogen";
    updated.gemini.thinking_level = document.getElementById("cfgThinkingLevel").value || null;
    updated.gemini.tts_voice =
      document.getElementById("cfgVoice").value || updated.gemini.tts_voice || "Charon";
    updated.gemini.tts_enabled = document.getElementById("cfgTtsEnabled").value === "true";
    updated.gemini.tts_style_prompt = document.getElementById("cfgTtsStyle").value;

    updated.triggers = updated.triggers || {};
    updated.triggers.min_distance_meters = parseNonNegativeFloat(
      document.getElementById("cfgMinDist").value,
      120
    );
    updated.triggers.min_cooldown_seconds = parseNonNegativeFloat(
      document.getElementById("cfgMinCooldown").value,
      90
    );
    updated.triggers.max_silence_seconds = parseNonNegativeFloat(
      document.getElementById("cfgMaxSilence").value,
      300
    );

    updated.system_prompt = document.getElementById("cfgSystemPrompt").value;

    const lensItems = document.querySelectorAll("#cfgLensesList .lens-editor-item");
    const newLenses = [];
    lensItems.forEach((item) => {
      const name = item.querySelector(".lens-name").value.trim();
      const prompt = item.querySelector(".lens-prompt").value.trim();
      const id =
        item.querySelector(".lens-id").value.trim() ||
        name.toLowerCase().replace(/[^a-z0-9]+/g, "_");
      const enabled = item.querySelector(".lens-enabled").checked;
      if (name && prompt) {
        newLenses.push({ id, name, enabled, prompt });
      }
    });
    updated.lenses = newLenses;

    const saveBtn = document.getElementById("saveConfigBtn");
    const resetBtn = document.getElementById("resetConfigBtn");
    saveBtn.disabled = true;
    resetBtn.disabled = true;
    try {
      const res = await apiFetch("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(updated),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setConfigActionError(
          formatApiErrorDetail(data, `Failed to save configuration (HTTP ${res.status}).`)
        );
        return;
      }
      const updatedProfiles = (state.profiles || []).map((p) =>
        p.profile_id === data.active_profile
          ? { ...p, has_custom_config: data.has_custom_config }
          : p
      );
      setTopLevelState(
        {
          currentConfig: data.config,
          hasCustomConfig: data.has_custom_config,
          profiles: updatedProfiles,
        },
        "config_saved"
      );
      patchSection(
        "trigger",
        { status: data.trigger_status, updatedAt: Date.now() },
        "config_saved"
      );
      renderLensesStrip(state.currentConfig.lenses || []);
      closeConfigDrawer();
      sendPing(false);
    } catch (err) {
      setConfigActionError(err?.message || "Network error while saving configuration.");
    } finally {
      saveBtn.disabled = false;
      resetBtn.disabled = false;
    }
  }

  async function resetConfigToDefault() {
    if (!state.configEditable || !state.activeProfile) return;
    if (
      !confirm(`Reset profile "${state.activeProfile}" back to the server default configuration?`)
    ) {
      return;
    }
    setConfigActionError("");
    const saveBtn = document.getElementById("saveConfigBtn");
    const resetBtn = document.getElementById("resetConfigBtn");
    saveBtn.disabled = true;
    resetBtn.disabled = true;
    try {
      const res = await apiFetch("/api/config", { method: "DELETE" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setConfigActionError(
          formatApiErrorDetail(data, `Failed to reset configuration (HTTP ${res.status}).`)
        );
        return;
      }
      const updatedProfiles = (state.profiles || []).map((p) =>
        p.profile_id === data.active_profile
          ? { ...p, has_custom_config: data.has_custom_config }
          : p
      );
      setTopLevelState(
        {
          currentConfig: data.config,
          hasCustomConfig: data.has_custom_config,
          profiles: updatedProfiles,
        },
        "config_reset"
      );
      patchSection(
        "trigger",
        { status: data.trigger_status, updatedAt: Date.now() },
        "config_reset"
      );
      renderLensesStrip(state.currentConfig.lenses || []);
      populateConfigDrawerUI();
      sendPing(false);
    } catch (err) {
      setConfigActionError(err?.message || "Network error while resetting configuration.");
    } finally {
      saveBtn.disabled = false;
      resetBtn.disabled = false;
    }
  }

  return {
    openSimDrawer,
    closeSimDrawer,
    setSimPreset,
    applySimCoords,
    nudgeSim,
    resumeRealGps,
    startNewWalk,
    toggleAutoTrigger,
    openConfigDrawer,
    closeConfigDrawer,
    addLensRow,
    switchProfile,
    createProfileFromInput,
    saveConfigToServer,
    resetConfigToDefault,
    populateConfigDrawerUI,
  };
}
