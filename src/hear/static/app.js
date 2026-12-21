import { apiFetch, getActiveProfile, getAutoTriggerEnabled, setActiveProfile } from "./api.js";
import { createAudioController } from "./audio.js";
import {
  createDrawersController,
  renderDebugInfo,
  updateAutoTriggerButton,
  updateProfileBadge,
} from "./drawers.js";
import {
  bootstrapNativePrefs,
  installNativeEventHandler,
  isNativeAndroid,
  isNativeWalkActive,
  syncNativeSession,
} from "./native.js";
import {
  approxDistanceMeters,
  appState,
  computeTriggerGate,
  escapeHtml,
  formatAgeShort,
  GenerationState,
  GpsState,
  getEffectiveGpsStatus,
  getEstimatedCooldownRemaining,
  isGenerating,
  isPausedAudio,
  isPlayingAudio,
  NetworkState,
  patchSection,
  setTopLevelState,
  subscribeState,
} from "./state.js";
import { createTelemetryClient, FrontendEventType, TelemetryLevel } from "./telemetry.js";

const mainAudio = document.getElementById("mainAudio");
const audioBar = document.getElementById("audioBar");
const speedBtn = document.getElementById("speedBtn");

const VISIBILITY_SYNC_MIN_INTERVAL_MS = 10_000;
const GPS_WATCH_PING_MIN_INTERVAL_MS = 3_000;
const COOLDOWN_WAKEUP_BUFFER_MS = 120;
let lastStateSyncAt = 0;
let cooldownWakeupTimer = null;
let profileEpoch = 0;
let syncSeq = 0;
let renderedSessionId = null;
let renderedMessageIds = [];
let lastRenderedFeedSignature = null;

function clearCooldownWakeup() {
  if (cooldownWakeupTimer !== null) {
    clearTimeout(cooldownWakeupTimer);
    cooldownWakeupTimer = null;
  }
}

function scheduleCooldownWakeup(triggerStatus) {
  clearCooldownWakeup();
  if (!appState.device.autoTriggerEnabled) return;
  if (isNativeAndroid() && !appState.gps.simulated) return;
  const remS = triggerStatus?.cooldown_remaining_s;
  if (
    !triggerStatus ||
    triggerStatus.should_trigger ||
    typeof remS !== "number" ||
    remS <= 0 ||
    isGenerating() ||
    isPlayingAudio() ||
    isPausedAudio()
  ) {
    return;
  }
  const delayMs = Math.ceil(remS * 1000) + COOLDOWN_WAKEUP_BUFFER_MS;
  cooldownWakeupTimer = setTimeout(() => {
    cooldownWakeupTimer = null;
    periodicPing();
  }, delayMs);
}

function bumpProfileEpoch() {
  clearCooldownWakeup();
  profileEpoch += 1;
  return profileEpoch;
}

function recordSessionReset(sessionId) {
  renderedSessionId = sessionId || null;
  renderedMessageIds = [];
  lastRenderedFeedSignature = buildFeedSignature(renderedSessionId, renderedMessageIds);
}

function recordAppendedMessages(...msgs) {
  for (const msg of msgs) {
    if (msg?.id) {
      renderedMessageIds.push(msg.id);
    }
  }
  renderedSessionId = appState.sessionId || renderedSessionId;
  lastRenderedFeedSignature = buildFeedSignature(renderedSessionId, renderedMessageIds);
}

const telemetry = createTelemetryClient({ state: appState });

const audio = createAudioController({
  mainAudio,
  audioBar,
  speedBtn,
  state: appState,
  onAudioEnded: () => sendPing(true),
  onNextTrack: (reason) => triggerNarration(reason),
  onMediaSessionAction: (action) =>
    telemetry.track(FrontendEventType.MEDIASESSION_ACTION, { action }),
});

const drawers = createDrawersController({
  state: appState,
  audio,
  telemetry,
  sendPing,
  startGpsWatch,
  syncStateFromServer,
  bumpProfileEpoch,
  recordSessionReset,
});

// ---------------------------------------------------------------------------
// Live State UI Rendering (driven by state subscriptions + 1s ticker)
// ---------------------------------------------------------------------------
function setBadge(el, text, tone = "muted") {
  if (!el) return;
  el.textContent = text;
  const clickable = el.classList.contains("clickable") ? " clickable" : "";
  const toneClass = tone && tone !== "muted" ? ` tone-${tone}` : "";
  el.className = `badge${clickable}${toneClass}`;
}

const ICON_HERE = `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9" /><circle cx="12" cy="12" r="5" /><circle cx="12" cy="12" r="1.8" fill="currentColor" stroke="none" /></svg>`;
const ICON_SEND = `<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" /></svg>`;
const ICON_SPIN = `<svg class="spin-icon" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56" /></svg>`;
const ICON_SPIN_SM = `<svg class="spin-icon" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56" /></svg>`;
const ICON_PIN = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-6-5.33-6-10a6 6 0 1 1 12 0c0 4.67-6 10-6 10Z" /><circle cx="12" cy="11" r="2.2" /></svg>`;
const ICON_PLAY = `<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6,4 20,12 6,20" /></svg>`;
let lastActionMode = null;

