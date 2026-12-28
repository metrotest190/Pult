package ru.pult.voice

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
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
import android.speech.tts.Voice
import android.text.InputType
import android.util.Log
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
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
 * (VoiceCommand.GRAMMAR), команды уходят на ESP по постоянному WebSocket,
 * а при недоступности канала — обычными HTTP-запросами, как со страницы
 * пульта. L/F/D приходят push-кадрами сразу после телеметрии пульта.
 * Плюс управление наклоном: верх телефона вниз —
 * траверса вниз, вверх — вверх, скорость зависит от угла наклона.
 * Вторая страница «Показания» показывает L индикатором уровня и F стрелочной шкалой.
 */
class MainActivity : Activity() {

    private lateinit var hostEdit: EditText
    private lateinit var machineView: TextView
    private lateinit var statusView: TextView
    private lateinit var cmdView: TextView
    private lateinit var valuesView: TextView
    private lateinit var tiltBtn: Button
    private lateinit var tiltInfoView: TextView
    private lateinit var mainPage: LinearLayout
    private lateinit var gaugesPage: LinearLayout
    private lateinit var levelL: LevelIndicatorView
    private lateinit var gaugeF: GaugeView
    private var showingGauges = false
    private var lastValuesAt = 0L
    private lateinit var client: EspClient
    private val pollInFlight = AtomicBoolean(false)
    private var lastMachinePoll = 0L
    private val pollRunnable = object : Runnable {
        override fun run() {
            // Пока WebSocket даёт свежие push-кадры L/F/D, HTTP /data не нужен;
            // при обрыве или паузе канала опрос продолжает работать как раньше.
            val streaming = client.isTelemetryStreaming()
            if (!streaming) pollData()
            // Тип машины спрашиваем реже, чем /data: он меняется только при
            // замене пульта, а каждый вопрос — кадр на полудуплексную шину.
            val now = SystemClock.uptimeMillis()
            if (now - lastMachinePoll >= MACHINE_POLL_MS) {
                lastMachinePoll = now
                refreshMachine()
            }
            // Без push-канала опрашиваем /data чаще (200 мс), чтобы показания
            // не отставали; при активном WebSocket /data не нужен.
            main.postDelayed(this, if (streaming) POLL_MS else FALLBACK_POLL_MS)
        }
    }
    private var tts: TextToSpeech? = null
    /** Голоса TTS для шуток: мужской и женский; null — голос движка по умолчанию. */
    private var maleVoice: Voice? = null
    private var femaleVoice: Voice? = null
    /** Высота тона для мужского голоса: ниже 1.0, если отдельного мужского голоса нет. */
    private var malePitch = 1f
    /** Сколько раз услышали чистое «маруся»; каждый второй раз — шутка. */
    private var wakeCount = 0
    /** Следующая шутка из VoiceCommand.WAKE_JOKES. */
    private var jokeIndex = 0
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
            onData = { showValues(it) },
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
                pickVoices()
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

    /**
     * Выбрать мужской и женский русские голоса движка. У Google TTS мужские
     * коды русских голосов — ru-ru-x-rud и ru-ru-x-ruf, женские — ru-ru-x-dfc,
     * ru-ru-x-ruc, ru-ru-x-rue; служебный ru-RU-language не берём.
     * Если мужского голоса нет, берём женский и понижаем тон в speak().
     * Сеть не нужна: предпочитаем локальные голоса.
     */
    private fun pickVoices() {
        val t = tts ?: return
        val ruAll = t.voices.orEmpty().filter { it.locale.language == "ru" }
        val ruLocal = ruAll.filter { !it.isNetworkConnectionRequired }.ifEmpty { ruAll }
        Log.i(TAG, "TTS голоса ru: " + ruAll.joinToString { it.name })
        if (ruLocal.isEmpty()) return
        val male = ruLocal.firstOrNull { v ->
            listOf("-rud", "-ruf").any { v.name.contains(it) } ||
                Regex("(^|[-_ ])male($|[-_ ])").containsMatchIn(v.name.lowercase())
        }
        val female = ruLocal.firstOrNull { v ->
            listOf("-dfc", "-ruc", "-rue").any { v.name.contains(it) }
        } ?: ruLocal.firstOrNull { v -> v == t.defaultVoice && v.name != "ru-RU-language" }
            ?: ruLocal.first()
        femaleVoice = female
        maleVoice = male
        malePitch = if (male != null) 1f else MALE_FALLBACK_PITCH
        Log.i(TAG, "TTS голоса: женский=${female.name}, мужской=${male?.name ?: "нет, тон x$MALE_FALLBACK_PITCH"}")
    }

