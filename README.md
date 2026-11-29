# Hear — Free-Roam Historical Walking Companion

A personal, location-aware historical audio companion powered by **Gemini 4** (`gemini-4-hydrogen` / `gemini-4-argon` / `gemini-4-carbon` with Google Search grounding + `gemini-3.8-flash-tts`), with a mobile web UI and a thin native **Android** companion shell for locked-screen walks.

## Project Structure
```text
hear/
├── android/                 # Minimal native Kotlin Android companion app (WebView + Media3 WalkService)
│   └── app/src/main/kotlin/app/hear/companion/
│       ├── MainActivity.kt  # Full-screen WebView shell, Walk toggle & Server Settings dialog
│       ├── WalkService.kt   # Foreground Media3 MediaSessionService (locked-screen GPS, pings & audio)
│       ├── HearApiClient.kt # OkHttp client for /api/ping, /api/narrate & authorized /api/audio URLs
│       ├── HearPrefs.kt     # SharedPreferences for server URL, token, device ID, profile & speed
│       └── WebBridge.kt     # @JavascriptInterface bridge exposed to the web UI as window.HearNative
├── biome.json               # Frontend JS/CSS lint & format config
├── config.yaml              # Default hot-reloaded lenses, system prompt, model/voice & trigger rules
├── Dockerfile               # Cloud Run / container image definition
├── pyproject.toml           # Python 3.15 project config (uv, ruff, ty, pytest)
├── deploy/
│   ├── _common.sh           # Shared .env, GCP defaults & secret helpers for deploy scripts
│   ├── check.sh             # Verification runner (ruff, biome, shellcheck, actionlint, hadolint, gitleaks, deptry, ty, pytest, conditional Android lintDebug)
│   ├── deploy.sh            # Cloud Run deployment script (Gen2, Litestream-enabled)
│   ├── entrypoint.sh        # Container startup wrapper (optional Litestream restore/replicate)
│   ├── litestream.yml       # Litestream GCS replication config for hear.db
│   └── setup_ci.sh          # GCP APIs, Litestream GCS bucket, SA & GitHub Secrets provisioning
└── src/
    └── hear/
        ├── __init__.py
        ├── app.py           # FastAPI application, AppContainer DI, endpoints & CLI entry point
        ├── auth.py          # Fail-closed token authentication & .env reader
        ├── config.py        # Hot-reloading config.yaml & per-profile SQLite config override manager
        ├── db.py            # SQLite store (WAL, FTS5) for profiles, sessions, messages, events & config
        ├── debug.py         # Build, git commit, Cloud Run revision & runtime telemetry
        ├── gemini.py        # Gemini 4 generateContent (with Google Search) & TTS client
        ├── geo.py           # Haversine distance, compass bearings & Nominatim reverse geocoding
        ├── http_client.py   # Shared lazy httpx.AsyncClient ownership wrapper
        ├── logging_utils.py # structlog configuration (Cloud JSON / local CLI) & EventLogger persistence
        ├── paths.py         # Project paths & directory initialization
        ├── session.py       # WalkSession state machine, per-device playback/auto state & trigger heuristics
        ├── *_test.py        # Co-located pytest unit tests alongside each module
        ├── models/
        │   ├── __init__.py
        │   ├── api.py       # HTTP request & response models
        │   ├── common.py    # Shared HearModel base configuration
        │   ├── config.py    # Configuration models (AppConfig, GeminiConfig, TriggersConfig, LensConfig)
        │   ├── events.py    # Event source, level & backend event type enums
        │   ├── gemini.py    # Gemini API payload, usage & grounding models
        │   ├── geo.py       # Reverse geocoding context model
        │   ├── session.py   # Walk session, messages, trigger status & DebugInfo models
        │   └── *_test.py    # Model validation unit tests
        └── static/
            ├── index.html   # Mobile web UI shell
            ├── app.css      # Dark-mode mobile styles
            ├── app.js       # Main UI controller & GPS/ping loop
            ├── api.js       # Authenticated fetch wrapper & client/profile/token cookie sync
            ├── audio.js     # Audio playback, native Media3 delegation & browser MediaSession controller
            ├── drawers.js   # Simulator, profile & config drawer controllers
            ├── native.js    # Android WebView (window.HearNative) state & event bridge
            ├── state.js     # Reactive client state store & trigger-gate computation
            └── telemetry.js # Frontend event buffering, beacon flush & GPS staleness tracking
```

## Quick Start (Local + Tailscale)

### 1. Sync environment (Python 3.15)
```bash
uv sync
```

### 2. Configure `.env`
For local or private Tailscale use, you can either set a token (`HEAR_AUTH_TOKEN`) or explicitly allow unauthenticated local access (`HEAR_ALLOW_UNAUTHENTICATED="1"`):
```bash
cat << 'EOF' > .env
GEMINI_API_KEY="your-api-key-here"
HEAR_ALLOW_UNAUTHENTICATED="1"
EOF
```

### 3. Run the server
```bash
uv run hear
```

### 4. Static Analysis & Tests
```bash
./deploy/check.sh            # Runs Android lintDebug automatically when android/ changes
./deploy/check.sh --android  # Force Android lintDebug even without android/ changes
```

---

## Android Companion App (`android/`)

The Android app is a thin Kotlin shell that renders your live server UI in a `WebView` (so website/backend deploys update the app immediately without rebuilding) while running a native `MediaSessionService` foreground service (`WalkService`) for reliable locked-screen GPS, `/api/ping` auto-triggering, ExoPlayer audio playback, and Pixel Buds double-tap (`nexttrack`) controls.

### Build & Sideload (USB-C)
Requires JDK 21 and the Android SDK (`platform-tools`, `platforms/android-37.2`, `build-tools/37.0.0`).

```bash
# 1. Enable USB Debugging on your phone, connect via USB-C, and verify:
adb devices

# 2. Build and install debug APK:
cd android && ./gradlew installDebug

# 3. (Optional) Tunnel local `uv run hear` over USB-C:
adb reverse tcp:8000 tcp:8000
```

- Tap **Server** in the top bar to switch between `http://127.0.0.1:8000` (USB), your Tailscale dev URL, and your Cloud Run `https://...` URL + `HEAR_AUTH_TOKEN`.
- For uninterrupted locked-screen walks, set **Settings → Apps → Hear → App battery usage → Unrestricted** on your phone.

---

## Deploying to Google Cloud Run

The server is **fail-closed** by default: when `HEAR_ALLOW_UNAUTHENTICATED` is not set, all `/api/*` endpoints require `HEAR_AUTH_TOKEN` (via `x-hear-token` header or `SameSite=Strict` cookie).

Runtime data lives under `HEAR_DATA_DIR` (defaults to `./data` locally and `/data` in Docker). On Cloud Run, **Litestream** automatically restores and continuously replicates `${HEAR_DATA_DIR}/hear.db` to GCS (`gs://${HEAR_LITESTREAM_BUCKET}/hear.db`, defaulting to `<project>-hear-data`).

```bash
# One-time (or idempotent update): enable APIs, create Litestream GCS bucket, IAM & CI secrets
./deploy/setup_ci.sh

# Deploy directly from your machine:
./deploy/deploy.sh
```
