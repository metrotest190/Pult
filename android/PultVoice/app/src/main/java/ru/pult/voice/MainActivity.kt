package ru.pult.voice

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.text.InputType
import android.util.Log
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
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.abs
import kotlin.math.atan2
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Голосовой пульт: слушает постоянно, пока приложение на экране.
 *
 * Слово «маруся» включает голосовое управление на 30 секунд; каждая
 * выполненная команда перезапускает таймер. «Стоп» работает всегда,
 * с кодовым словом и без него. Распознавание — Vosk офлайн с грамматикой
 * (VoiceCommand.GRAMMAR), команды уходят на ESP обычными HTTP-запросами,
 * как со страницы пульта. Плюс управление наклоном: верх телефона вниз —
 * траверса вниз, вверх — вверх, скорость зависит от угла наклона.
 */
class MainActivity : Activity() {

    private lateinit var hostEdit: EditText
    private lateinit var machineView: TextView
    private lateinit var statusView: TextView
    private lateinit var cmdView: TextView
    private lateinit var valuesView: TextView
    private lateinit var tiltBtn: Button
    private lateinit var tiltInfoView: TextView
    private lateinit var client: EspClient
    private val pollInFlight = AtomicBoolean(false)
    private var lastMachinePoll = 0L
    private val pollRunnable = object : Runnable {
        override fun run() {
            pollData()
            // Тип машины спрашиваем реже, чем /data: он меняется только при
            // замене пульта, а каждый вопрос — кадр на полудуплексную шину.
            val now = SystemClock.uptimeMillis()
            if (now - lastMachinePoll >= MACHINE_POLL_MS) {
                lastMachinePoll = now
                refreshMachine()
            }
            main.postDelayed(this, POLL_MS)
        }
    }
    private var tts: TextToSpeech? = null
    private var model: Model? = null
    private var modelReady = false
    private var resumed = false
    @Volatile private var listening = false
    private var voiceArmed = false
    @Volatile private var ttsMuteUntil = 0L
    private val main = Handler(Looper.getMainLooper())
    private val voiceOff = Runnable {
        voiceArmed = false
        setStatus("голос выключен — скажите «${VoiceCommand.WAKE_WORD}»")
    }

    // Наклон телефона.
    private lateinit var sensorManager: SensorManager
    private var accelSensor: Sensor? = null
    private var tiltEnabled = false
    private var tiltSmoothInit = false
    private var tiltNeutralSet = false
    private var smoothY = 0f
    private var smoothZ = 0f
    private var tiltNeutral = 0f
    private var tiltDirShown = 0
    private var tiltLabel = ""

    private val tiltListener = object : SensorEventListener {
        override fun onSensorChanged(event: SensorEvent) {
            if (!tiltEnabled) return
            val y = event.values[1]
            val z = event.values[2]
            if (!tiltSmoothInit) {
                smoothY = y
                smoothZ = z
                tiltSmoothInit = true
            } else {
                smoothY += (y - smoothY) * TILT_SMOOTH
                smoothZ += (z - smoothZ) * TILT_SMOOTH
            }
            // 0° — телефон вертикально экраном к себе, +90° — верх вниз (плашмя).
            val pitch = Math.toDegrees(atan2(smoothZ.toDouble(), smoothY.toDouble())).toFloat()
            if (!tiltNeutralSet) {
                tiltNeutral = pitch
                tiltNeutralSet = true
                showTilt("наклон: ровно")
                return
            }
            val angle = pitch - tiltNeutral
            val absA = abs(angle)
            if (absA < TILT_DEADZONE_DEG) {
                if (tiltDirShown != 0) {
                    client.setTilt(0, 0f)
                    tiltDirShown = 0
                }
                showTilt("наклон: ровно")
                return
            }
            // Верх телефона вниз (angle > 0) — траверса вниз, вверх — вверх.
            val dir = if (angle > 0f) -1 else 1
            val duty = TILT_MIN_DUTY + (1f - TILT_MIN_DUTY) *
                ((min(absA, TILT_MAX_DEG) - TILT_DEADZONE_DEG) / (TILT_MAX_DEG - TILT_DEADZONE_DEG))
            client.setTilt(dir, duty)
            tiltDirShown = dir
            showTilt("наклон: ${if (dir > 0) "вверх" else "вниз"} ${(duty * 100).roundToInt()}%")
        }

        override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(buildUi())

        client = EspClient(
            host = { hostEdit.text.toString().trim().ifEmpty { DEFAULT_HOST } },
            onLog = { setStatus(it) },
        )
        client.refreshMaxSpeed()

        sensorManager = getSystemService(SENSOR_SERVICE) as SensorManager
        accelSensor = sensorManager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER)
        if (accelSensor == null) {
            tiltBtn.isEnabled = false
            tiltBtn.text = "НАКЛОН: нет датчика"
        }