    private fun buildUi(): FrameLayout {
        val density = resources.displayMetrics.density
        val container = FrameLayout(this)
        val main = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(28, 28, 28, 28)
        }
        mainPage = main
        main.addView(TextView(this).apply {
            text = "ESP, адрес:"
            textSize = 14f
        })
        hostEdit = EditText(this).apply {
            setText(DEFAULT_HOST)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            textSize = 18f
        }
        main.addView(hostEdit)

        // Тип машины, на которую работает пульт: гидра, механика или РГМ.
        // Приходит из ESP (/machine) — ESP спрашивает пульт при подключении.
        machineView = TextView(this).apply {
            text = "Тип машины: —"
            textSize = 18f
            setPadding(0, 6, 0, 2)
            setTextColor(0xFF9E9E9E.toInt())
        }
        main.addView(machineView)
        // Сменили адрес — сразу переспросить тип у нового ESP.
        hostEdit.setOnFocusChangeListener { _, hasFocus ->
            if (!hasFocus) {
                lastMachinePoll = 0L
                if (::client.isInitialized) client.onHostChanged()
            }
        }

        statusView = TextView(this).apply {
            text = "загрузка…"
            textSize = 15f
            setPadding(0, 8, 0, 8)
        }
        main.addView(statusView, LinearLayout.LayoutParams(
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
        main.addView(cmdView, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            topMargin = (8 * resources.displayMetrics.density).toInt()
            bottomMargin = (8 * resources.displayMetrics.density).toInt()
        })

        // Живые показания с ESP (/data): L — перемещение, F — сила, D — деформация.
        // Рядом кнопка второй страницы со стрелочными индикаторами L и F.
        val valuesRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        valuesView = TextView(this).apply {
            text = String.format(Locale.US, "L, мм: %9s\nF, Н:  %9s\nD, %%:  %9s", "—", "—", "—")
            textSize = 15f
            typeface = Typeface.MONOSPACE
            setPadding(0, 4, 0, 4)
        }
        valuesRow.addView(valuesView, LinearLayout.LayoutParams(
            0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        valuesRow.addView(Button(this).apply {
            text = "Показания →"
            textSize = 14f
            isAllCaps = false
            setOnClickListener { showPage(true) }
        }, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT, (44 * density).toInt()))
        main.addView(valuesRow)

        // Кнопки команд: по одной на действие, сетка в два столбца без прокрутки.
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
            main.addView(rowView)
        }

        // Управление наклоном: включается кнопкой, положение в момент включения — «ровно».
        tiltBtn = Button(this).apply {
            text = "НАКЛОН: ВЫКЛ"
            textSize = 17f
            isAllCaps = false
            setOnClickListener { if (tiltEnabled) disableTilt() else enableTilt() }
        }
        main.addView(tiltBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, (44 * density).toInt()).apply {
            topMargin = (4 * density).toInt()
        })