function updateActionButton() {
  const btn = document.getElementById("sendBtn");
  const input = document.getElementById("chatInput");
  if (!btn || !input) return;

  const generating = isGenerating();
  const hasText = input.value.trim().length > 0;
  const mode = generating ? "loading" : hasText ? "send" : "here";
  btn.disabled = generating;
  if (mode === lastActionMode) return;
  lastActionMode = mode;

  if (mode === "loading") {
    btn.innerHTML = ICON_SPIN;
    btn.setAttribute("aria-label", "Generating…");
    btn.title = "Generating…";
  } else if (mode === "send") {
    btn.innerHTML = ICON_SEND;
    btn.setAttribute("aria-label", "Send");
    btn.title = "Send";
  } else {
    btn.innerHTML = ICON_HERE;
    btn.setAttribute("aria-label", "Tell me about here");
    btn.title = "Tell me about here";
  }
}

function renderStateUI() {
  updateActionButton();
  audio.syncPlayerUI();
  const nowMs = Date.now();
  const gpsStatus = getEffectiveGpsStatus(appState, nowMs);
  const coords = appState.gps.coords;
  const trig = appState.trigger.status;
  const gate = computeTriggerGate(appState, nowMs);

  const nativeIdle = isNativeAndroid() && !isNativeWalkActive() && !appState.gps.simulated;

  const locLabel = document.getElementById("locLabel");
  if (coords) {
    locLabel.hidden = false;
    locLabel.textContent =
      coords.short_label || `${coords.lat.toFixed(5)}, ${coords.lon.toFixed(5)}`;
  } else if (nativeIdle) {
    locLabel.hidden = true;
    locLabel.textContent = "";
  } else if (gpsStatus === GpsState.UNSUPPORTED) {
    locLabel.hidden = false;
    locLabel.textContent = "Geolocation not supported in this browser";
  } else if (gpsStatus === GpsState.ERROR && appState.gps.lastError) {
    locLabel.hidden = false;
    locLabel.textContent = `GPS waiting (${appState.gps.lastError}) — or use Sim`;
  } else {
    locLabel.hidden = false;
    locLabel.textContent = "Waiting for GPS lock…";
  }

  // 2. GPS freshness badge
  const gpsBadge = document.getElementById("gpsStatusBadge");
  if (gpsStatus === GpsState.SIMULATED) {
    setBadge(gpsBadge, "GPS sim", "active");
  } else if (nativeIdle) {
    setBadge(gpsBadge, "GPS off", "muted");
  } else if (gpsStatus === GpsState.ACTIVE) {
    const age = formatAgeShort(appState.gps.lastFixAt, nowMs);
    const acc = coords?.accuracy ? ` ±${Math.round(coords.accuracy)}m` : "";
    setBadge(gpsBadge, `GPS ${age}${acc}`, "ok");
  } else if (gpsStatus === GpsState.STALE) {
    const age = formatAgeShort(appState.gps.lastFixAt, nowMs);
    setBadge(gpsBadge, `GPS stale ${age}`, "muted");
  } else if (gpsStatus === GpsState.ERROR || gpsStatus === GpsState.UNSUPPORTED) {
    setBadge(gpsBadge, "GPS err", "error");
  } else {
    setBadge(gpsBadge, "GPS wait", "warn");
  }

  // 3. Distance badge
  const distBadge = document.getElementById("distBadge");
  const minDist = Math.round(
    trig?.min_distance_m ?? appState.currentConfig?.triggers?.min_distance_meters ?? 120
  );
  const distVal =
    trig?.distance_moved_m !== null && trig?.distance_moved_m !== undefined
      ? `${Math.round(trig.distance_moved_m)}m`
      : "0m";
  setBadge(distBadge, `${distVal}/${minDist}m`, "muted");

  // 4. Primary trigger/activity gate badge (clickable to inspect full state)
  const gateBadge = document.getElementById("statusGateBadge");
  setBadge(gateBadge, gate.label, gate.tone);

  // 5. Sync / device health badge
  const syncBadge = document.getElementById("syncBadge");
  if (appState.network.status === NetworkState.OFFLINE) {
    setBadge(syncBadge, "Offline", "error");
  } else if (appState.network.status === NetworkState.ERROR) {
    setBadge(syncBadge, "Sync err", "error");
  } else if (appState.network.lastPingAt) {
    const pingAge = formatAgeShort(appState.network.lastPingAt, nowMs);
    setBadge(syncBadge, `Sync ${pingAge}`, "muted");
  } else {
    setBadge(syncBadge, "Sync --", "muted");
  }

  // 6. Collapsible State Inspector panel (only render DOM when expanded)
  const panel = document.getElementById("stateInspectorPanel");
  if (panel?.classList.contains("open")) {
    const coordStr = coords
      ? `${coords.lat.toFixed(5)}, ${coords.lon.toFixed(5)}${coords.accuracy ? ` (±${Math.round(coords.accuracy)}m)` : ""}`
      : "--";
    const cooldownS = getEstimatedCooldownRemaining(appState, nowMs);
    const silenceStr =
      trig?.silence_elapsed_s !== null && trig?.silence_elapsed_s !== undefined
        ? `${Math.round(trig.silence_elapsed_s)}s / ${Math.round(trig.max_silence_s)}s`
        : "--";
    const speedRate = appState.playback.speeds[appState.playback.speedIdx];
    const items = [
      ["Profile", appState.activeProfile ? appState.activeProfile : "Guest (anon)"],
      ["Device", appState.deviceId || "--"],
      ["GPS", `${gpsStatus} • fix ${formatAgeShort(appState.gps.lastFixAt, nowMs)}`],
      ["Coords", coordStr],
      ["Gate", `${gate.code} (${gate.label})`],
      ["Cooldown / Silence", `${Math.ceil(cooldownS)}s • ${silenceStr}`],
      ["Playback", `${appState.playback.status} • ${speedRate}x`],
      [
        "Generation",
        appState.generation.status === GenerationState.IDLE
          ? "idle"
          : `${appState.generation.status}${appState.generation.phase ? ` • ${appState.generation.phase}` : ""} (${appState.generation.reason || "manual"})`,
      ],
      [
        "Device State",
        `auto:${appState.device.autoTriggerEnabled ? "on" : "off"} • vis:${appState.device.visibility}`,
      ],
      [
        "Network",
        `${appState.network.status} • ping ${formatAgeShort(appState.network.lastPingAt, nowMs)}${appState.network.lastError ? ` (${appState.network.lastError})` : ""}`,
      ],
      ["Session", appState.sessionId || "--"],
      [
        "Telemetry",
        (() => {
          const s = telemetry.getStats();
          return `q:${s.buffered} • sent:${s.sent}${s.dropped ? ` • drop:${s.dropped}` : ""}`;
        })(),
      ],
    ];
    if (appState.gps.lastError) {
      items.push(["GPS Error", appState.gps.lastError]);
    }
    if (appState.playback.lastError) {
      items.push(["Audio Error", appState.playback.lastError]);
    }
    const canPatchInPlace =
      panel.childElementCount === items.length &&
      items.every(([label], idx) => panel.children[idx]?.dataset.label === label);
    if (canPatchInPlace) {
      items.forEach(([, val], idx) => {
        const valEl = panel.children[idx].querySelector(".state-item-value");
        if (valEl && valEl.textContent !== val) {
          valEl.textContent = val;
          valEl.title = val;
        }
      });
    } else {
      panel.innerHTML = items
        .map(
          ([label, val]) => `
        <div class="state-item" data-label="${escapeHtml(label)}">
          <span class="state-item-label">${escapeHtml(label)}</span>
          <span class="state-item-value" title="${escapeHtml(val)}">${escapeHtml(val)}</span>
        </div>`
        )
        .join("");
    }
  }
}

