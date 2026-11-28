package app.hear.companion

import android.content.Context
import android.webkit.JavascriptInterface
import org.json.JSONObject

class WebBridge(
  private val context: Context,
  private val prefs: HearPrefs,
  private val onRequestStartWalk: () -> Unit,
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
      }
      .toString()
  }

  @JavascriptInterface
  fun syncSession(
    token: String?,
    clientId: String?,
    profileId: String?,
    autoTrigger: Boolean,
    selectedLensId: String?,
  ) {
    prefs.updateSession(
      token = token,
      clientId = clientId,
      profileId = profileId,
      autoTrigger = autoTrigger,
      selectedLensId = selectedLensId,
    )
  }

  @JavascriptInterface
  fun togglePlayPause() {
    WalkService.togglePlayPause(context)
  }

  @JavascriptInterface
  fun startWalk() {
    onRequestStartWalk()
  }

  @JavascriptInterface
  fun stopWalk() {
    WalkService.stopWalk(context)
  }

  @JavascriptInterface
  fun triggerNarration(reason: String?, lensId: String?) {
    WalkService.triggerNarration(
      context = context,
      reason = reason?.ifBlank { null } ?: "manual",
      lensId = lensId?.ifBlank { null },
    )
  }

  @JavascriptInterface
  fun playAudio(audioUrl: String?, title: String?, subtitle: String?) {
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