        tiltInfoView = TextView(this).apply {
            text = "наклон: выкл"
            textSize = 14f
            setPadding(0, 2, 0, 2)
        }
        main.addView(tiltInfoView)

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
        main.addView(stopBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 150).apply {
            topMargin = 8
        })

        // Вторая страница: индикатор уровня L и стрелочная шкала F.
        gaugesPage = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding((20 * density).toInt(), (16 * density).toInt(),
                (20 * density).toInt(), (16 * density).toInt())
            setBackgroundColor(0xFFFFFFFF.toInt())
            visibility = View.GONE
        }
        val topRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        topRow.addView(Button(this).apply {
            text = "← Управление"
            textSize = 15f
            isAllCaps = false
            setOnClickListener { showPage(false) }
        }, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT, (44 * density).toInt()))
        topRow.addView(TextView(this).apply {
            text = "Показания"
            textSize = 20f
            gravity = Gravity.CENTER
            setTextColor(0xFF000000.toInt())
        }, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        gaugesPage.addView(topRow)

        levelL = LevelIndicatorView(this).apply {
            configure(
                minValue = -300f, maxValue = 300f,
                title = "ПЕРЕМЕЩЕНИЕ L",
                label = "L", unit = "мм",
                accentColor = 0xFF1B5E9B.toInt(),
                valueDecimals = 1,
            )
            background = gaugeCard(0xFFF3E8D5.toInt(), density, 0xFFD6BE96.toInt())
        }
        gaugeF = GaugeView(this).apply {
            configure(
                minValue = -150f, maxValue = 150f,
                startAngle = 135f, sweepAngle = 270f,
                title = "СИЛА",
                label = "F", unit = "мН",
                accentColor = 0xFFB5470B.toInt(),
                tickCount = 6, labelDecimals = 0, valueDecimals = 1,
            )
            background = gaugeCard(0xFFF3E8D5.toInt(), density, 0xFFD6BE96.toInt())
        }
        gaugesPage.addView(levelL, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f).apply {
            setMargins(0, (8 * density).toInt(), 0, (6 * density).toInt())
        })
        gaugesPage.addView(gaugeF, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f).apply {
            setMargins(0, (6 * density).toInt(), 0, (4 * density).toInt())
        })

        container.addView(main, FrameLayout.LayoutParams(
            FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        container.addView(gaugesPage, FrameLayout.LayoutParams(
            FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        return container
    }

    private fun gaugeCard(
        color: Int,
        density: Float,
        strokeColor: Int = 0xFFDDE3EA.toInt(),
    ): GradientDrawable = GradientDrawable().apply {
        setColor(color)
        cornerRadius = 18f * density
        setStroke((1f * density).toInt(), strokeColor)
    }

    private fun showPage(gauges: Boolean) {
        if (showingGauges == gauges) return
        showingGauges = gauges
        if (gauges) disableTilt()
        mainPage.visibility = if (gauges) View.GONE else View.VISIBLE
        gaugesPage.visibility = if (gauges) View.VISIBLE else View.GONE
    }

    @Suppress("DEPRECATION")
    override fun onBackPressed() {
        if (showingGauges) showPage(false) else super.onBackPressed()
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
        val norm = AudioNormalizer()
        // VAD отсекает тишину и шум до Vosk; без модели звук идёт как раньше.
        val gate = SileroVad.create(this)?.let { vad ->
            Log.i(TAG, "VAD: Silero включён")
            SpeechGate(vad)
        }
        var lastGainLog = 0L
        try {
            audio.startRecording()
            while (listening) {
                val n = audio.read(buf, 0, buf.size)
                if (n > 0) {
                    val g = norm.process(buf, n)
                    // Усиление менялось заметно — показать уровень в логе.
                    val now = SystemClock.uptimeMillis()
                    if (g > 1.05f && now - lastGainLog > 2000L) {
                        lastGainLog = now
                        Log.i(TAG, "громкость: усиление x${String.format(Locale.US, "%.1f", g)}")
                    }
                    if (gate != null) {
                        gate.process(buf, n,
                            onFrame = { fb, fl ->
                                if (rec.acceptWaveForm(fb, fl)) handleResult(rec.result)
                            },
                            // Конец речи: забрать остаток фразы и сбросить Vosk,
                            // чтобы обрывки между командами не склеивались.
                            onSpeechEnd = {
                                val partial = rec.partialResult
                                val fin = rec.finalResult
                                // Если Vosk не завершил фразу, но в частичном
                                // результате есть слова — не теряем команду
                                // (особенно «стоп» в шуме).
                                val finText = JSONObject(fin).optString("text", "").trim()
                                val partialText = JSONObject(partial).optString("text", "").trim()
                                val text = if (finText.isEmpty() && partialText.isNotEmpty()) partialText else finText
                                Log.i(TAG, "VAD: конец речи, кадров ${gate.speechFrames}, " +
                                    "p=${String.format(Locale.US, "%.2f", gate.speechMaxProb)}, " +
                                    "текст: ${text.ifEmpty { "—" }}")
                                handleResult(if (finText.isEmpty() && partialText.isNotEmpty()) partial else fin)
                            })
                    } else if (rec.acceptWaveForm(buf, n)) {
                        handleResult(rec.result)
                    }
                }
            }
        } catch (e: Exception) {
            setStatus("ошибка записи: ${e.message}")
        } finally {
            norm.reset()
            runCatching { gate?.close() }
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
            // Чистое «маруся» без команды: каждый второй раз телефон отвечает
            // шуткой из списка, голос — по полу шутки. Голос при этом всё равно включён.
            if (parsed.wake && parsed.actions.isEmpty()) {
                wakeCount++
                if (wakeCount % 2 == 0) {
                    val joke = VoiceCommand.WAKE_JOKES[jokeIndex % VoiceCommand.WAKE_JOKES.size]
                    jokeIndex++
                    Log.i(TAG, "шутка (${joke.gender}): ${joke.text}")
                    showCommand("«$text» → ${joke.text}")
                    speak(joke.text, joke.gender)
                    return@post
                }
            }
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

    private fun speak(text: String, gender: VoiceCommand.Gender = VoiceCommand.Gender.FEMALE) {
        val t = tts ?: return
        ttsMuteUntil = Long.MAX_VALUE
        // Голос и тон под пол шутки; если движок не принял голос, остаётся текущий.
        val male = gender == VoiceCommand.Gender.MALE
        val voice = if (male) maleVoice else femaleVoice
        if (voice != null) t.setVoice(voice)
        t.setPitch(if (male) malePitch else 1f)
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

    /** Резервный опрос /data по HTTP, когда WebSocket не даёт свежих кадров. */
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
        // Показания приходят ~24 раза в секунду; на экране обновляем не чаще
        // раза в секунду, иначе цифры не прочитать.
        val now = SystemClock.uptimeMillis()
        if (now - lastValuesAt < VALUES_REFRESH_MS) return
        lastValuesAt = now
        val p = resp.trim().split(" ")
        val live = p.size >= 5 && p[0] == "live"
        val l = if (live) p[1].toFloatOrNull() else null
        val f = if (live) p[2].toFloatOrNull() else null
        val d = if (live) p[3].toFloatOrNull() else null
        // На индикаторе L знак инвертирован: перемещение вверх показывается
        // как плюс. В текстовой строке и на ESP значение остаётся прежним.
        levelL.setValue(l?.let { -it })
        // ESP отдаёт F в ньютонах; на шкале силы удобнее миллиньютоны.
        gaugeF.setValue(f?.let { it * 1000f })
        val ok = l != null && f != null && d != null
        // Моноширинный шрифт и поля постоянной ширины: буквы и цифры
        // остаются на своих местах в строке.
        valuesView.text = if (ok) {
            String.format(Locale.US, "L, мм: %9.3f\nF, Н:  %9.3f\nD, %%:  %9.3f", l, f, d)
        } else {
            String.format(Locale.US, "L, мм: %9s\nF, Н:  %9s\nD, %%:  %9s", "—", "—", "—")
        }
        valuesView.setTextColor(if (ok) 0xFF000000.toInt() else 0xFF9E9E9E.toInt())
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

        /** Резервный HTTP-опрос /data, когда WebSocket не даёт свежих кадров. */
        private const val FALLBACK_POLL_MS = 200L

        /** Как часто обновлять показания L/F/D на экране, мс. */
        private const val VALUES_REFRESH_MS = 1000L

        /** Как часто переспрашивать тип машины (/machine), мс. */
        private const val MACHINE_POLL_MS = 3000L
        private const val RESTART_DELAY_MS = 500L

        /** Сколько действует «маруся» после слова или последней команды. */
        private const val VOICE_ACTIVE_MS = 30_000L
        /** Сколько после конца озвучки не слушать её хвост. */
        private const val TTS_TAIL_MS = 600L

        /** Тон для «мужского» голоса, если отдельного мужского голоса в движке нет. */
        private const val MALE_FALLBACK_PITCH = 0.65f

        /** Наклон: мёртвая зона и угол полной скорости, градусы от «ровно». */
        private const val TILT_DEADZONE_DEG = 3f
        private const val TILT_MAX_DEG = 12f
        private const val TILT_SMOOTH = 0.3f
        private const val TILT_MIN_DUTY = 0.08f

    }
}
