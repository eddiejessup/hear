package app.hear.companion

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.location.Location
import android.os.Build
import android.os.Looper
import android.util.Log
import android.view.KeyEvent
import androidx.annotation.OptIn
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.ForwardingPlayer
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.DefaultHttpDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.session.CommandButton
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaSessionService
import androidx.media3.session.MediaStyleNotificationHelper
import com.google.android.gms.location.FusedLocationProviderClient
import com.google.android.gms.location.LocationCallback
import com.google.android.gms.location.LocationRequest
import com.google.android.gms.location.LocationResult
import com.google.android.gms.location.LocationServices
import com.google.android.gms.location.Priority
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.UUID
import kotlin.math.ceil

data class WalkStatus(
  val isWalking: Boolean = false,
  val isGenerating: Boolean = false,
  val generationPhase: String? = null,
  val playbackState: String = "idle",
  val currentTitle: String? = null,
  val shortLabel: String? = null,
  val lat: Double? = null,
  val lon: Double? = null,
  val accuracy: Float? = null,
  val heading: Float? = null,
  val speed: Float? = null,
  val lastFixAtMs: Long? = null,
  val lastPingAtMs: Long? = null,
  val distanceMovedMeters: Double? = null,
  val minDistanceMeters: Double? = null,
  val lastError: String? = null,
  val lastNarrationAtMs: Long = 0L,
  val lastAudioEndedAtMs: Long = 0L,
  val playbackSpeed: Float = 1.0f,
  val positionMs: Long = 0L,
  val durationMs: Long = 0L,
)

