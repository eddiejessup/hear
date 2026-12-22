package app.hear.companion

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.GeolocationPermissions
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.core.net.toUri
import org.json.JSONObject

class MainActivity : ComponentActivity() {
  private lateinit var prefs: HearPrefs
  private var webView: WebView? = null
  private var pendingStartWalkAfterPermission = false
  private var pendingReloadAfterLocalNetPermission = false

  private val permissionLauncher =
    registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { results ->
      val fineGranted =
        ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) ==
          PackageManager.PERMISSION_GRANTED
      if (fineGranted && pendingStartWalkAfterPermission) {
        pendingStartWalkAfterPermission = false
        WalkService.startWalk(this)
      }
      if (
        pendingReloadAfterLocalNetPermission &&
        results[Manifest.permission.ACCESS_LOCAL_NETWORK] == true
      ) {
        pendingReloadAfterLocalNetPermission = false
        webView?.loadUrl(prefs.serverUrl)
      }
    }

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    prefs = HearPrefs(this)

    onBackPressedDispatcher.addCallback(
      this,
      object : OnBackPressedCallback(true) {
        override fun handleOnBackPressed() {
          val wv = webView
          if (wv != null && wv.canGoBack()) {
            wv.goBack()
          } else {
            finish()
          }
        }
      },
    )

    setContent {
      MaterialTheme(colorScheme = darkColorScheme()) {
        HearAppShell()
      }
    }
    ensureLocalNetworkPermissionIfNeeded(prefs.serverUrl)
  }

  override fun onResume() {
    super.onResume()
    dispatchNativeEvent(JSONObject().put("type", "resume"))
  }

  override fun onDestroy() {
    webView?.destroy()
    webView = null
    super.onDestroy()
  }

  private fun requestPermissionsAndStartWalk() {
    val missing = mutableListOf<String>()
    if (
      ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) !=
      PackageManager.PERMISSION_GRANTED
    ) {
      missing.add(Manifest.permission.ACCESS_FINE_LOCATION)
      missing.add(Manifest.permission.ACCESS_COARSE_LOCATION)
    }
    if (
      Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
      ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
      PackageManager.PERMISSION_GRANTED
    ) {
      missing.add(Manifest.permission.POST_NOTIFICATIONS)
    }

    if (missing.isEmpty()) {
      WalkService.startWalk(this)
    } else {
      pendingStartWalkAfterPermission = true
      permissionLauncher.launch(missing.toTypedArray())
    }
  }

  private fun ensureLocalNetworkPermissionIfNeeded(serverUrl: String) {
    if (Build.VERSION.SDK_INT < 37) return
    val host =
      HearPrefs
        .normalizeUrl(serverUrl)
        .toUri()
        .host
        ?.lowercase()
        .orEmpty()
    if (!isLocalNetworkHost(host)) return
    if (
      ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_LOCAL_NETWORK) ==
      PackageManager.PERMISSION_GRANTED
    ) {
      return
    }
    pendingReloadAfterLocalNetPermission = true
    permissionLauncher.launch(arrayOf(Manifest.permission.ACCESS_LOCAL_NETWORK))
  }

  private fun isLocalNetworkHost(host: String): Boolean {
    if (host.isEmpty() || host == "localhost" || host == "127.0.0.1" || host == "::1") {
      return false
    }
    if (!host.contains('.') || host.endsWith(".local") || host.endsWith(".ts.net")) {
      return true
    }
    val parts = host.split('.')
    if (parts.size != 4) return false
    val octets = parts.map { it.toIntOrNull() ?: return false }
    val (a, b) = octets[0] to octets[1]
    return a == 10 ||
      (a == 172 && b in 16..31) ||
      (a == 192 && b == 168) ||
      (a == 100 && b in 64..127)
  }

  private fun dispatchNativeEvent(payload: JSONObject) {
    val wv = webView ?: return
    val js = "window.onHearNativeEvent && window.onHearNativeEvent($payload);"
    wv.post { wv.evaluateJavascript(js, null) }
  }

  private fun buildStatusPayload(status: WalkStatus): JSONObject = JSONObject().apply {
    put("type", "status")
    put("isWalking", status.isWalking)
    put("isGenerating", status.isGenerating)
    put("generationPhase", status.generationPhase ?: JSONObject.NULL)
    put("playbackState", status.playbackState)
    put("currentTitle", status.currentTitle ?: JSONObject.NULL)
    put("positionMs", status.positionMs)
    put("durationMs", status.durationMs)
    put("shortLabel", status.shortLabel ?: JSONObject.NULL)
    put("lat", status.lat ?: JSONObject.NULL)
    put("lon", status.lon ?: JSONObject.NULL)
    put("accuracy", status.accuracy?.toDouble() ?: JSONObject.NULL)
    put("heading", status.heading?.toDouble() ?: JSONObject.NULL)
    put("speed", status.speed?.toDouble() ?: JSONObject.NULL)
    put("lastFixAtMs", status.lastFixAtMs ?: JSONObject.NULL)
    put("lastPingAtMs", status.lastPingAtMs ?: JSONObject.NULL)
    put("lastNarrationAtMs", status.lastNarrationAtMs)
    put("lastAudioEndedAtMs", status.lastAudioEndedAtMs)
    put("lastError", status.lastError ?: JSONObject.NULL)
  }

  @SuppressLint("SetJavaScriptEnabled")
  private fun createConfiguredWebView(initialUrl: String): WebView {
    val wv =
      WebView(this).apply {
        layoutParams =
          ViewGroup.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.MATCH_PARENT,
          )
      }
    CookieManager.getInstance().setAcceptCookie(true)
    CookieManager.getInstance().setAcceptThirdPartyCookies(wv, true)

    wv.settings.apply {
      javaScriptEnabled = true
      domStorageEnabled = true
      mediaPlaybackRequiresUserGesture = false
      cacheMode = WebSettings.LOAD_DEFAULT
      setGeolocationEnabled(true)
    }

    wv.webViewClient =
      object : WebViewClient() {
        override fun shouldOverrideUrlLoading(
          view: WebView?,
          request: WebResourceRequest?,
        ): Boolean {
          val url = request?.url ?: return false
          if (HearPrefs.isSameOrigin(url, prefs.serverUrl)) {
            return false
          }
          // Open external links (e.g., grounding sources) in the system browser so they
          // never run in a WebView with window.HearNative attached.
          try {
            startActivity(Intent(Intent.ACTION_VIEW, url))
          } catch (_: ActivityNotFoundException) {
            // No external handler installed for this URI scheme.
          }
          return true
        }

        override fun onPageFinished(
          view: WebView?,
          url: String?,
        ) {
          super.onPageFinished(view, url)
          if (HearPrefs.isSameOrigin(url, prefs.serverUrl)) {
            dispatchNativeEvent(buildStatusPayload(WalkService.status.value))
          }
        }
      }

    wv.webChromeClient =
      object : WebChromeClient() {
        override fun onGeolocationPermissionsShowPrompt(
          origin: String?,
          callback: GeolocationPermissions.Callback?,
        ) {
          val allowed = HearPrefs.isSameOrigin(origin, prefs.serverUrl)
          callback?.invoke(origin, allowed, false)
        }
      }

    wv.addJavascriptInterface(
      WebBridge(
        context = this,
        prefs = prefs,
      ),
      "HearNative",
    )

    wv.loadUrl(initialUrl)
    webView = wv
    return wv
  }

  @Composable
  private fun HearAppShell() {
    val status by WalkService.status.collectAsState()
    var showSettings by remember { mutableStateOf(false) }
    var activeUrl by remember { mutableStateOf(prefs.serverUrl) }

    // Push live native WalkService updates into the WebView when foregrounded.
    LaunchedEffect(status) {
      dispatchNativeEvent(buildStatusPayload(status))
    }

    Surface(modifier = Modifier.fillMaxSize(), color = Color(0xFF0B1120)) {
      Column(
        modifier =
          Modifier
            .fillMaxSize()
            .statusBarsPadding()
            .navigationBarsPadding()
            .imePadding(),
      ) {
        // Minimal native top bar for background Walk Service & Server Settings
        Row(
          modifier =
            Modifier
              .fillMaxWidth()
              .background(Color(0xFF0F172A))
              .padding(horizontal = 10.dp, vertical = 6.dp),
          verticalAlignment = Alignment.CenterVertically,
          horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
          Button(
            onClick = {
              if (status.isWalking) {
                WalkService.stopWalk(this@MainActivity)
              } else {
                requestPermissionsAndStartWalk()
              }
            },
            contentPadding = PaddingValues(horizontal = 12.dp, vertical = 4.dp),
            modifier = Modifier.height(32.dp),
            colors =
              ButtonDefaults.buttonColors(
                containerColor = if (status.isWalking) Color(0xFF15803D) else Color(0xFF334155),
                contentColor = Color.White,
              ),
          ) {
            Text(
              text = if (status.isWalking) "● Walk On" else "Start Walk",
              fontSize = 12.sp,
            )
          }

          Spacer(modifier = Modifier.weight(1f))

          OutlinedButton(
            onClick = { webView?.reload() },
            contentPadding = PaddingValues(horizontal = 8.dp, vertical = 2.dp),
            modifier = Modifier.height(30.dp),
          ) {
            Text("↻", fontSize = 13.sp, color = Color(0xFFCBD5E1))
          }

          OutlinedButton(
            onClick = { showSettings = true },
            contentPadding = PaddingValues(horizontal = 10.dp, vertical = 2.dp),
            modifier = Modifier.height(30.dp),
          ) {
            Text("Server", fontSize = 12.sp, color = Color(0xFFCBD5E1))
          }
        }

        AndroidView(
          factory = { createConfiguredWebView(activeUrl) },
          modifier = Modifier.fillMaxWidth().weight(1f),
        )
      }

      if (showSettings) {
        ServerSettingsDialog(
          initialUrl = prefs.serverUrl,
          initialToken = prefs.authToken,
          onDismiss = { showSettings = false },
          onSave = { newUrl, newToken ->
            prefs.serverUrl = newUrl
            prefs.authToken = newToken
            prefs.tokenSetByUser = true
            activeUrl = prefs.serverUrl
            showSettings = false
            ensureLocalNetworkPermissionIfNeeded(activeUrl)
            webView?.loadUrl(activeUrl)
          },
        )
      }
    }
  }
}

