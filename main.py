<!-- app/src/main/AndroidManifest.xml -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android">

    <uses-permission android:name="android.permission.RECORD_AUDIO" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION" />
    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" />

    <application
        android:label="Gravador"
        android:theme="@android:style/Theme.Material.NoActionBar">

        <activity android:name=".MainActivity" android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>

        <service
            android:name=".RecorderService"
            android:exported="false"
            android:foregroundServiceType="mediaProjection" />
    </application>
</manifest>// app/build.gradle.kts
plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.exemplo.gravador"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.exemplo.gravador"
        minSdk = 29
        targetSdk = 34
        versionCode = 1
        versionName = "1.0"
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}// app/src/main/java/com/exemplo/gravador/MainActivity.kt
package com.exemplo.gravador

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.media.projection.MediaProjectionManager
import android.os.Bundle
import android.view.Gravity
import android.widget.Button
import android.widget.FrameLayout

class MainActivity : Activity() {

    private lateinit var btn: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        btn = Button(this).apply { textSize = 20f }
        setContentView(FrameLayout(this).apply {
            addView(btn, FrameLayout.LayoutParams(-2, -2, Gravity.CENTER))
        })
        requestPermissions(
            arrayOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS), 1
        )

        btn.setOnClickListener {
            if (RecorderService.ativo) {
                startService(Intent(this, RecorderService::class.java).setAction("STOP"))
                btn.postDelayed({ atualizar() }, 800)
            } else {
                val mpm = getSystemService(MediaProjectionManager::class.java)
                startActivityForResult(mpm.createScreenCaptureIntent(), 1)
            }
        }
    }

    override fun onResume() {
        super.onResume()
        atualizar()
    }

    private fun atualizar() {
        btn.text = if (RecorderService.ativo) "■ Parar" else "● Gravar"
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == 1 && resultCode == RESULT_OK && data != null) {
            val i = Intent(this, RecorderService::class.java)
                .setAction("START")
                .putExtra("code", resultCode)
                .putExtra("data", data)
            startForegroundService(i)
            btn.postDelayed({ atualizar() }, 800)
            moveTaskToBack(true)
        }
    }
}// app/src/main/java/com/exemplo/gravador/RecorderService.kt
package com.exemplo.gravador

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.ContentValues
import android.content.Intent
import android.content.pm.ServiceInfo
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.*
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.net.Uri
import android.os.IBinder
import android.os.ParcelFileDescriptor
import android.provider.MediaStore
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.max

class RecorderService : Service() {

    companion object {
        @Volatile var ativo = false
        const val FPS = 60
        const val VIDEO_BITRATE = 12_000_000
        const val MAX_SIDE = 1280          // baixa (ex. 960) se o jogo ficar pesado
        const val SAMPLE_RATE = 44100
        const val AUDIO_BITRATE = 128_000
    }

    private var projection: MediaProjection? = null
    private var vd: VirtualDisplay? = null
    private var vEnc: MediaCodec? = null
    private var aEnc: MediaCodec? = null
    private var audioRec: AudioRecord? = null
    private var muxer: MediaMuxer? = null
    private var pfd: ParcelFileDescriptor? = null
    private var uri: Uri? = null

