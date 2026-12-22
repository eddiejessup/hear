# Hear — Text Generation Architecture

This document explains, in plain language, how Hear decides *when* to speak, *what angle* to take, *how* prompts are structured for Gemini, and *how* conversation memory is maintained across a walk.

---

## 1. High-Level Flow

A walk is represented as a single continuous multi-turn Gemini conversation (`WalkSession` in `src/hear/session.py`). Each narration turn follows this pipeline:

```text
GPS trigger (or manual tap)
  │
  ▼
1. Reverse geocode (lat, lon → street / neighbourhood / full address) + cached local time & weather (Open-Meteo, fail-open)
  │
  ▼
2. Lens state machine + nearby past-topic lookup (from prior walks in SQLite)
  │
  ▼
3. Build static system instruction (base persona + optional listener profile + lens catalog + header protocol)
   + compact per-turn user prompt (location, heading, motion, nearby past topics, lens IDs)
  │
  ▼
4. Call Gemini generateContent (full walk history + Google Search grounding + thinking)
  │
  ▼
5. Parse & strip `LENS:` / `TOPIC:` headers → record clean prose & topic summary in history & SQLite → hand off to TTS
```

Only one generation turn (narration or user chat) can run at a time per session; overlapping requests are rejected immediately via an async lock.

---

## 2. When Narration Triggers

When auto-trigger is enabled and audio is neither playing nor paused mid-clip, `WalkSession.compute_trigger_status` triggers a new stop after the cooldown (`min_cooldown_seconds`) has elapsed if any of the following hold:

1. **Initial location:** First stop of the walk.
2. **Distance moved:** The user has moved at least `min_distance_meters` (default `120m`) since the last narration trigger.
3. **Max silence:** At least `max_silence_seconds` (default `200s`) have passed since the last audio ended (or last trigger), *and* the user has drifted at least `min_drift_for_silence_trigger_meters` (`15m`) so the app doesn't keep narrating while stationary indoors.

---

## 3. System Prompt & Prefix-Cache Design

`WalkSession.build_system_prompt(config)` dynamically assembles the `system_instruction` sent to Gemini from four parts:

1. **Base persona & rules** (`config.system_prompt` from `default_config.yaml` or a user profile override): tone, audience calibration, continuity/pacing rules, and spoken-audio formatting.
2. **Listener profile** (`LISTENER PROFILE`, optional, from `config.user_profile`): background context on the listener (such as home neighbourhood or interests) framed lightly so the model calibrates depth and local familiarity without forcing awkward references.
3. **Available lens catalog** (`AVAILABLE LENSES:`): every currently enabled lens (`- <id> (<name>): <prompt>`). If all lenses are disabled, it falls back to all configured lenses; if none are configured, it falls back to a built-in `general_history` lens.
4. **Header & lens selection protocol** (`LENS SELECTION:` when multiple lenses are active, or `TOPIC HEADER:` when only one is active): explains how to interpret `Candidate Lenses` vs. `Current Lens` + `Switch Candidates`, instructs the model to choose its lens *before* searching (avoiding wasted searches across all options), specifies the leading `LENS: <lens_id>` and `TOPIC: <headline>` header lines for narration turns, and tells the model to omit those headers on direct user chat replies.

**Why put the lens catalog in `system_instruction`?**
* The assembled `system_instruction` is **identical across every narration and chat turn** in a walk, maximizing Gemini's implicit prefix/KV cache hits.
* Full lens descriptions are sent **once** instead of being repeated and accumulated in conversation history on every stop—avoiding token bloat and keeping rejected lens prompts out of the model's context.
* `config.system_prompt` and `config.lenses` remain clean and independently editable in `default_config.yaml` and the settings UI.

---

## 4. The Lens State Machine (Stay vs. Switch)

Rather than picking 3 completely random lenses at every stop (which forces abrupt topic jumps and fights conversational continuity), `WalkSession.select_lens_menu` models lens choice as a **stay-or-switch state machine** derived directly from the narration messages in `self.ui_messages` (requiring no extra database columns and surviving server restarts):

* **Stop 1 (no current lens yet):**
  * Samples **3** lenses from the active pool (`Candidate Lenses: id1, id2, id3`).
* **Subsequent stops (currently in lens `L` for `streak` consecutive narration stops):**
  * If `streak < MAX_LENS_STREAK` (default `3`), the model is offered **3 total options**:
    * `Current Lens: <L> (<streak> stop/stops)` — stay on the same thread if the new spot naturally extends or contrasts it.
    * `Switch Candidates: <alt1>, <alt2>` — pivot to one of 2 fresh lenses.
  * Once `streak` reaches `MAX_LENS_STREAK` (`3` consecutive stops, roughly ~360m / 4–5 minutes of walking), `Current Lens` is dropped (provided at least one other lens is active) and the model is given up to **3 fresh `Candidate Lenses`** (or `Selected Lens` in a 2-lens pool) to start a new chapter. This prevents LLM continuation inertia from locking a whole walk onto one theme.