// ---------------------------------------------------------------------------
// Initialization & Event Wiring
// ---------------------------------------------------------------------------
function bindDomEvents() {
  document.getElementById("profileBadge").addEventListener("click", drawers.openConfigDrawer);
  document.getElementById("autoToggleBtn").addEventListener("click", drawers.toggleAutoTrigger);
  document.getElementById("newWalkBtn").addEventListener("click", drawers.startNewWalk);
  document.getElementById("openSettingsBtn").addEventListener("click", drawers.openConfigDrawer);

  document.getElementById("statusGateBadge").addEventListener("click", (event) => {
    const isOpen = document.getElementById("stateInspectorPanel").classList.toggle("open");
    event.currentTarget.setAttribute("aria-expanded", String(isOpen));
    renderStateUI();
  });

  speedBtn.addEventListener("click", audio.cycleSpeed);

  document.getElementById("chatForm").addEventListener("submit", sendChat);
  document.getElementById("chatInput").addEventListener("input", updateActionButton);

  // Delegated click handler for play buttons inside the message feed
  document.getElementById("feed").addEventListener("click", (event) => {
    const btn = event.target.closest(".play-clip-btn");
    if (!btn?.dataset.audioUrl) return;
    audio.playAudioUrl(btn.dataset.audioUrl, btn.dataset.title, btn.dataset.subtitle);
  });

  // Simulator controls inside Settings drawer
  document.getElementById("simSearchBtn").addEventListener("click", drawers.searchSimPlace);
  const simPlaceInput = document.getElementById("simPlaceInput");
  simPlaceInput.addEventListener("input", drawers.clearSimSearch);
  simPlaceInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      drawers.searchSimPlace();
    }
  });
  document.querySelectorAll("[data-sim-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const [lat, lon] = btn.dataset.simPreset.split(",").map(Number);
      drawers.setSimPreset(lat, lon);
    });
  });
  document.getElementById("applySimBtn").addEventListener("click", drawers.applySimCoords);
  document
    .getElementById("nudgeNorthBtn")
    .addEventListener("click", () => drawers.nudgeSim(150, 0));
  document
    .getElementById("nudgeSouthBtn")
    .addEventListener("click", () => drawers.nudgeSim(-150, 0));
  document
    .getElementById("nudgeWestBtn")
    .addEventListener("click", () => drawers.nudgeSim(0, -150));
  document.getElementById("nudgeEastBtn").addEventListener("click", () => drawers.nudgeSim(0, 150));
  document.getElementById("resumeGpsBtn").addEventListener("click", drawers.resumeRealGps);

  // Profile & Config drawer events
  const configBackdrop = document.getElementById("configBackdrop");
  configBackdrop.addEventListener("click", (event) => {
    if (event.target === configBackdrop) drawers.closeConfigDrawer();
  });
  document.getElementById("closeConfigBtn").addEventListener("click", drawers.closeConfigDrawer);
  document.getElementById("profileSelect").addEventListener("change", (event) => {
    drawers.switchProfile(event.target.value);
  });
  document
    .getElementById("createProfileBtn")
    .addEventListener("click", drawers.createProfileFromInput);
  document.getElementById("newProfileInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      drawers.createProfileFromInput();
    }
  });
  document.getElementById("addLensBtn").addEventListener("click", drawers.addLensRow);
  document.getElementById("saveConfigBtn").addEventListener("click", drawers.saveConfigToServer);
  document.getElementById("resetConfigBtn").addEventListener("click", drawers.resetConfigToDefault);
  document.getElementById("cfgLensesList").addEventListener("click", (event) => {
    const removeBtn = event.target.closest(".lens-remove-btn");
    if (removeBtn) {
      removeBtn.closest(".lens-editor-item")?.remove();
    }
  });

  // Device & network lifecycle listeners
  document.addEventListener("visibilitychange", () => {
    const visibility = document.visibilityState;
    patchSection("device", { visibility }, "visibility_change");
    if (
      visibility === "visible" &&
      !isGenerating() &&
      Date.now() - lastStateSyncAt > VISIBILITY_SYNC_MIN_INTERVAL_MS
    ) {
      syncStateFromServer();
    }
  });
  window.addEventListener("online", () => {
    patchSection("network", { status: NetworkState.OK, lastError: null }, "network_online");
    sendPing(false);
  });
  window.addEventListener("offline", () => {
    patchSection("network", { status: NetworkState.OFFLINE }, "network_offline");
  });
}

