import { isNativeAndroid } from "./native.js";
import { PlaybackState, patchSection } from "./state.js";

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
      patchSection("playback", { status: PlaybackState.IDLE }, "audio_ended");
      onAudioEnded();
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
  }

  let nativePlayPauseWired = false;

  function ensureNativePlayerControls(title) {
    mainAudio.style.display = "none";
    const btn = document.getElementById("nativePlayPauseBtn");
    if (!btn) return;
    btn.style.display = "block";
    if (!nativePlayPauseWired) {
      nativePlayPauseWired = true;
      btn.addEventListener("click", () => {
        window.HearNative.togglePlayPause?.();
      });
    }
    btn.textContent = `⏸ ${title || "Historical Narration"}`;
  }

  function playAudioUrl(url, title, subtitle) {
    const reqId = ++playRequestId;
    const rate = state.playback.speeds[state.playback.speedIdx];
    if (isNativeAndroid()) {
      ensureNativePlayerControls(title);
      audioBar.classList.add("visible");
      window.HearNative.setPlaybackSpeed?.(rate);
      window.HearNative.playAudio?.(
        url,
        title || "Historical Narration",
        subtitle || "Hear Walking Companion"
      );
      patchSection(
        "playback",
        { currentTitle: title || "Historical Narration", lastError: null },
        "audio_load"
      );
      return;
    }
    audioBar.classList.add("visible");
    mainAudio.defaultPlaybackRate = rate;
    mainAudio.src = url;
    mainAudio.playbackRate = rate;
    patchSection(
      "playback",
      { currentTitle: title || "Historical Narration", lastError: null },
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
    // Double-tap on Pixel Buds ("nexttrack") triggers "Tell me about here"!
    navigator.mediaSession.setActionHandler("nexttrack", () => {
      onMediaSessionAction("nexttrack");
      onNextTrack("earbud_nexttrack");
    });
    navigator.mediaSession.setActionHandler("previoustrack", () => {
      onMediaSessionAction("previoustrack");
      if (mainAudio.src) {
        mainAudio.currentTime = 0;
        mainAudio.play().catch((e) => {
          if (e?.name === "AbortError") return;
          console.warn("MediaSession replay failed:", e);
        });
      }
    });
  }

  function stopAndReset() {
    playRequestId += 1;
    if (isNativeAndroid()) {
      window.HearNative.stopAudio?.();
    }
    mainAudio.pause();
    mainAudio.removeAttribute("src");
    mainAudio.load();
    audioBar.classList.remove("visible");
    patchSection(
      "playback",
      { status: PlaybackState.IDLE, currentTitle: null, lastError: null },
      "audio_reset"
    );
  }

  return {
    setupAudioEvents,
    setupMediaSession,
    playAudioUrl,
    cycleSpeed,
    stopAndReset,
  };
}