* **Recency cooldown (`_RECENT_LENS_COOLDOWN = 3`):**
  * Whenever sampling fresh candidates or switch candidates, the last 3 distinct chosen lens IDs are excluded first (falling back gracefully to the remaining pool if the user has only enabled a small number of lenses).
  * Lenses that were *offered* as candidates but not chosen are never penalized.
* **Edge cases handled automatically:**
  * **Interleaved chat turns:** Streak and recency tracking filter strictly to `type == "narration"` messages, so asking a follow-up question mid-walk never breaks the current chapter.
  * **Mid-walk config edits:** `Current Lens` is only offered if that lens ID is still enabled in the current config.
  * **Single enabled lens:** Skips selection entirely and emits `Selected Lens: <id>`.

---

## 5. Per-Turn Prompt Format

Each narration turn appends a compact user message (`WalkSession.build_narration_prompt`) containing only the current stop's context and lens IDs:

```text
[LOCATION TRIGGER — 120 Fleet Street, City of London]
Coordinates: 51.51410, -0.10684 (projected ~22s ahead) | Heading: E (90°) | Speed: 1.4 m/s
Coming from: Fleet Street, City of London (~31m behind)
Motion: +145m in 110s | trigger: distance (145m >= 120m)
Context: Tue 22 Dec, 10:25 | 7°C, light rain
Full address context: 120 Fleet Street, Temple, City of London, Greater London, UK

Previously covered nearby (prefer fresh topics; older ones are fine from a genuinely new angle):
- 4d ago (~140m away): Temple Bar monument and the City of London boundary

Current Lens: toponymy_lore (1 stop)
Switch Candidates: urban_ecology, commerce_capital
```

When the walker is moving steadily along a consistent heading, Hear projects a lookahead **target location** along their direction of travel (scaled by recent generation latency plus an opening-sentence buffer, and skipped during turns or stationary triggers) and presents that target as the turn's primary location with the actual **trigger location** noted as `Coming from:`. Feed cards and persisted narration messages store the target location, while `last_trigger_location` and the live GPS header remain anchored on the actual trigger coordinates (which are also recorded on `narration_completed` events for analysis). A compact `Context:` line provides local date, time, and current weather (resolved via a cached, fail-open Open-Meteo call run in parallel with reverse geocoding, falling back to UTC time if unavailable).

**Cross-session nearby topic memory:** Before each narration turn, Hear queries SQLite for the nearest recent narration `topic_summary` entries from *prior* sessions for the same owner (within a rolling lookback window and generous distance sanity cap, anchored on the turn's target coordinates). Topics already injected earlier in the active walk are excluded so adjacent stops don't repeat the same list. Including relative age and distance lets the model strongly avoid repeating recent stories while staying free to revisit older ones from a fresh angle.

On the first stop (or after hitting `MAX_LENS_STREAK`), the last two lines become a single `Candidate Lenses: id1, id2, id3` line.

---

## 6. Model Call, Grounding & Response Parsing

1. **Gemini call (`GeminiClient.generate_text` in `src/hear/gemini.py`):**
   * Sends the full append-only `gemini_contents` history plus the new user turn, `system_instruction`, optional `thinkingConfig` (`thinking_level`), and optional `google_search` tool.
   * Extracts non-thought text parts, web search queries, grounding sources (capped to 6), and token usage metadata (`prompt_tokens`, `cached_tokens`, `thought_tokens`, `tool_use_prompt_tokens`, `output_tokens`).
2. **Header parsing (`WalkSession.parse_narration_headers`):**
   * Parses and strips leading `LENS: <lens_id>` and `TOPIC: <headline>` lines before the text is sent to TTS or saved into conversation history.
   * Matches the lens against the turn's offered candidates first, then against the full active lens catalog (so the UI badge and streak state stay accurate if the model ever picks another valid lens), falling back to the first candidate (`current_lens` on stay-or-switch turns) if missing or unrecognized.
   * Persists the extracted headline into `messages.topic_summary` for future cross-session nearby lookups.
3. **History & persistence (`src/hear/db.py`):**
   * The raw user turn and the cleaned assistant prose (without `LENS:` or `TOPIC:` headers) are appended to `self.gemini_contents` without mutating earlier turns, preserving prefix-cache continuity.
   * The turn, prompt text, chosen lens, topic summary, grounding sources, latencies, and token usage events are persisted to SQLite (`hear.db`) so sessions can be seamlessly rehydrated across restarts.

---

## 7. Direct User Chat Turns

When the user sends a chat message (`WalkSession.execute_chat_turn`), Hear prefixes it with their current location (`[User current location: ...]`) and runs it through the exact same `run_gemini_turn` path—sharing the full walk conversation history and the exact same static `system_instruction`. Because `LENS SELECTION` instructs the model to omit the `LENS:` header on direct chat messages, the reply flows naturally in the same voice without disrupting either the prefix cache or the narration lens state machine.