async function init() {
  bootstrapNativePrefs({ state: appState, speedBtn });
  const initialAuto = getAutoTriggerEnabled();
  patchSection("device", { autoTriggerEnabled: initialAuto }, "init_device_prefs");
  updateAutoTriggerButton(initialAuto);
  updateProfileBadge(getActiveProfile() || null);

  subscribeState(() => {
    renderStateUI();
    syncNativeSession(appState);
  });
  installNativeEventHandler({
    state: appState,
    onWalkStateChange: (walking) => {
      if (walking && appState.gps.watchId !== null && navigator.geolocation) {
        navigator.geolocation.clearWatch(appState.gps.watchId);
        patchSection("gps", { watchId: null }, "native_walk_started");
      } else if (!walking && !appState.gps.simulated) {
        patchSection(
          "gps",
          {
            status: GpsState.WAITING,
            coords: null,
            lastFixAt: null,
            lastError: null,
          },
          "native_walk_stopped"
        );
      }
    },
    onResume: () => {
      if (!isGenerating()) {
        syncStateFromServer();
      }
    },
    onNewNarration: () => {
      if (!isGenerating()) {
        syncStateFromServer();
      }
    },
    onAudioEnded: () => sendPing(true),
  });
  bindDomEvents();
  audio.setupAudioEvents();
  audio.setupMediaSession();
  telemetry.start();
  renderStateUI();
  await syncStateFromServer({ forceFeedRender: true });
  syncNativeSession(appState);
  telemetry.flush();
  startGpsWatch();
  setInterval(periodicPing, 6000);
  setInterval(() => {
    telemetry.checkGpsStaleness();
    if (document.visibilityState !== "hidden") {
      renderStateUI();
    }
  }, 1000);
}

function buildFeedSignature(sessionId, messageIds) {
  return `${sessionId || ""}::${(messageIds || []).join(",")}`;
}

function renderFeedMessages(messages) {
  const feed = document.getElementById("feed");
  feed.innerHTML = `
    <div id="emptyState" class="empty-state">
      Walk freely or tap <strong>Tell me about here</strong>.<br /><br />
      Double-tap <strong>Next Track</strong> on your Pixel Buds at any time to trigger a narration hands-free, or steer the agent below.
    </div>
  `;
  if (messages && messages.length > 0) {
    document.getElementById("emptyState").style.display = "none";
    for (const msg of messages) {
      appendMessageCard(msg, false);
    }
  }
}