@Composable
private fun ServerSettingsDialog(
  initialUrl: String,
  initialToken: String,
  onDismiss: () -> Unit,
  onSave: (String, String) -> Unit,
) {
  var urlText by remember { mutableStateOf(initialUrl) }
  var tokenText by remember { mutableStateOf(initialToken) }

  AlertDialog(
    onDismissRequest = onDismiss,
    title = { Text("Hear Server Settings") },
    text = {
      Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
        OutlinedTextField(
          value = urlText,
          onValueChange = { urlText = it },
          label = { Text("Server URL") },
          placeholder = { Text("https://... or http://127.0.0.1:8000") },
          singleLine = true,
          modifier = Modifier.fillMaxWidth(),
        )
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
          TextButton(onClick = { urlText = HearPrefs.DEFAULT_SERVER_URL }) {
            Text("USB (127.0.0.1:8000)", fontSize = 12.sp)
          }
        }
        OutlinedTextField(
          value = tokenText,
          onValueChange = { tokenText = it },
          label = { Text("Access Token (optional)") },
          placeholder = { Text("HEAR_AUTH_TOKEN") },
          singleLine = true,
          modifier = Modifier.fillMaxWidth(),
        )
        Spacer(modifier = Modifier.height(2.dp))
        Text(
          text = "Tip: For USB dev, run `adb reverse tcp:8000 tcp:8000` on your Mac.",
          fontSize = 12.sp,
          color = Color(0xFF94A3B8),
        )
      }
    },
    confirmButton = {
      Button(onClick = { onSave(urlText, tokenText) }) {
        Text("Save & Reload")
      }
    },
    dismissButton = {
      TextButton(onClick = onDismiss) {
        Text("Cancel")
      }
    },
  )
}