        tts = TextToSpeech(this) { status ->
            if (status == TextToSpeech.SUCCESS) {
                tts?.language = Locale("ru", "RU")
                // Своя озвучка идёт из динамика в микрофон: пока она звучит,
                // распознанные слова не выполняем, иначе телефон сам себе даёт команды.
                tts?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        ttsMuteUntil = Long.MAX_VALUE
                    }
                    override fun onDone(utteranceId: String?) {
                        ttsMuteUntil = SystemClock.uptimeMillis() + TTS_TAIL_MS
                    }
                    override fun onError(utteranceId: String?) {
                        ttsMuteUntil = SystemClock.uptimeMillis() + TTS_TAIL_MS
                    }
                })
            }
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

        // Тип машины, на которую работает пульт: гидра, механика или РГМ.
        // Приходит из ESP (/machine) — ESP спрашивает пульт при подключении.
        machineView = TextView(this).apply {
            text = "Тип машины: —"
            textSize = 18f
            setPadding(0, 6, 0, 2)
            setTextColor(0xFF9E9E9E.toInt())
        }
        root.addView(machineView)
        // Сменили адрес — сразу переспросить тип у нового ESP.
        hostEdit.setOnFocusChangeListener { _, hasFocus ->
            if (!hasFocus) lastMachinePoll = 0L
        }

        statusView = TextView(this).apply {
            text = "загрузка…"
            textSize = 15f
            setPadding(0, 8, 0, 8)
        }
        root.addView(statusView, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))

        // Индикация принятой команды: зелёная полоса вместо голосового подтверждения.
        cmdView = TextView(this).apply {
            textSize = 16f
            setTextColor(0xFFFFFFFF.toInt())
            gravity = android.view.Gravity.CENTER
            setPadding(12, 12, 12, 12)
            setBackgroundColor(0xFF2E7D32.toInt())
            visibility = android.view.View.INVISIBLE
        }
        root.addView(cmdView, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            topMargin = (8 * resources.displayMetrics.density).toInt()
            bottomMargin = (8 * resources.displayMetrics.density).toInt()
        })

        // Живые показания с ESP (/data): L — перемещение, F — сила, D — деформация.
        valuesView = TextView(this).apply {
            text = "L, мм: —\nF, Н: —\nD, %: —"
            textSize = 15f
            setPadding(0, 4, 0, 4)
        }
        root.addView(valuesView)

        // Кнопки команд: по одной на действие, сетка в два столбца без прокрутки.
        val density = resources.displayMetrics.density
        for (row in VoiceCommand.BUTTONS.chunked(2)) {
            val rowView = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
            for ((phrase, action) in row) {
                rowView.addView(Button(this).apply {
                    text = phrase
                    textSize = 15f
                    isAllCaps = false
                    setOnClickListener { runAction(action) }
                }, LinearLayout.LayoutParams(0, (38 * density).toInt(), 1f).apply {
                    setMargins((2 * density).toInt(), (2 * density).toInt(),
                        (2 * density).toInt(), (2 * density).toInt())
                })
            }
            if (row.size == 1) {
                // Пустая ячейка, чтобы одинокая кнопка занимала половину строки.
                rowView.addView(LinearLayout(this), LinearLayout.LayoutParams(0, 1, 1f))
            }
            root.addView(rowView)
        }

        // Управление наклоном: включается кнопкой, положение в момент включения — «ровно».
        tiltBtn = Button(this).apply {
            text = "НАКЛОН: ВЫКЛ"
            textSize = 17f
            isAllCaps = false
            setOnClickListener { if (tiltEnabled) disableTilt() else enableTilt() }
        }
        root.addView(tiltBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, (44 * density).toInt()).apply {
            topMargin = (4 * density).toInt()
        })

        tiltInfoView = TextView(this).apply {
            text = "наклон: выкл"
            textSize = 14f
            setPadding(0, 2, 0, 2)
        }
        root.addView(tiltInfoView)

        val stopBtn = Button(this).apply {
            text = "СТОП"
            textSize = 22f
            setTextColor(0xFFFFFFFF.toInt())
            setBackgroundColor(0xFFB00020.toInt())
            setOnClickListener {
                disableTilt()
                client.stopHold("кнопка СТОП")
            }
        }
        root.addView(stopBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 150).apply {
            topMargin = 8
        })
        return root
    }

    private fun enableTilt() {
        if (accelSensor == null) {
            setStatus("нет датчика наклона")
            return
        }
        tiltEnabled = true
        client.refreshMaxSpeed()
        tiltSmoothInit = false
        tiltNeutralSet = false
        tiltDirShown = 0
        sensorManager.registerListener(tiltListener, accelSensor, SensorManager.SENSOR_DELAY_GAME)
        tiltBtn.text = "НАКЛОН: ВКЛ"
        tiltBtn.setBackgroundColor(0xFF2E7D32.toInt())
        tiltBtn.setTextColor(0xFFFFFFFF.toInt())
        showTilt("наклон: держите как сейчас — это «ровно»")
        setStatus("наклон включён: верх телефона вниз — вниз, вверх — вверх")
    }

    private fun disableTilt() {
        if (!tiltEnabled) return
        tiltEnabled = false
        sensorManager.unregisterListener(tiltListener)
        client.stopTilt()
        tiltDirShown = 0
        tiltBtn.text = "НАКЛОН: ВЫКЛ"
        tiltBtn.setBackgroundColor(0xFFE0E0E0.toInt())
        tiltBtn.setTextColor(0xFF000000.toInt())
        showTilt("наклон: выкл")
    }

    private fun showTilt(text: String) {
        if (text == tiltLabel) return
        tiltLabel = text
        tiltInfoView.text = text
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
                modelReady = true
                startListening()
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
        if (grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED) {
            setStatus("микрофон разрешён")
            startListening()
        } else {
            setStatus("нужно разрешение на микрофон")
        }
    }

    /** Постоянное прослушивание: без кнопки, пока приложение на экране. */
    private fun startListening() {
        val m = model
        if (m == null || !modelReady || !resumed || listening) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            setStatus("нужно разрешение на микрофон")
            return
        }
        val rec = try {
            Recognizer(m, SAMPLE_RATE.toFloat(), JSONArray(VoiceCommand.GRAMMAR).toString())
        } catch (e: Exception) {
            setStatus("ошибка распознавателя: ${e.message}")
            return
        }
        listening = true
        setStatus("слушаю: скажите «${VoiceCommand.WAKE_WORD}» — после этого 30 с команды без него, «стоп» — всегда")
        Thread { listenLoop(rec) }.start()
    }

    private fun stopListening() {
        if (!listening) return
        listening = false
        setStatus("голос: выкл")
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
        val buf = ByteArray(640)  // 20 мс при 16 кГц, 16 бит: меньше задержка подачи в Vosk
        try {
            audio.startRecording()
            while (listening) {
                val n = audio.read(buf, 0, buf.size)
                if (n > 0 && rec.acceptWaveForm(buf, n)) handleResult(rec.result)
            }
        } catch (e: Exception) {
            setStatus("ошибка записи: ${e.message}")
        } finally {
            runCatching { audio.stop() }
            audio.release()
            rec.close()
            // Ошибка микрофона/распознавателя не должна навсегда выключать голос.
            if (listening) {
                listening = false
                main.postDelayed({ startListening() }, RESTART_DELAY_MS)
            }
        }
    }

    private fun handleResult(resJson: String) {
        val text = JSONObject(resJson).optString("text", "").trim()
        if (text.isEmpty()) return  // тишина и шум — не ошибка
        if (SystemClock.uptimeMillis() < ttsMuteUntil) {
            Log.i(TAG, "пропущено (озвучка): $text")
            return
        }
        Log.i(TAG, "распознано: $text")
        main.post {
            val parsed = VoiceCommand.parse(text)
            if (parsed.wake) armVoice()  // «маруся» включает голос на 30 с
            // Без «маруси» и без активного таймера проходит только «стоп».
            val allowed = parsed.actions.filter {
                voiceArmed || it is VoiceCommand.Action.Stop
            }
            if (allowed.isEmpty()) {
                if (parsed.wake) {
                    showCommand("${VoiceCommand.WAKE_WORD} — голос включён на 30 с")
                } else {
                    showCommand("«$text» — сначала скажите «${VoiceCommand.WAKE_WORD}»", ok = false)
                }
                return@post
            }
            // Все команды фразы выполняются сразу, без задержки: ход
            // стартует, и «быстрее»/«медленнее» меняет скорость на ходу.
            for (a in allowed) {
                if (voiceArmed) armVoice()  // каждая команда перезапускает 30 с
                runAction(a, text)
            }
        }
    }

    /** Включить/продлить голосовое управление на VOICE_ACTIVE_MS. */
    private fun armVoice() {
        voiceArmed = true
        main.removeCallbacks(voiceOff)
        main.postDelayed(voiceOff, VOICE_ACTIVE_MS)
        setStatus("голос активен — говорите команды без «${VoiceCommand.WAKE_WORD}»")
    }

    /** Выключить голосовое управление (уход в фон, истечение таймера). */
    private fun disarmVoice() {
        voiceArmed = false
        main.removeCallbacks(voiceOff)
    }

    /** Полоса под статусом: принятая команда и что сделано. */
    private fun showCommand(text: String, ok: Boolean = true) {
        cmdView.text = text
        cmdView.setBackgroundColor(if (ok) 0xFF2E7D32.toInt() else 0xFFB00020.toInt())
        cmdView.visibility = android.view.View.VISIBLE
    }

    private fun runAction(a: VoiceCommand.Action, heard: String? = null) {
        Log.i(TAG, "действие: $a")
        disableTilt()  // любая команда/кнопка выключает наклон
        val prefix = if (heard != null) "«$heard» → " else ""
        when (a) {
            // Команды не озвучиваются: телефон молчит, чтобы TTS не забивал
            // эфир и распознаватель не ловил собственную озвучку.
            is VoiceCommand.Action.Stop -> {
                client.stopHold("стоп")
                showCommand("${prefix}стоп")
            }
            is VoiceCommand.Action.Hold -> {
                client.startHold(a.dir)
                showCommand("$prefix${if (a.dir > 0) "вверх" else "вниз"}, " +
                    "${EspClient.fmtSpeed(client.currentHoldSpeed())} мм/с")
            }
            is VoiceCommand.Action.Faster ->
                showCommand("${prefix}скорость ${EspClient.fmtSpeed(client.adjustHoldSpeed(+1))} мм/с")
            is VoiceCommand.Action.Slower ->
                showCommand("${prefix}скорость ${EspClient.fmtSpeed(client.adjustHoldSpeed(-1))} мм/с")
            is VoiceCommand.Action.Get -> {
                showCommand("$prefix${a.path}")
                client.get(a.path) { resp ->
                    when {
                        resp.startsWith(NO_LINK) -> speak("нет связи с пультом")
                        a.path == "/data" -> speakData(resp)
                    }
                }
            }
        }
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
        val t = tts ?: return
        ttsMuteUntil = Long.MAX_VALUE
        if (t.speak(text, TextToSpeech.QUEUE_FLUSH, null, "pult-voice") != TextToSpeech.SUCCESS) {
            ttsMuteUntil = 0L
        }
    }

    private fun setStatus(text: String) {
        if (Looper.myLooper() == Looper.getMainLooper()) statusView.text = text
        else main.post { statusView.text = text }
    }

    override fun onResume() {
        super.onResume()
        resumed = true
        lastMachinePoll = 0L  // при возврате на экран тип спрашиваем сразу
        main.removeCallbacks(pollRunnable)
        main.post(pollRunnable)
        startListening()
    }

    override fun onPause() {
        resumed = false
        disarmVoice()
        stopListening()
        disableTilt()
        main.removeCallbacks(pollRunnable)
        super.onPause()
    }

    /** Опросить /data и показать L, F, D цифрами; без записи в строку статуса. */
    private fun pollData() {
        if (!pollInFlight.compareAndSet(false, true)) return
        client.get("/data", log = false) { resp ->
            pollInFlight.set(false)
            showValues(resp)
        }
    }

    /** Спросить у ESP тип машины (1 — гидра, 2 — механика, 3 — РГМ). */
    private fun refreshMachine() {
        client.get("/machine", log = false) { resp -> showMachine(resp) }
    }

    /**
     * Ответ /machine: «1 гидра» / «0 неизвестно». «0» — ESP ещё не получил
     * ответ от пульта (спрашивает при каждом подключении); нечисловой ответ
     * (нет связи, страница старой прошивки) показываем прочерком.
     */
    private fun showMachine(resp: String) {
        val p = resp.trim().split(" ", limit = 2)
        val code = p.getOrNull(0)?.toIntOrNull()
        val name = p.getOrNull(1)?.trim().orEmpty()
        when {
            code != null && code in 1..3 -> {
                machineView.text = "Тип машины: $name ($code)"
                machineView.setTextColor(0xFF000000.toInt())
            }
            code == 0 -> {
                machineView.text = "Тип машины: определяется…"
                machineView.setTextColor(0xFF9E9E9E.toInt())
            }
            else -> {
                machineView.text = "Тип машины: —"
                machineView.setTextColor(0xFF9E9E9E.toInt())
            }
        }
    }

    private fun showValues(resp: String) {
        val p = resp.trim().split(" ")
        val live = p.size >= 5 && p[0] == "live"
        valuesView.text = if (live) {
            "L, мм: ${p[1]}\nF, Н: ${p[2]}\nD, %: ${p[3]}"
        } else {
            "L, мм: —\nF, Н: —\nD, %: —"
        }
        valuesView.setTextColor(if (live) 0xFF000000.toInt() else 0xFF9E9E9E.toInt())
    }

    override fun onDestroy() {
        disableTilt()
        main.removeCallbacks(pollRunnable)
        resumed = false
        listening = false
        disarmVoice()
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
        private const val POLL_MS = 400L

        /** Как часто переспрашивать тип машины (/machine), мс. */
        private const val MACHINE_POLL_MS = 3000L
        private const val RESTART_DELAY_MS = 500L

        /** Сколько действует «маруся» после слова или последней команды. */
        private const val VOICE_ACTIVE_MS = 30_000L
        /** Сколько после конца озвучки не слушать её хвост. */
        private const val TTS_TAIL_MS = 600L

        /** Наклон: мёртвая зона и угол полной скорости, градусы от «ровно». */
        private const val TILT_DEADZONE_DEG = 3f
        private const val TILT_MAX_DEG = 12f
        private const val TILT_SMOOTH = 0.3f
        private const val TILT_MIN_DUTY = 0.08f

    }
}