async function syncStateFromServer({ forceFeedRender = false } = {}) {
  const reqEpoch = profileEpoch;
  const reqSeq = ++syncSeq;
  const requestedProfile = getActiveProfile();
  try {
    const autoParam = appState.device.autoTriggerEnabled ? "true" : "false";
    const res = await apiFetch(`/api/state?auto_trigger_enabled=${autoParam}`);
    if (reqEpoch !== profileEpoch || reqSeq !== syncSeq) {
      return false;
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      if (reqEpoch !== profileEpoch || reqSeq !== syncSeq) {
        return false;
      }
      patchSection(
        "network",
        { status: NetworkState.ERROR, lastError: `HTTP ${res.status}` },
        "state_error"
      );
      telemetry.track(
        FrontendEventType.API_ERROR,
        { endpoint: "/api/state", status_code: res.status, detail: err.detail || res.statusText },
        TelemetryLevel.ERROR
      );
      if (forceFeedRender) {
        addSystemBanner(`⚠️ ${err.detail || res.statusText}`);
      }
      return false;
    }

    const data = await res.json();
    if (reqEpoch !== profileEpoch || reqSeq !== syncSeq) {
      return false;
    }
    lastStateSyncAt = Date.now();

    let staleProfileNotice = null;
    if (requestedProfile && !data.active_profile) {
      setActiveProfile(null);
      staleProfileNotice = `Profile "${requestedProfile}" was not found on the server; switched to Guest mode.`;
    }

    setTopLevelState(
      {
        sessionId: data.session_id,
        activeProfile: data.active_profile,
        deviceId: data.device_id,
        profiles: data.profiles || [],
        currentConfig: data.config,
        configEditable: Boolean(data.config_editable),
        hasCustomConfig: Boolean(data.has_custom_config),
      },
      "state_synced"
    );
    patchSection("network", { status: NetworkState.OK, lastError: null }, "state_synced");
    patchSection("trigger", { status: data.trigger_status, updatedAt: Date.now() }, "state_synced");

    updateProfileBadge(data.active_profile);
    renderDebugInfo(data.debug_info, {
      sessionId: data.session_id,
      activeProfile: data.active_profile,
      deviceId: data.device_id,
    });

    if (!appState.gps.simulated && !appState.gps.lastFixAt) {
      patchSection("gps", { coords: data.current_location || null }, "initial_location");
    }

    const msgIds = (data.messages || []).map((m) => m.id || "");
    const nextSig = buildFeedSignature(data.session_id, msgIds);
    if (forceFeedRender || nextSig !== lastRenderedFeedSignature) {
      renderFeedMessages(data.messages || []);
      renderedSessionId = data.session_id || null;
      renderedMessageIds = msgIds;
      lastRenderedFeedSignature = nextSig;

      if (staleProfileNotice) {
        addSystemBanner(`ℹ️ ${staleProfileNotice}`);
      }
      if (!data.has_api_key) {
        addSystemBanner(
          "⚠️ GEMINI_API_KEY is not set on the server. Set GEMINI_API_KEY in your environment or .env file."
        );
      }
    }
    return true;
  } catch (err) {
    if (reqEpoch !== profileEpoch || reqSeq !== syncSeq) {
      return false;
    }
    console.error("Failed to sync state:", err);
    patchSection(
      "network",
      {
        status: navigator.onLine === false ? NetworkState.OFFLINE : NetworkState.ERROR,
        lastError: err?.message || "state_sync_failed",
      },
      "state_error"
    );
    telemetry.track(
      FrontendEventType.API_ERROR,
      { endpoint: "/api/state", error: err?.message || "state_sync_failed" },
      TelemetryLevel.ERROR
    );
    return false;
  }
}

// ---------------------------------------------------------------------------
// GPS Tracking & Server Ping Loop
// ---------------------------------------------------------------------------
function normalizeNonNegative(val) {
  return typeof val === "number" && Number.isFinite(val) && val >= 0 ? val : null;
}

function normalizeHeading(val) {
  return typeof val === "number" && Number.isFinite(val) && val >= 0 && val <= 360 ? val : null;
}

function startGpsWatch() {
  if (isNativeAndroid()) return;
  if (!navigator.geolocation) {
    patchSection(
      "gps",
      { status: GpsState.UNSUPPORTED, lastError: "Geolocation unsupported" },
      "gps_unsupported"
    );
    return;
  }
  if (appState.gps.watchId !== null) {
    navigator.geolocation.clearWatch(appState.gps.watchId);
  }
  const watchId = navigator.geolocation.watchPosition(
    (pos) => {
      if (appState.gps.simulated) return;
      patchSection(
        "gps",
        {
          status: GpsState.ACTIVE,
          lastFixAt: Date.now(),
          lastError: null,
          coords: {
            lat: pos.coords.latitude,
            lon: pos.coords.longitude,
            accuracy: normalizeNonNegative(pos.coords.accuracy),
            heading: normalizeHeading(pos.coords.heading),
            speed: normalizeNonNegative(pos.coords.speed),
            short_label: appState.gps.coords?.short_label,
          },
        },
        "gps_fix"
      );
      const snap = appState.network.lastPingSnapshot;
      const lastPingAt = appState.network.lastPingAt;
      const recentlyPingedNearby =
        snap &&
        typeof lastPingAt === "number" &&
        Date.now() - lastPingAt < GPS_WATCH_PING_MIN_INTERVAL_MS &&
        approxDistanceMeters(pos.coords.latitude, pos.coords.longitude, snap.lat, snap.lon) < 3.0;
      if (!recentlyPingedNearby) {
        sendPing(false);
      }
    },
    (err) => {
      if (appState.gps.simulated) return;
      console.warn("GPS watch error:", err.message);
      patchSection("gps", { status: GpsState.ERROR, lastError: err.message }, "gps_error");
    },
    {
      enableHighAccuracy: true,
      maximumAge: 5000,
      timeout: 15000,
    }
  );
  patchSection("gps", { watchId }, "gps_watch_started");
}

async function periodicPing() {
  if (isNativeAndroid() && !appState.gps.simulated) return;
  const coords = appState.gps.coords;
  if (!coords || isGenerating()) return;
  const gpsStatus = getEffectiveGpsStatus(appState);
  if (gpsStatus !== GpsState.ACTIVE && gpsStatus !== GpsState.SIMULATED) return;
  const autoEnabled = Boolean(appState.device.autoTriggerEnabled);
  const playing = isPlayingAudio();
  const paused = isPausedAudio();
  const snap = appState.network.lastPingSnapshot;
  if (
    !autoEnabled &&
    snap &&
    snap.isPlayingAudio === playing &&
    snap.isPausedAudio === paused &&
    snap.autoTriggerEnabled === autoEnabled &&
    approxDistanceMeters(coords.lat, coords.lon, snap.lat, snap.lon) < 3.0
  ) {
    return;
  }
  await sendPing(false);
}

