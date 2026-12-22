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

function isValidLatLon(lat, lon) {
  return (
    Number.isFinite(lat) &&
    Number.isFinite(lon) &&
    lat >= -90 &&
    lat <= 90 &&
    lon >= -180 &&
    lon <= 180
  );
}

function parseStrictNumber(raw) {
  if (typeof raw !== "string") return Number.NaN;
  if (!/^\s*[+-]?\d+(?:\.\d+)?\s*$/.test(raw)) return Number.NaN;
  return Number.parseFloat(raw);
}

function parseDirectCoords(raw) {
  const text = String(raw || "").trim();
  if (!text) return null;

  // 1. Plain "lat, lon" or "lat lon"
  const plain = text.match(/^\s*([+-]?\d+(?:\.\d+)?)\s*[\s,]\s*([+-]?\d+(?:\.\d+)?)\s*$/);
  if (plain) {
    const lat = Number.parseFloat(plain[1]);
    const lon = Number.parseFloat(plain[2]);
    if (isValidLatLon(lat, lon)) return { lat, lon };
  }

  // 2. Google Maps exact pin "!3d<lat>!4d<lon>"
  const pin = text.match(/!3d([+-]?\d+(?:\.\d+)?)!4d([+-]?\d+(?:\.\d+)?)/);
  if (pin) {
    const lat = Number.parseFloat(pin[1]);
    const lon = Number.parseFloat(pin[2]);
    if (isValidLatLon(lat, lon)) return { lat, lon };
  }

  // 3. Google Maps "@lat,lon"
  const atCoords = text.match(/@([+-]?\d+(?:\.\d+)?),([+-]?\d+(?:\.\d+)?)/);
  if (atCoords) {
    const lat = Number.parseFloat(atCoords[1]);
    const lon = Number.parseFloat(atCoords[2]);
    if (isValidLatLon(lat, lon)) return { lat, lon };
  }

  // 4. OpenStreetMap "#map=zoom/lat/lon"
  const osmHash = text.match(/#map=\d+(?:\.\d+)?\/([+-]?\d+(?:\.\d+)?)\/([+-]?\d+(?:\.\d+)?)/);
  if (osmHash) {
    const lat = Number.parseFloat(osmHash[1]);
    const lon = Number.parseFloat(osmHash[2]);
    if (isValidLatLon(lat, lon)) return { lat, lon };
  }

  // 5. URL query params: q=lat,lon | ll=lat,lon | query=lat,lon | mlat=...&mlon=...
  try {
    const url = new URL(text);
    const mlat = url.searchParams.get("mlat");
    const mlon = url.searchParams.get("mlon");
    if (mlat !== null && mlon !== null) {
      const lat = parseStrictNumber(mlat);
      const lon = parseStrictNumber(mlon);
      if (isValidLatLon(lat, lon)) return { lat, lon };
    }
    for (const key of ["q", "ll", "query", "center"]) {
      const val = url.searchParams.get(key);
      if (!val) continue;
      const m = val.match(/^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$/);
      if (m) {
        const lat = Number.parseFloat(m[1]);
        const lon = Number.parseFloat(m[2]);
        if (isValidLatLon(lat, lon)) return { lat, lon };
      }
    }
  } catch {
    // Not a URL — fall through to place search
  }

  return null;
}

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
  const label = enabled ? "Auto narration: ON" : "Auto narration: OFF";
  btn.className = enabled ? "icon-btn icon-only active" : "icon-btn icon-only";
  btn.setAttribute("aria-pressed", String(Boolean(enabled)));
  btn.setAttribute("aria-label", label);
  btn.title = label;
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
    clearSimSearch();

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

    setSelectValuePreservingCustom(document.getElementById("cfgModel"), g.model, "gemini-helium");
    document.getElementById("cfgThinkingLevel").value = g.thinking_level || "";
    setSelectValuePreservingCustom(
      document.getElementById("cfgTtsModel"),
      g.tts_model,
      "gemini-3.8-flash-lite-tts"
    );
    setSelectValuePreservingCustom(document.getElementById("cfgVoice"), g.tts_voice, "Charon");
    document.getElementById("cfgTtsStyle").value = g.tts_style_prompt || "";
    document.getElementById("cfgMinDist").value = t.min_distance_meters ?? 120;
    document.getElementById("cfgMinCooldown").value = t.min_cooldown_seconds ?? 5;
    document.getElementById("cfgMaxSilence").value = t.max_silence_seconds ?? 200;
    document.getElementById("cfgUserProfile").value = state.currentConfig.user_profile || "";
    document.getElementById("cfgSystemPrompt").value = state.currentConfig.system_prompt || "";

    renderConfigLenses(state.currentConfig.lenses || []);
  }

  const SIM_SEARCH_BTN_LABEL = "Go";
  let simSearchAbortController = null;

  function applySimCoords() {
    const lat = Number.parseFloat(document.getElementById("simLat").value);
    const lon = Number.parseFloat(document.getElementById("simLon").value);
    if (!isValidLatLon(lat, lon)) {
      setSimSearchError("Coordinates must be between -90..90 lat and -180..180 lon.");
      return;
    }
    cancelSimSearch();
    setSimSearchError("");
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
    closeConfigDrawer();
  }

  function cancelSimSearch() {
    if (simSearchAbortController) {
      simSearchAbortController.abort();
      simSearchAbortController = null;
    }
    const btn = document.getElementById("simSearchBtn");
    if (btn) {
      btn.disabled = false;
      btn.textContent = SIM_SEARCH_BTN_LABEL;
    }
  }

  function setSimSearchError(message = "") {
    const el = document.getElementById("simSearchError");
    if (!el) return;
    el.textContent = message;
    el.classList.toggle("visible", Boolean(message));
  }

  function clearSimSearchResults() {
    const container = document.getElementById("simSearchResults");
    if (!container) return;
    container.innerHTML = "";
    container.classList.remove("visible");
  }

  function clearSimSearch() {
    cancelSimSearch();
    setSimSearchError("");
    clearSimSearchResults();
  }

  function renderSimSearchResults(results) {
    const container = document.getElementById("simSearchResults");
    if (!container) return;
    container.innerHTML = "";
    if (!results.length) {
      container.classList.remove("visible");
      return;
    }
    for (const item of results) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sim-search-result";
      const labelEl = document.createElement("span");
      labelEl.className = "sim-result-label";
      labelEl.textContent = item.label || `${item.lat}, ${item.lon}`;
      btn.appendChild(labelEl);
      if (item.detail) {
        const detailEl = document.createElement("span");
        detailEl.className = "sim-result-detail";
        detailEl.textContent = item.detail;
        btn.appendChild(detailEl);
      }
      btn.addEventListener("click", () => {
        clearSimSearch();
        setSimPreset(item.lat, item.lon);
      });
      container.appendChild(btn);
    }
    container.classList.add("visible");
  }

  async function searchSimPlace() {
    const input = document.getElementById("simPlaceInput");
    const btn = document.getElementById("simSearchBtn");
    if (!input || !btn) return;
    const raw = input.value.trim();
    cancelSimSearch();
    setSimSearchError("");
    if (!raw) {
      clearSimSearchResults();
      return;
    }

    const direct = parseDirectCoords(raw);
    if (direct) {
      clearSimSearchResults();
      setSimPreset(Number(direct.lat.toFixed(5)), Number(direct.lon.toFixed(5)));
      return;
    }

    if (/^https?:\/\//i.test(raw)) {
      clearSimSearchResults();
      setSimSearchError(
        "Couldn't extract coordinates from that link — open it in Maps and paste the full URL or coordinates."
      );
      return;
    }

    const controller = new AbortController();
    simSearchAbortController = controller;
    btn.disabled = true;
    btn.textContent = "…";
    try {
      const res = await apiFetch(`/api/geo/search?q=${encodeURIComponent(raw)}&limit=5`, {
        signal: controller.signal,
      });
      if (controller.signal.aborted || simSearchAbortController !== controller) return;
      const data = await res.json().catch(() => ({}));
      if (controller.signal.aborted || simSearchAbortController !== controller) return;
      if (!res.ok) {
        clearSimSearchResults();
        setSimSearchError(formatApiErrorDetail(data, `Search failed (HTTP ${res.status}).`));
        return;
      }
      const results = Array.isArray(data.results) ? data.results : [];
      if (!results.length) {
        clearSimSearchResults();
        setSimSearchError("No matching places found.");
        return;
      }
      renderSimSearchResults(results);
    } catch (err) {
      if (err?.name === "AbortError" || controller.signal.aborted) return;
      clearSimSearchResults();
      setSimSearchError(err?.message || "Network error while searching places.");
    } finally {
      if (simSearchAbortController === controller) {
        simSearchAbortController = null;
        btn.disabled = false;
        btn.textContent = SIM_SEARCH_BTN_LABEL;
      }
    }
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
    closeConfigDrawer();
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
    if (state.gps.coords) {
      document.getElementById("simLat").value = state.gps.coords.lat.toFixed(5);
      document.getElementById("simLon").value = state.gps.coords.lon.toFixed(5);
    }
    populateConfigDrawerUI();
    document.getElementById("configBackdrop").classList.add("open");
  }

  function closeConfigDrawer() {
    cancelSimSearch();
    document.getElementById("configBackdrop").classList.remove("open");
  }

  async function saveConfigToServer() {
    if (!state.configEditable || !state.activeProfile) return;
    setConfigActionError("");

    const updated = JSON.parse(JSON.stringify(state.currentConfig || {}));
    updated.gemini = updated.gemini || {};
    updated.gemini.model =
      document.getElementById("cfgModel").value || updated.gemini.model || "gemini-helium";
    updated.gemini.thinking_level = document.getElementById("cfgThinkingLevel").value || null;
    updated.gemini.tts_model =
      document.getElementById("cfgTtsModel").value ||
      updated.gemini.tts_model ||
      "gemini-3.8-flash-lite-tts";
    updated.gemini.tts_voice =
      document.getElementById("cfgVoice").value || updated.gemini.tts_voice || "Charon";
    updated.gemini.tts_style_prompt = document.getElementById("cfgTtsStyle").value;

    updated.triggers = updated.triggers || {};
    updated.triggers.min_distance_meters = parseNonNegativeFloat(
      document.getElementById("cfgMinDist").value,
      120
    );
    updated.triggers.min_cooldown_seconds = parseNonNegativeFloat(
      document.getElementById("cfgMinCooldown").value,
      5
    );
    updated.triggers.max_silence_seconds = parseNonNegativeFloat(
      document.getElementById("cfgMaxSilence").value,
      200
    );

    updated.user_profile = document.getElementById("cfgUserProfile").value;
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
    setSimPreset,
    searchSimPlace,
    clearSimSearch,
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
