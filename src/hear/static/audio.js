import { isNativeAndroid } from "./native.js";
import { PlaybackState, patchSection } from "./state.js";

const SEEK_STEP_MS = 10_000;
const ICON_PLAY_LG = `<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="7,5 19,12 7,19" /></svg>`;
const ICON_PAUSE_LG = `<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="5" width="4.2" height="14" rx="1" /><rect x="13.8" y="5" width="4.2" height="14" rx="1" /></svg>`;

function formatTimeMs(ms) {
  const totalSec = Math.max(0, Math.floor((ms || 0) / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

export function createAudioController({
  mainAudio,
  audioBar,
  speedBtn,
  state,
  onAudioEnded,
  onNextTrack,
  onMediaSessionAction = () => {},
}) {
  let playRequestId = 0;
  let isScrubbing = false;
  let lastPlayIconState = null;

  function syncWebPosition(tag = "audio_time") {
    if (isNativeAndroid()) return;
    const durationMs =
      Number.isFinite(mainAudio.duration) && mainAudio.duration > 0
        ? Math.round(mainAudio.duration * 1000)
        : 0;
    const positionMs =
      Number.isFinite(mainAudio.currentTime) && mainAudio.currentTime >= 0
        ? Math.round(mainAudio.currentTime * 1000)
        : 0;
    patchSection("playback", { positionMs, durationMs }, tag);
  }

  function syncPlayerUI() {
    const pb = state.playback;
    const shouldShow =
      pb.status === PlaybackState.PLAYING ||
      pb.status === PlaybackState.PAUSED ||
      Boolean(pb.currentTitle);
    audioBar.classList.toggle("visible", shouldShow);
    if (!shouldShow) return;

    const titleEl = document.getElementById("playerTitle");
    if (titleEl) {
      const nextTitle = pb.currentTitle || "Hear Narration";
      if (titleEl.textContent !== nextTitle) titleEl.textContent = nextTitle;
    }

    const scrubber = document.getElementById("audioScrubber");
    const timeEl = document.getElementById("playerTime");
    const durMs = Math.max(0, pb.durationMs || 0);
    const posMs =
      isScrubbing && scrubber ? Number(scrubber.value) : Math.max(0, pb.positionMs || 0);

    if (scrubber) {
      const maxVal = durMs > 0 ? durMs : 1000;
      if (Number(scrubber.max) !== maxVal) scrubber.max = String(maxVal);
      scrubber.disabled = durMs <= 0;
      if (!isScrubbing) {
        scrubber.value = String(Math.min(posMs, maxVal));
      }
    }
    if (timeEl) {
      const label = `${formatTimeMs(posMs)} / ${durMs > 0 ? formatTimeMs(durMs) : "--:--"}`;
      if (timeEl.textContent !== label) timeEl.textContent = label;
    }

    const playPauseBtn = document.getElementById("playPauseBtn");
    const isPlaying = pb.status === PlaybackState.PLAYING;
    if (playPauseBtn && lastPlayIconState !== isPlaying) {
      lastPlayIconState = isPlaying;
      playPauseBtn.innerHTML = isPlaying ? ICON_PAUSE_LG : ICON_PLAY_LG;
      playPauseBtn.setAttribute("aria-label", isPlaying ? "Pause" : "Play");
      playPauseBtn.title = isPlaying ? "Pause" : "Play";
    }
  }

  function togglePlayPause() {
    if (isNativeAndroid()) {
      window.HearNative.togglePlayPause?.();
      return;
    }
    if (!mainAudio.src) return;
    if (!mainAudio.paused && !mainAudio.ended) {
      mainAudio.pause();
    } else {
      if (mainAudio.ended) {
        mainAudio.currentTime = 0;
      }
      mainAudio.play().catch((e) => {
        if (e?.name === "AbortError") return;
        console.warn("Audio play failed:", e);
      });
    }
  }

  function seekToMs(targetMs) {
    const clamped = Math.max(0, Math.round(targetMs));
    if (isNativeAndroid()) {
      patchSection("playback", { positionMs: clamped }, "audio_seek");
      window.HearNative.seekTo?.(clamped);
      return;
    }
    if (!mainAudio.src) return;
    const durS = Number.isFinite(mainAudio.duration) ? mainAudio.duration : 0;
    const nextSec = durS > 0 ? Math.min(clamped / 1000, durS) : clamped / 1000;
    mainAudio.currentTime = nextSec;
    syncWebPosition("audio_seek");
  }

  function seekByMs(deltaMs) {
    if (isNativeAndroid()) {
      const durMs = Math.max(0, state.playback.durationMs || 0);
      const raw = (state.playback.positionMs || 0) + deltaMs;
      const clamped = durMs > 0 ? Math.max(0, Math.min(raw, durMs)) : Math.max(0, raw);
      patchSection("playback", { positionMs: clamped }, "audio_seek");
      window.HearNative.seekBy?.(deltaMs);
      return;
    }
    if (!mainAudio.src) return;
    const durS = Number.isFinite(mainAudio.duration) ? mainAudio.duration : 0;
    const rawSec = mainAudio.currentTime + deltaMs / 1000;
    mainAudio.currentTime = durS > 0 ? Math.max(0, Math.min(rawSec, durS)) : Math.max(0, rawSec);
    syncWebPosition("audio_seek");
  }

  function restart() {
    if (isNativeAndroid()) {
      patchSection("playback", { positionMs: 0 }, "audio_restart");
      window.HearNative.restartAudio?.();
      return;
    }
    if (!mainAudio.src) return;
    mainAudio.currentTime = 0;
    syncWebPosition("audio_restart");
    mainAudio.play().catch((e) => {
      if (e?.name === "AbortError") return;
      console.warn("Audio restart failed:", e);
    });
  }

  function setupAudioEvents() {
    mainAudio.addEventListener("play", () => {
      patchSection("playback", { status: PlaybackState.PLAYING, lastError: null }, "audio_play");
    });
    mainAudio.addEventListener("pause", () => {
      if (mainAudio.ended) return;
      patchSection(
        "playback",
        { status: mainAudio.currentTime > 0 ? PlaybackState.PAUSED : PlaybackState.IDLE },
        "audio_pause"
      );
    });
    mainAudio.addEventListener("ended", () => {
      syncWebPosition("audio_time");
      patchSection("playback", { status: PlaybackState.IDLE }, "audio_ended");
      onAudioEnded();
    });
    mainAudio.addEventListener("loadedmetadata", () => syncWebPosition("audio_meta"));
    mainAudio.addEventListener("durationchange", () => syncWebPosition("audio_meta"));
    mainAudio.addEventListener("timeupdate", () => {
      if (!isScrubbing) syncWebPosition("audio_time");
    });
    mainAudio.addEventListener("error", () => {
      const code = mainAudio.error?.code;
      patchSection(
        "playback",
        {
          status: PlaybackState.ERROR,
          lastError: code ? `media_error_${code}` : "media_error",
        },
        "audio_error"
      );
    });

    document.getElementById("playPauseBtn")?.addEventListener("click", togglePlayPause);
    document.getElementById("restartAudioBtn")?.addEventListener("click", restart);
    document
      .getElementById("seekBackBtn")
      ?.addEventListener("click", () => seekByMs(-SEEK_STEP_MS));
    document
      .getElementById("seekForwardBtn")
      ?.addEventListener("click", () => seekByMs(SEEK_STEP_MS));

    const scrubber = document.getElementById("audioScrubber");
    if (scrubber) {
      scrubber.addEventListener("input", () => {
        isScrubbing = true;
        syncPlayerUI();
      });
      scrubber.addEventListener("change", () => {
        const targetMs = Number(scrubber.value);
        isScrubbing = false;
        if (Number.isFinite(targetMs)) {
          seekToMs(targetMs);
        }
      });
    }
  }

  function playAudioUrl(url, title, subtitle) {
    const reqId = ++playRequestId;
    const rate = state.playback.speeds[state.playback.speedIdx];
    if (isNativeAndroid()) {
      window.HearNative.setPlaybackSpeed?.(rate);
      window.HearNative.playAudio?.(
        url,
        title || "Historical Narration",
        subtitle || "Hear Walking Companion"
      );
      patchSection(
        "playback",
        {
          currentTitle: title || "Historical Narration",
          positionMs: 0,
          durationMs: 0,
          lastError: null,
        },
        "audio_load"
      );
      return;
    }
    mainAudio.defaultPlaybackRate = rate;
    mainAudio.src = url;
    mainAudio.playbackRate = rate;
    patchSection(
      "playback",
      {
        currentTitle: title || "Historical Narration",
        positionMs: 0,
        durationMs: 0,
        lastError: null,
      },
      "audio_load"
    );
    mainAudio.play().catch((e) => {
      if (reqId !== playRequestId || e?.name === "AbortError") return;
      console.warn("Audio play blocked until user gesture:", e);
      patchSection(
        "playback",
        { status: PlaybackState.PAUSED, lastError: e?.name || "autoplay_blocked" },
        "audio_autoplay_blocked"
      );
    });

    if ("mediaSession" in navigator) {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: title || "Historical Narration",
        artist: subtitle || "Hear Walking Companion",
        album: "Hear",
      });
    }
  }

  function cycleSpeed() {
    const nextIdx = (state.playback.speedIdx + 1) % state.playback.speeds.length;
    const rate = state.playback.speeds[nextIdx];
    mainAudio.defaultPlaybackRate = rate;
    mainAudio.playbackRate = rate;
    if (isNativeAndroid()) {
      window.HearNative.setPlaybackSpeed?.(rate);
    }
    speedBtn.textContent = `${rate}x`;
    patchSection("playback", { speedIdx: nextIdx }, "audio_speed");
  }

  function setupMediaSession() {
    if (!("mediaSession" in navigator)) return;
    navigator.mediaSession.setActionHandler("play", () => {
      onMediaSessionAction("play");
      if (!mainAudio.src) return;
      mainAudio.play().catch((e) => {
        if (e?.name === "AbortError") return;
        console.warn("MediaSession play failed:", e);
      });
    });
    navigator.mediaSession.setActionHandler("pause", () => {
      onMediaSessionAction("pause");
      mainAudio.pause();
    });
    navigator.mediaSession.setActionHandler("seekbackward", (details) => {
      onMediaSessionAction("seekbackward");
      const offsetMs = (details?.seekOffset || 10) * 1000;
      seekByMs(-offsetMs);
    });
    navigator.mediaSession.setActionHandler("seekforward", (details) => {
      onMediaSessionAction("seekforward");
      const offsetMs = (details?.seekOffset || 10) * 1000;
      seekByMs(offsetMs);
    });
    // Double-tap on Pixel Buds ("nexttrack") triggers "Tell me about here"!
    navigator.mediaSession.setActionHandler("nexttrack", () => {
      onMediaSessionAction("nexttrack");
      onNextTrack("earbud_nexttrack");
    });
    navigator.mediaSession.setActionHandler("previoustrack", () => {
      onMediaSessionAction("previoustrack");
      restart();
    });
  }

  function stopAndReset() {
    playRequestId += 1;
    isScrubbing = false;
    if (isNativeAndroid()) {
      window.HearNative.stopAudio?.();
    }
    mainAudio.pause();
    mainAudio.removeAttribute("src");
    mainAudio.load();
    audioBar.classList.remove("visible");
    patchSection(
      "playback",
      {
        status: PlaybackState.IDLE,
        currentTitle: null,
        positionMs: 0,
        durationMs: 0,
        lastError: null,
      },
      "audio_reset"
    );
  }

  return {
    setupAudioEvents,
    setupMediaSession,
    playAudioUrl,
    cycleSpeed,
    stopAndReset,
    syncPlayerUI,
  };
}