async function sendPing(audioJustEnded = false) {
  const coords = appState.gps.coords;
  if (!coords) return;
  if (appState.network.pingInFlight && !audioJustEnded) return;
  appState.network.pingInFlight = true;
  const reqEpoch = profileEpoch;
  const autoEnabled = Boolean(appState.device.autoTriggerEnabled);
  const playing = isPlayingAudio();
  const paused = isPausedAudio();
  try {
    const res = await apiFetch("/api/ping", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        lat: coords.lat,
        lon: coords.lon,
        accuracy: normalizeNonNegative(coords.accuracy),
        heading: normalizeHeading(coords.heading),
        speed: normalizeNonNegative(coords.speed),
        auto_trigger_enabled: autoEnabled,
        is_playing_audio: playing,
        is_paused_audio: paused,
        audio_just_ended: audioJustEnded,
      }),
    });
    if (reqEpoch !== profileEpoch) return;
    if (!res.ok) {
      patchSection(
        "network",
        { status: NetworkState.ERROR, lastError: `Ping HTTP ${res.status}` },
        "ping_error"
      );
      telemetry.track(
        FrontendEventType.API_ERROR,
        { endpoint: "/api/ping", status_code: res.status },
        TelemetryLevel.WARN
      );
      return;
    }
    const data = await res.json();
    if (reqEpoch !== profileEpoch) return;
    const nowMs = Date.now();
    if (data.location?.short_label && appState.gps.coords) {
      patchSection(
        "gps",
        { coords: { ...appState.gps.coords, short_label: data.location.short_label } },
        "gps_label"
      );
    }
    patchSection(
      "network",
      {
        status: NetworkState.OK,
        lastPingAt: nowMs,
        lastError: null,
        lastPingSnapshot: {
          lat: coords.lat,
          lon: coords.lon,
          autoTriggerEnabled: autoEnabled,
          isPlayingAudio: playing,
          isPausedAudio: paused,
        },
      },
      "ping_ok"
    );
    patchSection("trigger", { status: data.trigger_status, updatedAt: nowMs }, "ping_ok");

    const liveGpsStatus = getEffectiveGpsStatus(appState, nowMs);
    const gpsReady = liveGpsStatus === GpsState.ACTIVE || liveGpsStatus === GpsState.SIMULATED;
    if (
      autoEnabled &&
      data.trigger_status?.should_trigger &&
      gpsReady &&
      !isGenerating() &&
      !isPlayingAudio()
    ) {
      clearCooldownWakeup();
      const cause = data.trigger_status.trigger_cause;
      triggerNarration(cause?.reason || "auto", cause?.detail || null);
    } else {
      scheduleCooldownWakeup(data.trigger_status);
    }
  } catch (err) {
    console.warn("Ping failed:", err);
    patchSection(
      "network",
      {
        status: navigator.onLine === false ? NetworkState.OFFLINE : NetworkState.ERROR,
        lastError: err?.message || "network_error",
      },
      "ping_error"
    );
    telemetry.track(
      FrontendEventType.API_ERROR,
      { endpoint: "/api/ping", error: err?.message || "network_error" },
      TelemetryLevel.WARN
    );
  } finally {
    appState.network.pingInFlight = false;
  }
}

// ---------------------------------------------------------------------------
// Narration & Chat Steering
// ---------------------------------------------------------------------------
async function postStreamingJson(url, body, { onPhase } = {}) {
  const res = await apiFetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream, application/json",
    },
    body: JSON.stringify(body),
  });

  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    return {
      ok: false,
      status: res.status,
      detail: err.detail || res.statusText,
    };
  }

  const contentType = res.headers.get("content-type") || "";
  if (!contentType.includes("text/event-stream") || !res.body) {
    const data = await res.json().catch(() => ({}));
    return { ok: true, data };
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let doneData = null;

  const processBlock = (block) => {
    const dataLines = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (dataLines.length === 0) return null;
    const ev = JSON.parse(dataLines.join("\n"));
    if (ev.phase === "error") {
      return {
        ok: false,
        status: ev.status_code || 500,
        detail: ev.detail || "Generation failed",
      };
    }
    if (ev.phase === "done") {
      doneData = ev;
      return null;
    }
    onPhase?.(ev);
    return null;
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split(/\r?\n\r?\n/);
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        if (!block.trim()) continue;
        const errResult = processBlock(block);
        if (errResult) return errResult;
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      const errResult = processBlock(buffer);
      if (errResult) return errResult;
    }
  } finally {
    reader.releaseLock();
  }

  if (!doneData) {
    throw new Error("Stream ended before completion");
  }
  return { ok: true, data: doneData };
}

function updateShortLabelIfPresent(shortLabel) {
  if (shortLabel && appState.gps.coords) {
    patchSection(
      "gps",
      { coords: { ...appState.gps.coords, short_label: shortLabel } },
      "gps_label"
    );
  }
}

