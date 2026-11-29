import {
  getActiveProfile,
  getAuthToken,
  getClientId,
  setActiveProfile,
  syncClientIdCookie,
  syncTokenCookie,
} from "./api.js";
import { GenerationState, GpsState, PlaybackState, patchSection } from "./state.js";

let nativeWalkActive = false;
let lastSeenNarrationAtMs = 0;
let lastSeenAudioEndedAtMs = 0;
let lastSyncedSignature = null;
let nativeWasGenerating = false;

export function isNativeAndroid() {
  try {
    return Boolean(window.HearNative?.isNative?.());
  } catch (_e) {
    return false;
  }
}

export function isNativeWalkActive() {
  return nativeWalkActive;
}

export function bootstrapNativePrefs({ state = null, speedBtn = null } = {}) {
  if (!isNativeAndroid()) return;
  try {
    const raw = window.HearNative.getNativeConfig?.();
    if (!raw) return;
    const cfg = JSON.parse(raw);
    if (cfg.clientId) {
      localStorage.setItem("hear_client_id", cfg.clientId);
      syncClientIdCookie(cfg.clientId);
    }
    if (cfg.token) {
      localStorage.setItem("hear_token", cfg.token);
      syncTokenCookie(cfg.token);
    } else if (cfg.tokenSetByUser) {
      localStorage.removeItem("hear_token");
      const secureFlag = location.protocol === "https:" ? "; Secure" : "";
      document.cookie = `hear_token=; path=/; max-age=0; SameSite=Strict${secureFlag}`;
    }
    if (cfg.profileId && !localStorage.getItem("hear_profile")) {
      setActiveProfile(cfg.profileId);
    }
    if (typeof cfg.playbackSpeed === "number" && state?.playback?.speeds) {
      const idx = state.playback.speeds.findIndex((s) => Math.abs(s - cfg.playbackSpeed) < 0.01);
      if (idx >= 0) {
        patchSection("playback", { speedIdx: idx }, "native_speed_init");
        if (speedBtn) {
          speedBtn.textContent = `${state.playback.speeds[idx]}x`;
        }
      }
    }
    nativeWalkActive = Boolean(cfg.isWalking);
  } catch (err) {
    console.warn("Failed to bootstrap native prefs:", err);
  }
}

export function syncNativeSession(state) {
  if (!isNativeAndroid()) return;
  try {
    const token = getAuthToken();
    const clientId = getClientId();
    const profileId = getActiveProfile();
    const autoTrigger = Boolean(state.device.autoTriggerEnabled);
    const sig = JSON.stringify([token, clientId, profileId, autoTrigger]);
    if (sig === lastSyncedSignature) return;
    lastSyncedSignature = sig;
    window.HearNative.syncSession?.(token, clientId, profileId, autoTrigger);
  } catch (err) {
    console.warn("Failed to sync native session:", err);
  }
}

function updateNativePlayerButton(playbackStatus, title) {
  const btn = document.getElementById("nativePlayPauseBtn");
  if (!btn) return;
  const icon = playbackStatus === PlaybackState.PLAYING ? "⏸" : "▶";
  const label = title || "Hear Narration";
  btn.textContent = `${icon} ${label}`;
}

export function installNativeEventHandler({
  state,
  onWalkStateChange = () => {},
  onResume = () => {},
  onNewNarration = () => {},
  onAudioEnded = () => {},
}) {
  if (!isNativeAndroid()) return;

  window.onHearNativeEvent = (ev) => {
    if (!ev || typeof ev !== "object") return;

    if (ev.type === "resume") {
      onResume();
      return;
    }

    if (ev.type === "status") {
      const wasWalking = nativeWalkActive;
      nativeWalkActive = Boolean(ev.isWalking);
      if (wasWalking !== nativeWalkActive) {
        onWalkStateChange(nativeWalkActive);
      }

      if (nativeWalkActive && !state.gps.simulated && ev.lat != null && ev.lon != null) {
        patchSection(
          "gps",
          {
            status: GpsState.ACTIVE,
            lastFixAt: ev.lastFixAtMs || Date.now(),
            lastError: null,
            coords: {
              lat: ev.lat,
              lon: ev.lon,
              accuracy: ev.accuracy ?? null,
              heading: ev.heading ?? null,
              speed: ev.speed ?? null,
              short_label: ev.shortLabel || state.gps.coords?.short_label,
            },
          },
          "native_gps_fix"
        );
      }

      if (typeof ev.isGenerating === "boolean") {
        const nextPhase = typeof ev.generationPhase === "string" ? ev.generationPhase : null;
        if (ev.isGenerating !== nativeWasGenerating) {
          nativeWasGenerating = ev.isGenerating;
          if (ev.isGenerating && state.generation.status === GenerationState.IDLE) {
            patchSection(
              "generation",
              {
                status: GenerationState.NARRATING,
                phase: nextPhase,
                startedAt: Date.now(),
                reason: "native",
              },
              "native_generation_start"
            );
          } else if (!ev.isGenerating && state.generation.reason === "native") {
            patchSection(
              "generation",
              { status: GenerationState.IDLE, phase: null, startedAt: null, reason: null },
              "native_generation_end"
            );
          }
        } else if (
          ev.isGenerating &&
          state.generation.reason === "native" &&
          state.generation.phase !== nextPhase
        ) {
          patchSection("generation", { phase: nextPhase }, "native_generation_phase");
        }
      }

      if (ev.playbackState) {
        const mapped =
          ev.playbackState === "playing"
            ? PlaybackState.PLAYING
            : ev.playbackState === "paused"
              ? PlaybackState.PAUSED
              : ev.playbackState === "error"
                ? PlaybackState.ERROR
                : PlaybackState.IDLE;
        const title = ev.currentTitle || state.playback.currentTitle;
        patchSection(
          "playback",
          {
            status: mapped,
            currentTitle: title,
          },
          "native_playback"
        );
        updateNativePlayerButton(mapped, title);
      }

      if (ev.lastPingAtMs) {
        patchSection("network", { lastPingAt: ev.lastPingAtMs }, "native_ping");
      }

      if (ev.lastAudioEndedAtMs && ev.lastAudioEndedAtMs > lastSeenAudioEndedAtMs) {
        lastSeenAudioEndedAtMs = ev.lastAudioEndedAtMs;
        // When Walk On is active, WalkService itself sends audio_just_ended; when playing
        // outside Walk mode, WalkService has no GPS fix so the WebView notifies the server.
        if (!nativeWalkActive) {
          onAudioEnded();
        }
      }

      if (ev.lastNarrationAtMs && ev.lastNarrationAtMs > lastSeenNarrationAtMs) {
        lastSeenNarrationAtMs = ev.lastNarrationAtMs;
        onNewNarration();
      }
    }
  };
}