@OptIn(UnstableApi::class)
class WalkService : MediaSessionService() {
  private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)

  private lateinit var prefs: HearPrefs
  private lateinit var api: HearApiClient
  private lateinit var fusedLocationClient: FusedLocationProviderClient
  private lateinit var exoPlayer: ExoPlayer
  private var mediaSession: MediaSession? = null

  private var pingLoopJob: Job? = null
  private var cooldownWakeupJob: Job? = null
  private var positionPollJob: Job? = null
  private var pingInFlight = false
  private var narrationInFlight = false
  private var locationCallbackRegistered = false
  private var lastLocation: Location? = null
  private var lastPingSnapshot: PingSnapshot? = null

  private data class PingSnapshot(
    val lat: Double,
    val lon: Double,
    val isPlayingAudio: Boolean,
    val isPausedAudio: Boolean,
    val autoTriggerEnabled: Boolean,
  )

  private val locationCallback =
    object : LocationCallback() {
      override fun onLocationResult(result: LocationResult) {
        val loc = result.lastLocation ?: return
        onNewLocation(loc)
      }
    }

  override fun onCreate() {
    super.onCreate()
    prefs = HearPrefs(this)
    api = HearApiClient(prefs)
    fusedLocationClient = LocationServices.getFusedLocationProviderClient(this)
    createNotificationChannel()

    val audioAttributes =
      AudioAttributes
        .Builder()
        .setUsage(C.USAGE_MEDIA)
        .setContentType(C.AUDIO_CONTENT_TYPE_SPEECH)
        .build()

    exoPlayer =
      ExoPlayer
        .Builder(this)
        .setAudioAttributes(audioAttributes, true)
        .setHandleAudioBecomingNoisy(true)
        .setSeekBackIncrementMs(SEEK_INCREMENT_MS)
        .setSeekForwardIncrementMs(SEEK_INCREMENT_MS)
        .build()
    exoPlayer.setPlaybackSpeed(prefs.playbackSpeed)
    exoPlayer.addListener(playerListener)

    // Wrap ExoPlayer so Pixel Buds double-tap (seekToNext) triggers a new narration
    // and triple-tap (seekToPrevious) replays the current clip from the start.
    val forwardingPlayer =
      object : ForwardingPlayer(exoPlayer) {
        override fun getAvailableCommands(): Player.Commands = super
          .getAvailableCommands()
          .buildUpon()
          .add(Player.COMMAND_SEEK_TO_NEXT)
          .add(Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM)
          .add(Player.COMMAND_SEEK_TO_PREVIOUS)
          .add(Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM)
          .build()

        override fun isCommandAvailable(command: Int): Boolean = when (command) {
          Player.COMMAND_SEEK_TO_NEXT,
          Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM,
          Player.COMMAND_SEEK_TO_PREVIOUS,
          Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM,
          -> true
          else -> super.isCommandAvailable(command)
        }

        override fun play() {
          if (exoPlayer.playbackState == Player.STATE_ENDED && exoPlayer.currentMediaItem != null) {
            exoPlayer.seekTo(0)
          }
          super.play()
        }

        override fun seekToNext() {
          triggerNarration(reason = "earbud_nexttrack")
        }

        override fun seekToNextMediaItem() {
          triggerNarration(reason = "earbud_nexttrack")
        }

        override fun seekToPrevious() {
          restartCurrentClip()
        }

        override fun seekToPreviousMediaItem() {
          restartCurrentClip()
        }
      }

    val openAppIntent =
      PendingIntent.getActivity(
        this,
        0,
        Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    val seekBackButton =
      CommandButton
        .Builder(CommandButton.ICON_SKIP_BACK_10)
        .setPlayerCommand(Player.COMMAND_SEEK_BACK)
        .setDisplayName("Back 10s")
        .build()
    val seekForwardButton =
      CommandButton
        .Builder(CommandButton.ICON_SKIP_FORWARD_10)
        .setPlayerCommand(Player.COMMAND_SEEK_FORWARD)
        .setDisplayName("Forward 10s")
        .build()

    val sessionCallback =
      object : MediaSession.Callback {
        override fun onConnect(
          session: MediaSession,
          controller: MediaSession.ControllerInfo,
        ): MediaSession.ConnectionResult = MediaSession.ConnectionResult
          .AcceptedResultBuilder()
          .setAvailableSessionCommands(
            MediaSession.ConnectionResult.DEFAULT_SESSION_COMMANDS,
          ).setAvailablePlayerCommands(
            MediaSession.ConnectionResult.DEFAULT_PLAYER_COMMANDS
              .buildUpon()
              .add(Player.COMMAND_PLAY_PAUSE)
              .add(Player.COMMAND_SEEK_BACK)
              .add(Player.COMMAND_SEEK_FORWARD)
              .add(Player.COMMAND_SEEK_TO_NEXT)
              .add(Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM)
              .add(Player.COMMAND_SEEK_TO_PREVIOUS)
              .add(Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM)
              .build(),
          ).setMediaButtonPreferences(listOf(seekBackButton, seekForwardButton))
          .build()

        override fun onMediaButtonEvent(
          session: MediaSession,
          controllerInfo: MediaSession.ControllerInfo,
          intent: Intent,
        ): Boolean {
          val keyEvent =
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
              intent.getParcelableExtra(Intent.EXTRA_KEY_EVENT, KeyEvent::class.java)
            } else {
              @Suppress("DEPRECATION")
              intent.getParcelableExtra(Intent.EXTRA_KEY_EVENT)
            }
          if (keyEvent != null) {
            Log.d(
              TAG,
              "onMediaButtonEvent pkg=${controllerInfo.packageName} keyCode=${keyEvent.keyCode} action=${keyEvent.action}",
            )
            when (keyEvent.keyCode) {
              KeyEvent.KEYCODE_MEDIA_PAUSE -> {
                if (keyEvent.action == KeyEvent.ACTION_DOWN && keyEvent.repeatCount == 0) {
                  exoPlayer.pause()
                }
                return true
              }
              KeyEvent.KEYCODE_MEDIA_PLAY -> {
                if (keyEvent.action == KeyEvent.ACTION_DOWN && keyEvent.repeatCount == 0) {
                  forwardingPlayer.play()
                }
                return true
              }
              KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE -> {
                if (keyEvent.action == KeyEvent.ACTION_DOWN && keyEvent.repeatCount == 0) {
                  if (exoPlayer.isPlaying) {
                    exoPlayer.pause()
                  } else {
                    forwardingPlayer.play()
                  }
                }
                return true
              }
            }
          }
          return super.onMediaButtonEvent(session, controllerInfo, intent)
        }
      }

    mediaSession =
      MediaSession
        .Builder(this, forwardingPlayer)
        .setCallback(sessionCallback)
        .setSessionActivity(openAppIntent)
        .setMediaButtonPreferences(listOf(seekBackButton, seekForwardButton))
        .build()

    _status.update { it.copy(playbackSpeed = prefs.playbackSpeed) }
  }

  override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaSession? = mediaSession

  override fun onUpdateNotification(
    session: MediaSession,
    startInForegroundRequired: Boolean,
  ) {
    // While a walk is active, keep our own location+mediaPlayback foreground notification
    // so Media3 never demotes the service or drops FOREGROUND_SERVICE_TYPE_LOCATION when paused.
    if (_status.value.isWalking) {
      promoteToForeground()
      return
    }
    super.onUpdateNotification(session, startInForegroundRequired)
  }

  override fun onStartCommand(
    intent: Intent?,
    flags: Int,
    startId: Int,
  ): Int {
    super.onStartCommand(intent, flags, startId)
    val action = intent?.action
    if (action != null && action.startsWith("app.hear.companion.")) {
      val nonce = intent.getStringExtra(EXTRA_INTERNAL_NONCE)
      if (nonce != INTERNAL_ACTION_NONCE) {
        Log.w(TAG, "Rejected external custom intent action: $action")
        return START_NOT_STICKY
      }
    }
    when (action) {
      ACTION_START_WALK -> startWalk()
      ACTION_STOP_WALK -> stopWalk()
      ACTION_TRIGGER_NARRATION -> {
        val reason = intent.getStringExtra(EXTRA_REASON) ?: "manual"
        triggerNarration(reason = reason)
      }
      ACTION_PLAY_AUDIO -> {
        val url = intent.getStringExtra(EXTRA_AUDIO_URL).orEmpty()
        val title = intent.getStringExtra(EXTRA_TITLE) ?: "Hear Narration"
        val subtitle = intent.getStringExtra(EXTRA_SUBTITLE) ?: "Historical Companion"
        if (url.isNotBlank()) {
          playAudioUrl(url, title, subtitle)
        }
      }
      ACTION_TOGGLE_PLAY_PAUSE -> {
        if (exoPlayer.isPlaying) {
          exoPlayer.pause()
        } else if (exoPlayer.currentMediaItem != null) {
          if (exoPlayer.playbackState == Player.STATE_ENDED) {
            exoPlayer.seekTo(0)
          }
          exoPlayer.play()
        }
      }
      ACTION_SEEK_TO -> {
        if (exoPlayer.currentMediaItem != null) {
          val targetMs = intent.getLongExtra(EXTRA_POSITION_MS, 0L)
          val duration = exoPlayer.duration.takeIf { it != C.TIME_UNSET && it > 0L }
          val clamped = if (duration != null) targetMs.coerceIn(0L, duration) else targetMs.coerceAtLeast(0L)
          exoPlayer.seekTo(clamped)
          syncPlaybackPosition()
        }
      }
      ACTION_SEEK_BY -> {
        if (exoPlayer.currentMediaItem != null) {
          val deltaMs = intent.getLongExtra(EXTRA_DELTA_MS, 0L)
          val duration = exoPlayer.duration.takeIf { it != C.TIME_UNSET && it > 0L }
          val raw = exoPlayer.currentPosition + deltaMs
          val clamped = if (duration != null) raw.coerceIn(0L, duration) else raw.coerceAtLeast(0L)
          exoPlayer.seekTo(clamped)
          syncPlaybackPosition()
        }
      }
      ACTION_RESTART_AUDIO -> restartCurrentClip()
      ACTION_STOP_AUDIO -> {
        stopPositionPolling()
        exoPlayer.stop()
        exoPlayer.clearMediaItems()
        _status.update {
          it.copy(
            playbackState = "idle",
            currentTitle = null,
            positionMs = 0L,
            durationMs = 0L,
          )
        }
        updateNotification()
      }
      ACTION_SET_SPEED -> {
        val speed = intent.getFloatExtra(EXTRA_SPEED, 1.0f).coerceIn(0.5f, 2.5f)
        prefs.playbackSpeed = speed
        exoPlayer.setPlaybackSpeed(speed)
        _status.update { it.copy(playbackSpeed = speed) }
      }
    }
    return START_NOT_STICKY
  }

  private fun startWalk() {
    if (!hasLocationPermission()) {
      _status.update { it.copy(lastError = "Location permission required") }
      stopSelf()
      return
    }
    promoteToForeground()
    startLocationUpdates()
    startPingLoop()
    _status.update { it.copy(isWalking = true, lastError = null) }
    updateNotification()
  }

  private fun stopWalk() {
    stopPingLoop()
    stopPositionPolling()
    stopLocationUpdates()
    lastLocation = null
    lastPingSnapshot = null
    exoPlayer.stop()
    exoPlayer.clearMediaItems()
    _status.update {
      it.copy(
        isWalking = false,
        isGenerating = false,
        generationPhase = null,
        playbackState = "idle",
        currentTitle = null,
        positionMs = 0L,
        durationMs = 0L,
        lat = null,
        lon = null,
        accuracy = null,
        heading = null,
        speed = null,
        lastFixAtMs = null,
        distanceMovedMeters = null,
      )
    }
    stopForeground(STOP_FOREGROUND_REMOVE)
    stopSelf()
  }

  private fun promoteToForeground() {
    val notification = buildNotification()
    val serviceType =
      ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION or
        ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
    startForeground(NOTIFICATION_ID, notification, serviceType)
  }

  private fun startLocationUpdates() {
    if (locationCallbackRegistered || !hasLocationPermission()) return
    val request =
      LocationRequest
        .Builder(Priority.PRIORITY_HIGH_ACCURACY, 5_000L)
        .setMinUpdateIntervalMillis(3_000L)
        .build()

    try {
      fusedLocationClient.lastLocation.addOnSuccessListener { loc ->
        if (loc != null && lastLocation == null) {
          onNewLocation(loc)
        }
      }
      fusedLocationClient.requestLocationUpdates(request, locationCallback, Looper.getMainLooper())
      locationCallbackRegistered = true
    } catch (sec: SecurityException) {
      Log.w(TAG, "Location permission missing", sec)
      _status.update { it.copy(lastError = "Location permission denied") }
    }
  }

  private fun stopLocationUpdates() {
    if (!locationCallbackRegistered) return
    fusedLocationClient.removeLocationUpdates(locationCallback)
    locationCallbackRegistered = false
  }

  private fun onNewLocation(loc: Location) {
    lastLocation = loc
    val heading = if (loc.hasBearing()) loc.bearing else null
    val speed = if (loc.hasSpeed()) loc.speed else null
    val accuracy = if (loc.hasAccuracy()) loc.accuracy else null
    val isFirstFix = _status.value.lastFixAtMs == null

    _status.update {
      it.copy(
        lat = loc.latitude,
        lon = loc.longitude,
        accuracy = accuracy,
        heading = heading,
        speed = speed,
        lastFixAtMs = System.currentTimeMillis(),
        lastError = null,
      )
    }
    if (isFirstFix) {
      serviceScope.launch { sendPing(audioJustEnded = false) }
    }
  }

  private fun startPingLoop() {
    if (pingLoopJob?.isActive == true) return
    pingLoopJob =
      serviceScope.launch {
        while (isActive) {
          val loc = lastLocation
          if (loc != null && !narrationInFlight && shouldSendPeriodicPing(loc)) {
            sendPing(audioJustEnded = false)
          }
          delay(PING_INTERVAL_MS)
        }
      }
  }

  private fun isPlayerPaused(): Boolean = !exoPlayer.isPlaying &&
    exoPlayer.playbackState == Player.STATE_READY &&
    exoPlayer.currentPosition > 0L

  private fun shouldSendPeriodicPing(loc: Location): Boolean {
    val autoEnabled = prefs.autoTriggerEnabled
    if (autoEnabled) return true
    val snap = lastPingSnapshot ?: return true
    val playing = exoPlayer.isPlaying
    val paused = isPlayerPaused()
    if (
      snap.isPlayingAudio != playing ||
      snap.isPausedAudio != paused ||
      snap.autoTriggerEnabled != autoEnabled
    ) {
      return true
    }
    val dist = FloatArray(1)
    Location.distanceBetween(loc.latitude, loc.longitude, snap.lat, snap.lon, dist)
    return dist[0] >= 3.0f
  }

  private fun stopPingLoop() {
    pingLoopJob?.cancel()
    pingLoopJob = null
    cooldownWakeupJob?.cancel()
    cooldownWakeupJob = null
  }

  private fun scheduleCooldownWakeup(cooldownRemainingSeconds: Double?) {
    cooldownWakeupJob?.cancel()
    cooldownWakeupJob = null
    val remS = cooldownRemainingSeconds ?: return
    if (
      remS <= 0.0 ||
      !_status.value.isWalking ||
      !prefs.autoTriggerEnabled ||
      narrationInFlight ||
      exoPlayer.isPlaying ||
      isPlayerPaused()
    ) {
      return
    }
    val delayMs = ceil(remS * 1_000.0).toLong().coerceAtLeast(0L) + COOLDOWN_WAKEUP_BUFFER_MS
    cooldownWakeupJob =
      serviceScope.launch {
        delay(delayMs)
        if (
          _status.value.isWalking &&
          prefs.autoTriggerEnabled &&
          !narrationInFlight &&
          !exoPlayer.isPlaying &&
          !isPlayerPaused() &&
          lastLocation != null
        ) {
          sendPing(audioJustEnded = false)
        }
      }
  }

  private suspend fun sendPing(audioJustEnded: Boolean) {
    val loc = lastLocation ?: return
    if (pingInFlight && !audioJustEnded) return
    pingInFlight = true
    try {
      val playing = exoPlayer.isPlaying
      val paused = isPlayerPaused()

      val result =
        api.ping(
          lat = loc.latitude,
          lon = loc.longitude,
          accuracy = if (loc.hasAccuracy()) loc.accuracy else null,
          heading = if (loc.hasBearing()) loc.bearing else null,
          speed = if (loc.hasSpeed()) loc.speed else null,
          isPlayingAudio = playing,
          isPausedAudio = paused,
          audioJustEnded = audioJustEnded,
        )

      result.fold(
        onSuccess = { ping ->
          lastPingSnapshot =
            PingSnapshot(
              lat = loc.latitude,
              lon = loc.longitude,
              isPlayingAudio = playing,
              isPausedAudio = paused,
              autoTriggerEnabled = prefs.autoTriggerEnabled,
            )
          _status.update {
            it.copy(
              shortLabel = ping.shortLabel ?: it.shortLabel,
              lastPingAtMs = System.currentTimeMillis(),
              distanceMovedMeters = ping.distanceMovedMeters,
              minDistanceMeters = ping.minDistanceMeters,
              lastError = null,
            )
          }
          updateNotification()
          if (
            ping.shouldTrigger &&
            prefs.autoTriggerEnabled &&
            !narrationInFlight &&
            !exoPlayer.isPlaying
          ) {
            cooldownWakeupJob?.cancel()
            cooldownWakeupJob = null
            triggerNarration(
              reason = ping.triggerReason ?: "auto",
              reasonDetail = ping.triggerDetail,
            )
          } else if (!ping.shouldTrigger) {
            scheduleCooldownWakeup(ping.cooldownRemainingSeconds)
          }
        },
        onFailure = { err ->
          Log.w(TAG, "Ping failed: ${err.message}")
          _status.update { it.copy(lastError = err.message ?: "Ping failed") }
        },
      )
    } finally {
      pingInFlight = false
    }
  }

  private fun triggerNarration(
    reason: String,
    reasonDetail: String? = null,
  ) {
    if (narrationInFlight) return
    cooldownWakeupJob?.cancel()
    cooldownWakeupJob = null
    narrationInFlight = true
    _status.update { it.copy(isGenerating = true, generationPhase = null, lastError = null) }
    updateNotification()

    serviceScope.launch {
      try {
        val loc = lastLocation
        val result =
          api.narrate(
            lat = loc?.latitude,
            lon = loc?.longitude,
            heading = if (loc != null && loc.hasBearing()) loc.bearing else null,
            reason = reason,
            reasonDetail = reasonDetail,
            onPhase = { phase, shortLabel ->
              serviceScope.launch {
                if (!narrationInFlight) return@launch
                _status.update {
                  it.copy(
                    generationPhase = phase,
                    shortLabel = shortLabel ?: it.shortLabel,
                  )
                }
                updateNotification()
              }
            },
          )
        result.fold(
          onSuccess = { narration ->
            _status.update {
              it.copy(
                shortLabel = narration.shortLabel ?: it.shortLabel,
                lastNarrationAtMs = System.currentTimeMillis(),
                lastError = null,
              )
            }
            if (!narration.audioUrl.isNullOrBlank()) {
              playAudioUrl(narration.audioUrl, narration.title, narration.subtitle)
            }
          },
          onFailure = { err ->
            Log.w(TAG, "Narration failed: ${err.message}")
            _status.update { it.copy(lastError = err.message ?: "Narration failed") }
          },
        )
      } finally {
        narrationInFlight = false
        _status.update { it.copy(isGenerating = false, generationPhase = null) }
        updateNotification()
      }
    }
  }

  private fun playAudioUrl(
    rawUrl: String,
    title: String,
    subtitle: String,
  ) {
    val resolved = api.resolveAuthorizedAudioUrl(rawUrl)
    if (resolved == null) {
      Log.w(TAG, "Rejected unauthorized audio URL: $rawUrl")
      return
    }
    val dataSourceFactory =
      DefaultHttpDataSource.Factory().setDefaultRequestProperties(prefs.buildHeaders())
    val mediaSourceFactory = DefaultMediaSourceFactory(dataSourceFactory)
    val mediaItem =
      MediaItem
        .Builder()
        .setUri(resolved)
        .setMediaMetadata(
          MediaMetadata
            .Builder()
            .setTitle(title)
            .setArtist(subtitle)
            .setAlbumTitle("Hear")
            .build(),
        ).build()

    exoPlayer.setMediaSource(mediaSourceFactory.createMediaSource(mediaItem))
    exoPlayer.setPlaybackSpeed(prefs.playbackSpeed)
    exoPlayer.prepare()
    exoPlayer.play()

    _status.update { it.copy(currentTitle = title, lastError = null) }
    updateNotification()
  }

  private fun restartCurrentClip() {
    if (exoPlayer.currentMediaItem != null) {
      exoPlayer.seekTo(0)
      exoPlayer.play()
      syncPlaybackPosition()
    }
  }

  private fun syncPlaybackPosition() {
    val dur = exoPlayer.duration.takeIf { it != C.TIME_UNSET && it > 0L } ?: 0L
    val pos = exoPlayer.currentPosition.coerceAtLeast(0L)
    _status.update { it.copy(positionMs = pos, durationMs = dur) }
  }

  private fun startPositionPolling() {
    if (positionPollJob?.isActive == true) return
    positionPollJob =
      serviceScope.launch {
        while (isActive && exoPlayer.isPlaying) {
          syncPlaybackPosition()
          delay(POSITION_POLL_INTERVAL_MS)
        }
      }
  }

  private fun stopPositionPolling() {
    positionPollJob?.cancel()
    positionPollJob = null
  }

  private val playerListener =
    object : Player.Listener {
      override fun onIsPlayingChanged(isPlaying: Boolean) {
        val state =
          when {
            isPlaying -> "playing"
            isPlayerPaused() -> "paused"
            else -> "idle"
          }
        if (isPlaying) {
          startPositionPolling()
        } else {
          stopPositionPolling()
        }
        val dur = exoPlayer.duration.takeIf { it != C.TIME_UNSET && it > 0L } ?: _status.value.durationMs
        val pos = exoPlayer.currentPosition.coerceAtLeast(0L)
        _status.update { it.copy(playbackState = state, positionMs = pos, durationMs = dur) }
        updateNotification()
      }

      override fun onPlaybackStateChanged(playbackState: Int) {
        if (playbackState == Player.STATE_READY) {
          syncPlaybackPosition()
        } else if (playbackState == Player.STATE_ENDED) {
          stopPositionPolling()
          val dur = exoPlayer.duration.takeIf { it != C.TIME_UNSET && it > 0L } ?: _status.value.durationMs
          _status.update {
            it.copy(
              playbackState = "idle",
              positionMs = dur,
              durationMs = dur,
              lastAudioEndedAtMs = System.currentTimeMillis(),
            )
          }
          updateNotification()
          if (lastLocation != null) {
            serviceScope.launch { sendPing(audioJustEnded = true) }
          }
        }
      }

      override fun onPlayerError(error: PlaybackException) {
        Log.w(TAG, "ExoPlayer error: ${error.message}", error)
        _status.update {
          it.copy(playbackState = "error", lastError = error.errorCodeName)
        }
      }
    }

  private fun createNotificationChannel() {
    val manager = getSystemService(NotificationManager::class.java)
    val channel =
      NotificationChannel(
        CHANNEL_ID,
        "Hear Walk Companion",
        NotificationManager.IMPORTANCE_LOW,
      ).apply {
        description = "Keeps GPS and audio narration active while your phone is locked"
        setShowBadge(false)
      }
    manager.createNotificationChannel(channel)
  }

  private fun buildNotification(): Notification {
    val st = _status.value
    val title =
      when {
        st.isGenerating ->
          when (st.generationPhase) {
            "geocoding" -> "Locating…"
            "researching" -> "Researching…"
            "generating_audio" -> "Generating audio…"
            else -> "Researching…"
          }
        st.playbackState == "playing" && !st.currentTitle.isNullOrBlank() -> st.currentTitle
        !st.shortLabel.isNullOrBlank() -> "Hear • ${st.shortLabel}"
        else -> "Hear walk active"
      }
    val distText =
      if (st.distanceMovedMeters != null && st.minDistanceMeters != null) {
        "Moved ${st.distanceMovedMeters.toInt()}m / ${st.minDistanceMeters.toInt()}m"
      } else {
        "Locked-screen GPS active"
      }

    val openIntent =
      PendingIntent.getActivity(
        this,
        1,
        Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    val restartIntent =
      PendingIntent.getService(
        this,
        2,
        internalIntent(this, ACTION_RESTART_AUDIO),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    val seekBackIntent =
      PendingIntent.getService(
        this,
        3,
        internalIntent(this, ACTION_SEEK_BY).apply { putExtra(EXTRA_DELTA_MS, -SEEK_INCREMENT_MS) },
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    val playPauseIntent =
      PendingIntent.getService(
        this,
        4,
        internalIntent(this, ACTION_TOGGLE_PLAY_PAUSE),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    val seekForwardIntent =
      PendingIntent.getService(
        this,
        5,
        internalIntent(this, ACTION_SEEK_BY).apply { putExtra(EXTRA_DELTA_MS, SEEK_INCREMENT_MS) },
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    val playPauseIcon =
      if (exoPlayer.isPlaying) android.R.drawable.ic_media_pause else android.R.drawable.ic_media_play
    val playPauseLabel = if (exoPlayer.isPlaying) "Pause" else "Play"

    val builder =
      NotificationCompat
        .Builder(this, CHANNEL_ID)
        .setSmallIcon(android.R.drawable.ic_btn_speak_now)
        .setContentTitle(title)
        .setContentText(distText)
        .setOngoing(true)
        .setOnlyAlertOnce(true)
        .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
        .setContentIntent(openIntent)
        .addAction(android.R.drawable.ic_media_previous, "Restart", restartIntent)
        .addAction(android.R.drawable.ic_media_rew, "Back 10s", seekBackIntent)
        .addAction(playPauseIcon, playPauseLabel, playPauseIntent)
        .addAction(android.R.drawable.ic_media_ff, "Forward 10s", seekForwardIntent)

    mediaSession?.let { session ->
      builder.setStyle(
        MediaStyleNotificationHelper
          .MediaStyle(session)
          .setShowActionsInCompactView(1, 2, 3),
      )
    }

    return builder.build()
  }

  private fun updateNotification() {
    if (!_status.value.isWalking) return
    val manager = getSystemService(NotificationManager::class.java)
    manager.notify(NOTIFICATION_ID, buildNotification())
  }

  private fun hasLocationPermission(): Boolean = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) ==
    PackageManager.PERMISSION_GRANTED

  override fun onDestroy() {
    stopPingLoop()
    stopPositionPolling()
    stopLocationUpdates()
    mediaSession?.run {
      player.release()
      release()
    }
    mediaSession = null
    serviceScope.cancel()
    _status.update {
      it.copy(
        isWalking = false,
        isGenerating = false,
        generationPhase = null,
        playbackState = "idle",
      )
    }
    super.onDestroy()
  }

  companion object {
    private const val TAG = "HearWalkService"
    private const val CHANNEL_ID = "hear_walk_channel"
    private const val NOTIFICATION_ID = 2001
    private const val PING_INTERVAL_MS = 6_000L
    private const val COOLDOWN_WAKEUP_BUFFER_MS = 120L
    private const val SEEK_INCREMENT_MS = 10_000L
    private const val POSITION_POLL_INTERVAL_MS = 400L

    const val ACTION_START_WALK = "app.hear.companion.START_WALK"
    const val ACTION_STOP_WALK = "app.hear.companion.STOP_WALK"
    const val ACTION_TRIGGER_NARRATION = "app.hear.companion.TRIGGER_NARRATION"
    const val ACTION_PLAY_AUDIO = "app.hear.companion.PLAY_AUDIO"
    const val ACTION_TOGGLE_PLAY_PAUSE = "app.hear.companion.TOGGLE_PLAY_PAUSE"
    const val ACTION_SEEK_TO = "app.hear.companion.SEEK_TO"
    const val ACTION_SEEK_BY = "app.hear.companion.SEEK_BY"
    const val ACTION_RESTART_AUDIO = "app.hear.companion.RESTART_AUDIO"
    const val ACTION_STOP_AUDIO = "app.hear.companion.STOP_AUDIO"
    const val ACTION_SET_SPEED = "app.hear.companion.SET_SPEED"

    const val EXTRA_REASON = "reason"
    const val EXTRA_AUDIO_URL = "audio_url"
    const val EXTRA_TITLE = "title"
    const val EXTRA_SUBTITLE = "subtitle"
    const val EXTRA_SPEED = "speed"
    const val EXTRA_POSITION_MS = "position_ms"
    const val EXTRA_DELTA_MS = "delta_ms"
    private const val EXTRA_INTERNAL_NONCE = "internal_nonce"
    private val INTERNAL_ACTION_NONCE = UUID.randomUUID().toString()

    private val _status = MutableStateFlow(WalkStatus())
    val status: StateFlow<WalkStatus> = _status.asStateFlow()

    private fun internalIntent(
      context: Context,
      action: String,
    ): Intent = Intent(context, WalkService::class.java).apply {
      this.action = action
      putExtra(EXTRA_INTERNAL_NONCE, INTERNAL_ACTION_NONCE)
    }

    fun startWalk(context: Context) {
      if (
        ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) !=
        PackageManager.PERMISSION_GRANTED
      ) {
        _status.update { it.copy(lastError = "Location permission required") }
        return
      }
      ContextCompat.startForegroundService(context, internalIntent(context, ACTION_START_WALK))
    }

    fun stopWalk(context: Context) {
      if (!_status.value.isWalking) return
      context.startService(internalIntent(context, ACTION_STOP_WALK))
    }

    fun playAudio(
      context: Context,
      audioUrl: String,
      title: String,
      subtitle: String,
    ) {
      val intent =
        internalIntent(context, ACTION_PLAY_AUDIO).apply {
          putExtra(EXTRA_AUDIO_URL, audioUrl)
          putExtra(EXTRA_TITLE, title)
          putExtra(EXTRA_SUBTITLE, subtitle)
        }
      context.startService(intent)
    }

    fun togglePlayPause(context: Context) {
      context.startService(internalIntent(context, ACTION_TOGGLE_PLAY_PAUSE))
    }

    fun seekTo(
      context: Context,
      positionMs: Long,
    ) {
      val intent =
        internalIntent(context, ACTION_SEEK_TO).apply {
          putExtra(EXTRA_POSITION_MS, positionMs)
        }
      context.startService(intent)
    }

    fun seekBy(
      context: Context,
      deltaMs: Long,
    ) {
      val intent =
        internalIntent(context, ACTION_SEEK_BY).apply {
          putExtra(EXTRA_DELTA_MS, deltaMs)
        }
      context.startService(intent)
    }

    fun restartAudio(context: Context) {
      context.startService(internalIntent(context, ACTION_RESTART_AUDIO))
    }

    fun stopAudio(context: Context) {
      context.startService(internalIntent(context, ACTION_STOP_AUDIO))
    }

    fun setSpeed(
      context: Context,
      speed: Float,
    ) {
      val intent =
        internalIntent(context, ACTION_SET_SPEED).apply {
          putExtra(EXTRA_SPEED, speed)
        }
      context.startService(intent)
    }
  }
}