async function triggerNarration(reason = "manual", reasonDetail = null) {
  if (isGenerating()) return;
  clearCooldownWakeup();
  const coords = appState.gps.coords;
  if (!coords) {
    alert("Waiting for GPS coordinates (or open Settings → Location Simulator).");
    return;
  }

  telemetry.track(FrontendEventType.NARRATION_TRIGGERED, {
    reason,
    gps_status: getEffectiveGpsStatus(appState),
    visibility: appState.device.visibility,
  });
  patchSection(
    "generation",
    { status: GenerationState.NARRATING, phase: null, startedAt: Date.now(), reason },
    "narration_start"
  );

  const reqEpoch = profileEpoch;
  let previewCard = null;
  try {
    const narrateBody = {
      lat: coords.lat,
      lon: coords.lon,
      heading: normalizeHeading(coords.heading),
      reason,
    };
    if (reasonDetail) {
      narrateBody.reason_detail = reasonDetail;
    }
    const result = await postStreamingJson("/api/narrate", narrateBody, {
      onPhase: (ev) => {
        if (reqEpoch !== profileEpoch) return;
        if (ev.phase) {
          patchSection("generation", { phase: ev.phase }, "narration_phase");
        }
        updateShortLabelIfPresent(ev.short_label || ev.message?.location?.short_label);
        if (ev.phase === "generating_audio" && ev.message && !previewCard) {
          const emptyEl = document.getElementById("emptyState");
          if (emptyEl) emptyEl.style.display = "none";
          previewCard = appendMessageCard(ev.message, false, { audioPending: true });
        }
      },
    });

    if (reqEpoch !== profileEpoch) return;
    if (!result.ok) {
      previewCard?.querySelector(".audio-pending-pill")?.remove();
      if (result.status !== 409) {
        patchSection(
          "network",
          { status: NetworkState.ERROR, lastError: `Narrate HTTP ${result.status}` },
          "narration_error"
        );
        telemetry.track(
          FrontendEventType.API_ERROR,
          { endpoint: "/api/narrate", status_code: result.status, reason },
          TelemetryLevel.ERROR
        );
        addSystemBanner(`Error: ${result.detail}`);
      }
      return;
    }

    const data = result.data;
    const emptyEl = document.getElementById("emptyState");
    if (emptyEl) emptyEl.style.display = "none";
    updateShortLabelIfPresent(data.message?.location?.short_label);
    patchSection("network", { status: NetworkState.OK, lastError: null }, "narration_ok");
    patchSection("trigger", { status: data.trigger_status, updatedAt: Date.now() }, "narration_ok");
    if (previewCard) {
      finalizeAssistantCardAudio(previewCard, data.message, true);
    } else {
      appendMessageCard(data.message, true);
    }
    recordAppendedMessages(data.message);
  } catch (err) {
    previewCard?.querySelector(".audio-pending-pill")?.remove();
    patchSection(
      "network",
      {
        status: navigator.onLine === false ? NetworkState.OFFLINE : NetworkState.ERROR,
        lastError: err?.message || "network_error",
      },
      "narration_error"
    );
    telemetry.track(
      FrontendEventType.API_ERROR,
      { endpoint: "/api/narrate", error: err?.message || "network_error", reason },
      TelemetryLevel.ERROR
    );
    addSystemBanner(`Network error: ${err.message}`);
  } finally {
    patchSection(
      "generation",
      { status: GenerationState.IDLE, phase: null, startedAt: null, reason: null },
      "narration_end"
    );
  }
}

async function sendChat(event) {
  event.preventDefault();
  if (isGenerating()) return;
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  if (!text) {
    triggerNarration("manual");
    return;
  }

  input.value = "";
  clearCooldownWakeup();
  updateActionButton();
  patchSection(
    "generation",
    { status: GenerationState.CHATTING, phase: null, startedAt: Date.now(), reason: "chat" },
    "chat_start"
  );

  const emptyEl = document.getElementById("emptyState");
  if (emptyEl) emptyEl.style.display = "none";
  const userCard = appendMessageCard(
    {
      role: "user",
      text,
      location_label: appState.gps.coords?.short_label,
    },
    false
  );

  const reqEpoch = profileEpoch;
  let previewCard = null;
  try {
    const result = await postStreamingJson(
      "/api/chat",
      {
        message: text,
        lat: appState.gps.coords?.lat ?? null,
        lon: appState.gps.coords?.lon ?? null,
      },
      {
        onPhase: (ev) => {
          if (reqEpoch !== profileEpoch) return;
          if (ev.phase) {
            patchSection("generation", { phase: ev.phase }, "chat_phase");
          }
          updateShortLabelIfPresent(ev.short_label || ev.message?.location?.short_label);
          if (ev.phase === "generating_audio" && ev.message && !previewCard) {
            previewCard = appendMessageCard(ev.message, false, { audioPending: true });
          }
        },
      }
    );
    if (reqEpoch !== profileEpoch) return;
    if (!result.ok) {
      if (previewCard) {
        previewCard.querySelector(".audio-pending-pill")?.remove();
      } else {
        userCard?.remove();
        input.value = text;
      }
      patchSection(
        "network",
        { status: NetworkState.ERROR, lastError: `Chat HTTP ${result.status}` },
        "chat_error"
      );
      telemetry.track(
        FrontendEventType.API_ERROR,
        { endpoint: "/api/chat", status_code: result.status },
        TelemetryLevel.ERROR
      );
      addSystemBanner(`Error: ${result.detail}`);
      return;
    }
    const data = result.data;
    updateShortLabelIfPresent(data.assistant_message?.location?.short_label);
    patchSection("network", { status: NetworkState.OK, lastError: null }, "chat_ok");
    patchSection("trigger", { status: data.trigger_status, updatedAt: Date.now() }, "chat_ok");
    if (previewCard) {
      finalizeAssistantCardAudio(previewCard, data.assistant_message, true);
    } else {
      appendMessageCard(data.assistant_message, true);
    }
    recordAppendedMessages(data.user_message, data.assistant_message);
  } catch (err) {
    if (previewCard) {
      previewCard.querySelector(".audio-pending-pill")?.remove();
    } else {
      userCard?.remove();
      input.value = text;
    }
    patchSection(
      "network",
      {
        status: navigator.onLine === false ? NetworkState.OFFLINE : NetworkState.ERROR,
        lastError: err?.message || "network_error",
      },
      "chat_error"
    );
    telemetry.track(
      FrontendEventType.API_ERROR,
      { endpoint: "/api/chat", error: err?.message || "network_error" },
      TelemetryLevel.ERROR
    );
    addSystemBanner(`Chat error: ${err.message}`);
  } finally {
    patchSection(
      "generation",
      { status: GenerationState.IDLE, phase: null, startedAt: null, reason: null },
      "chat_end"
    );
  }
}