    @Volatile private var running = false
    private val lock = Object()
    private var vTrack = -1
    private var aTrack = -1
    private var muxStarted = false
    private var baseUs = 0L
    private var lastV = -1L
    private var lastA = -1L
    private var vThread: Thread? = null
    private var aThread: Thread? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            "START" -> if (!running) {
                startForegroundNotif()
                val code = intent.getIntExtra("code", 0)
                val data = intent.getParcelableExtra<Intent>("data")!!
                try {
                    iniciar(code, data)
                } catch (e: Exception) {
                    e.printStackTrace()
                    parar()
                }
            }
            "STOP" -> parar()
        }
        return START_NOT_STICKY
    }

    private fun startForegroundNotif() {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel("rec", "Gravação", NotificationManager.IMPORTANCE_LOW)
        )
        val stop = PendingIntent.getService(
            this, 0, Intent(this, RecorderService::class.java).setAction("STOP"),
            PendingIntent.FLAG_IMMUTABLE
        )
        val n = Notification.Builder(this, "rec")
            .setSmallIcon(android.R.drawable.ic_media_play)
            .setContentTitle("A gravar ecrã")
            .addAction(Notification.Action.Builder(null, "Parar", stop).build())
            .build()
        startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
    }

    private fun iniciar(code: Int, data: Intent) {
        val mpm = getSystemService(MediaProjectionManager::class.java)
        projection = mpm.getMediaProjection(code, data).also {
            it.registerCallback(object : MediaProjection.Callback() {
                override fun onStop() { parar() }
            }, null)
        }

        // ---- ficheiro de saída (Movies/Gravacoes) ----
        val nome = "gravacao_" + SimpleDateFormat("yyyy-MM-dd_HH-mm-ss", Locale.US).format(Date()) + ".mp4"
        val cv = ContentValues().apply {
            put(MediaStore.Video.Media.DISPLAY_NAME, nome)
            put(MediaStore.Video.Media.MIME_TYPE, "video/mp4")
            put(MediaStore.Video.Media.RELATIVE_PATH, "Movies/Gravacoes")
            put(MediaStore.Video.Media.IS_PENDING, 1)
        }
        uri = contentResolver.insert(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, cv)
        pfd = contentResolver.openFileDescriptor(uri!!, "w")
        muxer = MediaMuxer(pfd!!.fileDescriptor, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)

        // ---- vídeo: ecrã -> encoder de hardware ----
        val dm = resources.displayMetrics
        val scale = minOf(1f, MAX_SIDE.toFloat() / max(dm.widthPixels, dm.heightPixels))
        val w = (dm.widthPixels * scale).toInt() and 1.inv()
        val h = (dm.heightPixels * scale).toInt() and 1.inv()

        val vf = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h).apply {
            setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            setInteger(MediaFormat.KEY_BIT_RATE, VIDEO_BITRATE)
            setInteger(MediaFormat.KEY_FRAME_RATE, FPS)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2)
        }
        vEnc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC).apply {
            configure(vf, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        }
        val surface = vEnc!!.createInputSurface()
        vEnc!!.start()
        vd = projection!!.createVirtualDisplay(
            "rec", w, h, dm.densityDpi,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, surface, null, null
        )

        // ---- áudio interno (playback capture, NÃO microfone) ----
        val cfg = AudioPlaybackCaptureConfiguration.Builder(projection!!)
            .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
            .addMatchingUsage(AudioAttributes.USAGE_GAME)
            .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
            .build()
        val af = AudioFormat.Builder()
            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
            .setSampleRate(SAMPLE_RATE)
            .setChannelMask(AudioFormat.CHANNEL_IN_STEREO)
            .build()
        audioRec = AudioRecord.Builder()
            .setAudioPlaybackCaptureConfig(cfg)
            .setAudioFormat(af)
            .setBufferSizeInBytes(SAMPLE_RATE * 4)
            .build()

        val aFmt = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, SAMPLE_RATE, 2).apply {
            setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC)
            setInteger(MediaFormat.KEY_BIT_RATE, AUDIO_BITRATE)
            setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16384)
        }
        aEnc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AAC).apply {
            configure(aFmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            start()
        }

        baseUs = System.nanoTime() / 1000
        running = true
        ativo = true
        vThread = Thread { drenarVideo() }.also { it.start() }
        aThread = Thread { loopAudio() }.also { it.start() }
    }

    // ---------- muxer ----------
    private fun addTrack(video: Boolean, fmt: MediaFormat) = synchronized(lock) {
        val t = muxer!!.addTrack(fmt)
        if (video) vTrack = t else aTrack = t
        if (vTrack >= 0 && aTrack >= 0) {
            muxer!!.start()
            muxStarted = true
            lock.notifyAll()
        }
    }

    private fun escrever(video: Boolean, buf: java.nio.ByteBuffer, info: MediaCodec.BufferInfo) {
        var pts = max(0L, info.presentationTimeUs)
        if (video) { if (pts <= lastV) pts = lastV + 1; lastV = pts }
        else { if (pts <= lastA) pts = lastA + 1; lastA = pts }
        info.presentationTimeUs = pts
        synchronized(lock) {
            while (!muxStarted && running) lock.wait(50)
            if (muxStarted) muxer!!.writeSampleData(if (video) vTrack else aTrack, buf, info)
        }
    }

    // ---------- vídeo ----------
    private fun drenarVideo() {
        val enc = vEnc!!
        val info = MediaCodec.BufferInfo()
        while (true) {
            val i = enc.dequeueOutputBuffer(info, 10_000)
            when {
                i == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> addTrack(true, enc.outputFormat)
                i >= 0 -> {
                    val buf = enc.getOutputBuffer(i)!!
                    if (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0) info.size = 0
                    if (info.size > 0) {
                        buf.position(info.offset)
                        buf.limit(info.offset + info.size)
                        info.presentationTimeUs -= baseUs
                        escrever(true, buf, info)
                    }
                    enc.releaseOutputBuffer(i, false)
                    if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) break
                }
            }
        }
    }

    // ---------- áudio ----------
    private fun loopAudio() {
        val rec = audioRec!!
        val enc = aEnc!!
        val info = MediaCodec.BufferInfo()
        val pcm = ByteArray(4096)
        var frames = 0L
        rec.startRecording()
        val startUs = System.nanoTime() / 1000 - baseUs

        fun drenar(): Boolean {
            while (true) {
                val o = enc.dequeueOutputBuffer(info, 0)
                when {
                    o == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> addTrack(false, enc.outputFormat)
                    o >= 0 -> {
                        val buf = enc.getOutputBuffer(o)!!
                        if (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0) info.size = 0
                        if (info.size > 0) {
                            buf.position(info.offset)
                            buf.limit(info.offset + info.size)
                            escrever(false, buf, info)
                        }
                        enc.releaseOutputBuffer(o, false)
                        if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) return true
                    }
                    else -> return false
                }
            }
        }

        while (running) {
            val n = rec.read(pcm, 0, pcm.size)
            if (n <= 0) continue
            val i = enc.dequeueInputBuffer(10_000)
            if (i >= 0) {
                val b = enc.getInputBuffer(i)!!
                b.clear(); b.put(pcm, 0, n)
                val pts = startUs + frames * 1_000_000L / SAMPLE_RATE
                enc.queueInputBuffer(i, 0, n, pts, 0)
                frames += n / 4
            }
            drenar()
        }

        // fim de stream
        val i = enc.dequeueInputBuffer(50_000)
        if (i >= 0) {
            enc.queueInputBuffer(
                i, 0, 0, startUs + frames * 1_000_000L / SAMPLE_RATE,
                MediaCodec.BUFFER_FLAG_END_OF_STREAM
            )
            var tentativas = 0
            while (!drenar() && tentativas++ < 100) Thread.sleep(10)
        }
    }

    // ---------- parar ----------
    @Synchronized
    private fun parar() {
        if (!running && projection == null) { stopSelf(); return }
        running = false
        ativo = false
        try { vEnc?.signalEndOfInputStream() } catch (_: Exception) {}
        try { aThread?.join(2000) } catch (_: Exception) {}
        try { vThread?.join(2000) } catch (_: Exception) {}
        synchronized(lock) { lock.notifyAll() }

        try { audioRec?.stop() } catch (_: Exception) {}
        try { audioRec?.release() } catch (_: Exception) {}
        try { vd?.release() } catch (_: Exception) {}
        try { vEnc?.stop(); vEnc?.release() } catch (_: Exception) {}
        try { aEnc?.stop(); aEnc?.release() } catch (_: Exception) {}
        try { if (muxStarted) muxer?.stop() } catch (_: Exception) {}
        try { muxer?.release() } catch (_: Exception) {}
        try { pfd?.close() } catch (_: Exception) {}
        try { projection?.stop() } catch (_: Exception) {}

        uri?.let {
            val cv = ContentValues().apply { put(MediaStore.Video.Media.IS_PENDING, 0) }
            try { contentResolver.update(it, cv, null, null) } catch (_: Exception) {}
        }

        projection = null; vd = null; vEnc = null; aEnc = null
        audioRec = null; muxer = null; pfd = null; uri = null
        vTrack = -1; aTrack = -1; muxStarted = false; lastV = -1; lastA = -1

        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        if (running) parar()
        super.onDestroy()
    }

