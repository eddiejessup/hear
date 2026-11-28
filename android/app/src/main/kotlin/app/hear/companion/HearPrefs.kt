package app.hear.companion

import android.content.Context
import android.content.SharedPreferences
import android.net.Uri
import java.util.UUID

class HearPrefs(context: Context) {
  private val prefs: SharedPreferences =
    context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

  var serverUrl: String
    get() = normalizeUrl(prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL) ?: DEFAULT_SERVER_URL)
    set(value) {
      prefs.edit().putString(KEY_SERVER_URL, normalizeUrl(value)).apply()
    }

  var authToken: String
    get() = prefs.getString(KEY_AUTH_TOKEN, "")?.trim().orEmpty()
    set(value) {
      prefs.edit().putString(KEY_AUTH_TOKEN, value.trim()).apply()
    }

  var tokenSetByUser: Boolean
    get() = prefs.getBoolean(KEY_TOKEN_SET_BY_USER, false)
    set(value) {
      prefs.edit().putBoolean(KEY_TOKEN_SET_BY_USER, value).apply()
    }

  var clientId: String
    get() {
      val existing = prefs.getString(KEY_CLIENT_ID, null)?.trim()
      if (!existing.isNullOrEmpty()) return existing
      val generated = UUID.randomUUID().toString().replace("-", "").take(12)
      prefs.edit().putString(KEY_CLIENT_ID, generated).apply()
      return generated
    }
    set(value) {
      val clean = value.trim()
      if (clean.isNotEmpty()) {
        prefs.edit().putString(KEY_CLIENT_ID, clean).apply()
      }
    }

  var profileId: String
    get() = prefs.getString(KEY_PROFILE_ID, "")?.trim().orEmpty()
    set(value) {
      prefs.edit().putString(KEY_PROFILE_ID, value.trim()).apply()
    }

  var autoTriggerEnabled: Boolean
    get() = prefs.getBoolean(KEY_AUTO_TRIGGER, false)
    set(value) {
      prefs.edit().putBoolean(KEY_AUTO_TRIGGER, value).apply()
    }

  var selectedLensId: String
    get() = prefs.getString(KEY_SELECTED_LENS_ID, "")?.trim().orEmpty()
    set(value) {
      prefs.edit().putString(KEY_SELECTED_LENS_ID, value.trim()).apply()
    }

  var playbackSpeed: Float
    get() = prefs.getFloat(KEY_PLAYBACK_SPEED, 1.0f).coerceIn(0.5f, 2.5f)
    set(value) {
      prefs.edit().putFloat(KEY_PLAYBACK_SPEED, value.coerceIn(0.5f, 2.5f)).apply()
    }

  fun updateSession(
    token: String?,
    clientId: String?,
    profileId: String?,
    autoTrigger: Boolean,
    selectedLensId: String?,
  ) {
    prefs.edit().apply {
      if (!token.isNullOrBlank()) {
        putString(KEY_AUTH_TOKEN, token.trim())
      }
      if (!clientId.isNullOrBlank()) {
        putString(KEY_CLIENT_ID, clientId.trim())
      }
      putString(KEY_PROFILE_ID, profileId.orEmpty().trim())
      putBoolean(KEY_AUTO_TRIGGER, autoTrigger)
      putString(KEY_SELECTED_LENS_ID, selectedLensId.orEmpty().trim())
      apply()
    }
  }

  fun buildHeaders(): Map<String, String> {
    val headers = mutableMapOf("x-hear-client-id" to clientId)
    val token = authToken
    if (token.isNotEmpty()) {
      headers["x-hear-token"] = token
    }
    val profile = profileId
    if (profile.isNotEmpty()) {
      headers["x-hear-profile"] = profile
    }
    return headers
  }

  companion object {
    private const val PREFS_NAME = "hear_prefs"
    private const val KEY_SERVER_URL = "server_url"
    private const val KEY_AUTH_TOKEN = "auth_token"
    private const val KEY_TOKEN_SET_BY_USER = "token_set_by_user"
    private const val KEY_CLIENT_ID = "client_id"
    private const val KEY_PROFILE_ID = "profile_id"
    private const val KEY_AUTO_TRIGGER = "auto_trigger_enabled"
    private const val KEY_SELECTED_LENS_ID = "selected_lens_id"
    private const val KEY_PLAYBACK_SPEED = "playback_speed"

    const val DEFAULT_SERVER_URL = "http://127.0.0.1:8000"

    fun normalizeUrl(raw: String): String {
      val trimmed = raw.trim().trimEnd('/')
      if (trimmed.isEmpty()) return DEFAULT_SERVER_URL
      return if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
        trimmed
      } else {
        "https://$trimmed"
      }
    }

    fun isSameOrigin(candidate: Uri?, referenceUrl: String): Boolean {
      if (candidate == null) return false
      val ref = Uri.parse(normalizeUrl(referenceUrl))
      val candScheme = candidate.scheme?.lowercase() ?: return false
      val refScheme = ref.scheme?.lowercase() ?: return false
      val candHost = candidate.host?.lowercase() ?: return false
      val refHost = ref.host?.lowercase() ?: return false
      return candScheme == refScheme &&
        candHost == refHost &&
        effectivePort(candScheme, candidate.port) == effectivePort(refScheme, ref.port)
    }

    fun isSameOrigin(candidateUrl: String?, referenceUrl: String): Boolean {
      if (candidateUrl.isNullOrBlank()) return false
      return isSameOrigin(Uri.parse(candidateUrl), referenceUrl)
    }

    private fun effectivePort(scheme: String, port: Int): Int {
      if (port != -1) return port
      return when (scheme) {
        "https" -> 443
        "http" -> 80
        else -> -1
      }
    }
  }
}