// ---------------------------------------------------------------------------
// UI Rendering
// ---------------------------------------------------------------------------
function buildPlayButtonHtml(msg) {
  if (!msg?.audio_url) return "";
  const locTitle = msg.location?.short_label || "Current Location";
  return `<button class="play-clip-btn" aria-label="Play audio" title="Play audio" data-audio-url="${escapeHtml(msg.audio_url)}" data-title="${escapeHtml(locTitle)}" data-subtitle="${escapeHtml(msg.lens?.name || "Hear")}">${ICON_PLAY}</button>`;
}

function finalizeAssistantCardAudio(card, msg, autoPlay) {
  const footer = card?.querySelector(".msg-footer");
  if (footer) {
    footer.querySelector(".audio-pending-pill")?.remove();
    if (msg?.audio_url && !footer.querySelector(".play-clip-btn")) {
      footer.insertAdjacentHTML("beforeend", buildPlayButtonHtml(msg));
    }
  }
  if (autoPlay && msg?.role === "assistant" && msg.audio_url) {
    audio.playAudioUrl(
      msg.audio_url,
      msg.location?.short_label || "Hear",
      msg.lens?.name || "Historical Narration"
    );
  }
}

function appendMessageCard(msg, autoPlay, { audioPending = false } = {}) {
  const feed = document.getElementById("feed");
  const card = document.createElement("div");
  card.className = `msg-card ${msg.role === "user" ? "user" : "assistant"}`;

  if (msg.role === "user") {
    card.innerHTML = `<div class="msg-body">${escapeHtml(msg.text)}</div>`;
  } else {
    const locTitle = msg.location?.short_label || "Current Location";
    const lensHtml = msg.lens?.name
      ? `<span class="lens-tag">${escapeHtml(msg.lens.name)}</span>`
      : `<span class="lens-tag">Follow-up</span>`;

    let sourcesHtml = "";
    if (msg.sources && msg.sources.length > 0) {
      const links = msg.sources
        .filter((s) => typeof s.uri === "string" && /^https?:\/\//i.test(s.uri))
        .map(
          (s) =>
            `<a class="source-link" href="${escapeHtml(s.uri)}" target="_blank" rel="noopener">${escapeHtml(s.title)}</a>`
        )
        .join("");
      sourcesHtml = `<div class="sources-list">${links}</div>`;
    }

    const audioControlHtml = msg.audio_url
      ? buildPlayButtonHtml(msg)
      : audioPending
        ? `<span class="audio-pending-pill">${ICON_SPIN_SM} Generating audio…</span>`
        : "";

    card.innerHTML = `
      <div class="msg-header">
        <span class="msg-loc">${ICON_PIN}${escapeHtml(locTitle)}</span>
        ${lensHtml}
      </div>
      <div class="msg-body">${escapeHtml(msg.text)}</div>
      <div class="msg-footer">
        ${sourcesHtml}
        ${audioControlHtml}
      </div>
    `;
  }

  feed.appendChild(card);
  feed.scrollTop = feed.scrollHeight;

  if (autoPlay && msg.role === "assistant" && msg.audio_url) {
    audio.playAudioUrl(
      msg.audio_url,
      msg.location?.short_label || "Hear",
      msg.lens?.name || "Historical Narration"
    );
  }
  return card;
}

function addSystemBanner(text) {
  const feed = document.getElementById("feed");
  const div = document.createElement("div");
  div.className = "msg-card";
  div.style.borderColor = "var(--amber)";
  div.innerHTML = `<div class="msg-body" style="color: #fcd34d;">${escapeHtml(text)}</div>`;
  feed.appendChild(div);
  feed.scrollTop = feed.scrollHeight;
}

init();
