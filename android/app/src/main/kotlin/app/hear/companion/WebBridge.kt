package app.hear.companion

import android.content.Context
import android.webkit.JavascriptInterface
import org.json.JSONObject

class WebBridge(
  private val context: Context,
  private val prefs: HearPrefs,
) {
  @JavascriptInterface
  fun isNative(): Boolean = true

  @JavascriptInterface
  fun getNativeConfig(): String {
    val st = WalkService.status.value
    return JSONObject()
      .apply {
        put("clientId", prefs.clientId)
        put("token", prefs.authToken)
        put("tokenSetByUser", prefs.tokenSetByUser)
        put("profileId", prefs.profileId)
        put("isWalking", st.isWalking)
        put("playbackSpeed", prefs.playbackSpeed.toDouble())
      }.toString()
  }

  @JavascriptInterface
  fun syncSession(
    token: String?,
    clientId: String?,
    profileId: String?,
    autoTrigger: Boolean,
  ) {
    prefs.updateSession(
      token = token,
      clientId = clientId,
      profileId = profileId,
      autoTrigger = autoTrigger,
    )
  }

  @JavascriptInterface
  fun togglePlayPause() {
    WalkService.togglePlayPause(context)
  }

  @JavascriptInterface
  fun seekTo(positionMs: Long) {
    WalkService.seekTo(context, positionMs)
  }

  @JavascriptInterface
  fun seekBy(deltaMs: Long) {
    WalkService.seekBy(context, deltaMs)
  }

  @JavascriptInterface
  fun restartAudio() {
    WalkService.restartAudio(context)
  }

  @JavascriptInterface
  fun playAudio(
    audioUrl: String?,
    title: String?,
    subtitle: String?,
  ) {
    val url = audioUrl?.trim().orEmpty()
    if (url.isEmpty()) return
    WalkService.playAudio(
      context = context,
      audioUrl = url,
      title = title?.ifBlank { null } ?: "Hear Narration",
      subtitle = subtitle?.ifBlank { null } ?: "Historical Companion",
    )
  }

  @JavascriptInterface
  fun stopAudio() {
    WalkService.stopAudio(context)
  }

  @JavascriptInterface
  fun setPlaybackSpeed(speed: Float) {
    WalkService.setSpeed(context, speed)
  }
}
