package ru.pult.voice

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.text.InputType
import android.util.Log
import android.view.MotionEvent
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import org.vosk.Model
import org.vosk.Recognizer
import org.vosk.android.StorageService
import java.util.Locale

/**
 * Голосовой пульт: удерживайте кнопку и говорите.
 *
 * Распознавание — Vosk офлайн с грамматикой (VoiceCommand.GRAMMAR),
 * команды уходят на ESP обычными HTTP-запросами, как со страницы пульта.
 */
class MainActivity : Activity() {

    private lateinit var hostEdit: EditText
    private lateinit var statusView: TextView
    private lateinit var client: EspClient
    private var tts: TextToSpeech? = null
    private var model: Model? = null
    @Volatile private var listening = false
    private val main = Handler(Looper.getMainLooper())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(buildUi())

        client = EspClient(
            host = { hostEdit.text.toString().trim().ifEmpty { DEFAULT_HOST } },
            onLog = { setStatus(it) },
        )

        tts = TextToSpeech(this) { status ->
            if (status == TextToSpeech.SUCCESS) tts?.language = Locale("ru", "RU")
        }

        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_AUDIO)
        }
        initModel()
    }

    private fun buildUi(): LinearLayout {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(28, 28, 28, 28)
        }
        root.addView(TextView(this).apply {
            text = "ESP, адрес:"
            textSize = 14f
        })
        hostEdit = EditText(this).apply {
            setText(DEFAULT_HOST)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            textSize = 18f
        }
        root.addView(hostEdit)

        statusView = TextView(this).apply {
            text = "загрузка…"
            textSize = 16f
            setPadding(0, 16, 0, 16)
        }
        root.addView(statusView, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))

        val talkBtn = Button(this).apply {
            text = "ГОЛОС — удерживать"
            textSize = 20f
            isAllCaps = false
            isClickable = true
            setOnTouchListener { v, ev ->
                when (ev.action) {
                    MotionEvent.ACTION_DOWN -> {
                        v.isPressed = true
                        startListening()
                        true
                    }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                        v.isPressed = false
                        stopListening()
                        true
                    }
                    else -> false
                }
            }
        }
        root.addView(talkBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 140))

        val stopBtn = Button(this).apply {
            text = "СТОП"
            textSize = 22f
            setTextColor(0xFFFFFFFF.toInt())
            setBackgroundColor(0xFFB00020.toInt())
            setOnClickListener {
                stopListening()
                client.stopHold("кнопка СТОП")
            }
        }
        root.addView(stopBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 110).apply {
            topMargin = 16
        })
        return root
    }

    private fun initModel() {
        val hasAssets = try {
            !assets.list(MODEL_ASSET).isNullOrEmpty()
        } catch (e: Exception) {
            false
        }
        if (!hasAssets) {
            setStatus("Нет модели в assets/$MODEL_ASSET.\nСкачайте vosk-model-small-ru-0.22 и положите её файлы туда (см. README).")
            return
        }
        setStatus("загрузка модели…")
        StorageService.unpack(this, MODEL_ASSET, "model",
            { m ->
                model = m
                setStatus("модель готова — удерживайте кнопку и говорите")
            },
            { e ->
                setStatus("ошибка модели: ${e.message}")
            })
    }

    override fun onRequestPermissionsResult(
        requestCode: Int, permissions: Array<out String>, grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQ_AUDIO) return
        setStatus(if (grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED)
            "микрофон разрешён" else "нужно разрешение на микрофон")
    }

    private fun startListening() {
        val m = model
        if (m == null) {
            setStatus("модель ещё загружается…")
            return
        }
        if (listening) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_AUDIO)
            return
        }
        val rec = try {
            Recognizer(m, SAMPLE_RATE.toFloat(), JSONArray(VoiceCommand.GRAMMAR).toString())
        } catch (e: Exception) {
            setStatus("ошибка распознавателя: ${e.message}")
            return
        }
        listening = true
        setStatus("слушаю…")
        Thread { listenLoop(rec) }.start()
    }

    private fun stopListening() {
        if (!listening) return
        listening = false
        setStatus("обработка…")
    }

    private fun listenLoop(rec: Recognizer) {
        val bufSize = maxOf(
            AudioRecord.getMinBufferSize(
                SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT),
            8192)
        val audio = AudioRecord(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            bufSize)
        val buf = ByteArray(3200)  // 100 мс при 16 кГц, 16 бит
        try {
            audio.startRecording()
            while (listening) {
                val n = audio.read(buf, 0, buf.size)
                if (n > 0 && rec.acceptWaveForm(buf, n)) handleResult(rec.result)
            }
            handleResult(rec.finalResult)  // хвост фразы перед отпусканием кнопки
        } catch (e: Exception) {
            setStatus("ошибка записи: ${e.message}")
        } finally {
            runCatching { audio.stop() }
            audio.release()
            rec.close()
            setStatus("готов")
        }
    }

    private fun handleResult(resJson: String) {
        val text = JSONObject(resJson).optString("text", "").trim()
        if (text.isNotEmpty()) Log.i(TAG, "распознано: $text")
        main.post {
            if (text.isEmpty()) {
                setStatus("не расслышал — повторите")
                return@post
            }
            setStatus("«$text»")
            val actions = VoiceCommand.parse(text)
            if (actions.isEmpty()) speak("не понял")
            for (a in actions) runAction(a)
        }
    }

    private fun runAction(a: VoiceCommand.Action) {
        Log.i(TAG, "действие: $a")
        when (a) {
            is VoiceCommand.Action.Stop -> {
                client.stopHold("стоп")
                speak("стоп")
            }
            is VoiceCommand.Action.Hold -> {
                client.startHold(a.dir)
                speak(if (a.dir > 0) "вверх" else "вниз")
            }
            is VoiceCommand.Action.Get -> client.get(a.path) { resp ->
                when {
                    resp.startsWith(NO_LINK) -> speak("нет связи с пультом")
                    a.path == "/data" -> speakData(resp)
                    else -> confirm(a.path)?.let { speak(it) }
                }
            }
        }
    }

    private fun confirm(path: String): String? = when {
        path.startsWith("/force?s=") -> "скорость ${path.removePrefix("/force?s=")}"
        else -> CONFIRM[path]
    }

    private fun speakData(resp: String) {
        val p = resp.split(" ")
        if (p.size < 5 || p[0] != "live") {
            speak("нет данных от пульта")
            return
        }
        val l = p[1].toFloatOrNull()
        val f = p[2].toFloatOrNull()
        val text = buildString {
            if (f != null) append("сила ${"%.3f".format(Locale.US, f)} ньютона. ")
            if (l != null) append("перемещение ${"%.1f".format(Locale.US, l)} миллиметра. ")
            if (p[4] == "1") append("слежение за силой включено")
        }
        speak(text)
    }

    private fun speak(text: String) {
        tts?.speak(text, TextToSpeech.QUEUE_FLUSH, null, "pult-voice")
    }

    private fun setStatus(text: String) {
        if (Looper.myLooper() == Looper.getMainLooper()) statusView.text = text
        else main.post { statusView.text = text }
    }

    override fun onDestroy() {
        listening = false
        client.shutdown()
        tts?.shutdown()
        model?.close()
        super.onDestroy()
    }

    companion object {
        private const val DEFAULT_HOST = "192.168.18.13"
        private const val MODEL_ASSET = "model-ru"
        private const val SAMPLE_RATE = 16000
        private const val REQ_AUDIO = 1
        private const val NO_LINK = "нет связи"
        private const val TAG = "PultVoice"

        /** Короткое подтверждение голосом после одиночной команды. */
        private val CONFIRM = mapOf(
            "/test?c=1" to "тест запущен",
            "/test?c=0" to "тест остановлен",
            "/zero" to "возврат к нулю",
            "/cal" to "обнулено",
            "/force?c=1" to "слежение за силой включено",
            "/force?c=0" to "слежение выключено",
            "/force?d=1" to "сила вверх",
            "/force?d=-1" to "сила вниз",
            "/force?z=1" to "ноль силы",
        )
    }
}
