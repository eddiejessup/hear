package app.hear.companion

import androidx.core.net.toUri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

data class PingResult(
  val shortLabel: String?,
  val shouldTrigger: Boolean,
  val triggerReason: String?,
  val triggerDetail: String? = null,
  val distanceMovedMeters: Double?,
  val minDistanceMeters: Double?,
  val cooldownRemainingSeconds: Double? = null,
)

data class NarrateResult(
  val audioUrl: String?,
  val title: String,
  val subtitle: String,
  val text: String,
  val shortLabel: String?,
)

class HearApiClient(
  private val prefs: HearPrefs,
) {
  private val jsonMediaType = "application/json; charset=utf-8".toMediaType()

  private val client =
    OkHttpClient
      .Builder()
      .connectTimeout(15, TimeUnit.SECONDS)
      .readTimeout(90, TimeUnit.SECONDS)
      .writeTimeout(30, TimeUnit.SECONDS)
      .build()

  fun resolveUrl(pathOrUrl: String): String {
    if (pathOrUrl.startsWith("http://") || pathOrUrl.startsWith("https://")) {
      return pathOrUrl
    }
    val base = prefs.serverUrl.trimEnd('/')
    val path = if (pathOrUrl.startsWith("/")) pathOrUrl else "/$pathOrUrl"
    return "$base$path"
  }

  /**
   * Only allows fetching audio from our configured server's `/api/audio/` route so an external
   * intent cannot trick WalkService into sending `x-hear-token` to an arbitrary host.
   */
  fun resolveAuthorizedAudioUrl(pathOrUrl: String): String? {
    val trimmed = pathOrUrl.trim()
    if (trimmed.isEmpty() || trimmed.contains("..")) return null
    val resolved =
      if (trimmed.startsWith("/api/audio/")) {
        resolveUrl(trimmed)
      } else if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
        val uri = trimmed.toUri()
        if (!HearPrefs.isSameOrigin(uri, prefs.serverUrl)) return null
        val path = uri.path ?: return null
        if (!path.startsWith("/api/audio/")) return null
        trimmed
      } else {
        return null
      }
    return resolved
  }

  suspend fun ping(
    lat: Double,
    lon: Double,
    accuracy: Float?,
    heading: Float?,
    speed: Float?,
    isPlayingAudio: Boolean,
    isPausedAudio: Boolean,
    audioJustEnded: Boolean,
  ): Result<PingResult> = withContext(Dispatchers.IO) {
    runCatching {
      val payload =
        JSONObject().apply {
          put("lat", lat)
          put("lon", lon)
          if (accuracy != null && accuracy.isFinite() && accuracy >= 0f) {
            put("accuracy", accuracy.toDouble())
          }
          if (heading != null && heading.isFinite() && heading in 0f..360f) {
            put("heading", heading.toDouble())
          }
          if (speed != null && speed.isFinite() && speed >= 0f) {
            put("speed", speed.toDouble())
          }
          put("auto_trigger_enabled", prefs.autoTriggerEnabled)
          put("is_playing_audio", isPlayingAudio)
          put("is_paused_audio", isPausedAudio)
          put("audio_just_ended", audioJustEnded)
        }

      val request = buildPost("/api/ping", payload)
      client.newCall(request).execute().use { response ->
        val bodyStr = response.body.string()
        if (!response.isSuccessful) {
          throw IOException("Ping HTTP ${response.code}: ${extractError(bodyStr)}")
        }
        val root = JSONObject(bodyStr)
        val location = root.optJSONObject("location")
        val trigger = root.optJSONObject("trigger_status")
        val cause = trigger?.optJSONObject("trigger_cause")
        PingResult(
          shortLabel = location?.optString("short_label")?.takeIf { it.isNotBlank() },
          shouldTrigger = trigger?.optBoolean("should_trigger", false) ?: false,
          triggerReason = cause?.optString("reason")?.takeIf { it.isNotBlank() },
          triggerDetail = cause?.optString("detail")?.takeIf { it.isNotBlank() },
          distanceMovedMeters = trigger?.optDoubleOrNull("distance_moved_m"),
          minDistanceMeters = trigger?.optDoubleOrNull("min_distance_m"),
          cooldownRemainingSeconds = trigger?.optDoubleOrNull("cooldown_remaining_s"),
        )
      }
    }
  }

  suspend fun narrate(
    lat: Double?,
    lon: Double?,
    heading: Float?,
    reason: String,
    reasonDetail: String? = null,
    onPhase: (phase: String, shortLabel: String?) -> Unit = { _, _ -> },
  ): Result<NarrateResult> = withContext(Dispatchers.IO) {
    runCatching {
      val payload =
        JSONObject().apply {
          if (lat != null) put("lat", lat)
          if (lon != null) put("lon", lon)
          if (heading != null && heading.isFinite() && heading in 0f..360f) {
            put("heading", heading.toDouble())
          }
          put("reason", reason)
          if (!reasonDetail.isNullOrBlank()) {
            put("reason_detail", reasonDetail)
          }
        }

      val request =
        buildPost(
          path = "/api/narrate",
          payload = payload,
          accept = "text/event-stream, application/json",
        )
      client.newCall(request).execute().use { response ->
        if (!response.isSuccessful) {
          val bodyStr = response.body.string()
          throw IOException("Narrate HTTP ${response.code}: ${extractError(bodyStr)}")
        }
        val contentType = response.header("Content-Type").orEmpty()
        if (contentType.contains("text/event-stream", ignoreCase = true)) {
          readNarrateEventStream(response.body.source(), onPhase)
        } else {
          parseNarrateResult(JSONObject(response.body.string()))
        }
      }
    }
  }

  private fun readNarrateEventStream(
    source: okio.BufferedSource,
    onPhase: (phase: String, shortLabel: String?) -> Unit,
  ): NarrateResult {
    val dataLines = mutableListOf<String>()
    var finalResult: NarrateResult? = null

    fun flushEvent() {
      if (dataLines.isEmpty()) return
      val raw = dataLines.joinToString("\n")
      dataLines.clear()
      val ev = JSONObject(raw)
      val phase = ev.optString("phase")
      when (phase) {
        "done" -> finalResult = parseNarrateResult(ev)
        "error" -> {
          val detail = ev.optString("detail").takeIf { it.isNotBlank() } ?: "Generation failed"
          throw IOException("Narrate error: $detail")
        }
        else -> {
          if (phase.isNotBlank()) {
            val shortLabel =
              ev.optString("short_label").takeIf { it.isNotBlank() }
                ?: ev
                  .optJSONObject("message")
                  ?.optJSONObject("location")
                  ?.optString("short_label")
                  ?.takeIf { it.isNotBlank() }
            onPhase(phase, shortLabel)
          }
        }
      }
    }

    while (true) {
      val line = source.readUtf8Line() ?: break
      if (line.isEmpty()) {
        flushEvent()
      } else if (line.startsWith("data:")) {
        dataLines.add(line.substring(5).trimStart())
      }
    }
    flushEvent()
    return finalResult ?: throw IOException("Narrate stream ended before completion")
  }

  private fun parseNarrateResult(root: JSONObject): NarrateResult {
    val msg = root.getJSONObject("message")
    val loc = msg.optJSONObject("location")
    val lens = msg.optJSONObject("lens")
    val shortLabel = loc?.optString("short_label")?.takeIf { it.isNotBlank() }
    val lensName = lens?.optString("name")?.takeIf { it.isNotBlank() }
    return NarrateResult(
      audioUrl = msg.optString("audio_url").takeIf { it.isNotBlank() && it != "null" },
      title = shortLabel ?: "Hear Narration",
      subtitle = lensName ?: "Historical Companion",
      text = msg.optString("text", ""),
      shortLabel = shortLabel,
    )
  }

  private fun buildPost(
    path: String,
    payload: JSONObject,
    accept: String? = null,
  ): Request {
    val builder =
      Request
        .Builder()
        .url(resolveUrl(path))
        .post(payload.toString().toRequestBody(jsonMediaType))
    if (accept != null) {
      builder.header("Accept", accept)
    }
    for ((k, v) in prefs.buildHeaders()) {
      builder.header(k, v)
    }
    return builder.build()
  }

  private fun extractError(body: String): String {
    if (body.isBlank()) return "empty response"
    return try {
      JSONObject(body).optString("detail").takeIf { it.isNotBlank() } ?: body.take(160)
    } catch (_: Exception) {
      body.take(160)
    }
  }

  private fun JSONObject.optDoubleOrNull(key: String): Double? {
    if (!has(key) || isNull(key)) return null
    val value = optDouble(key, Double.NaN)
    return if (value.isFinite()) value else null
  }
}
