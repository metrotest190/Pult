package ru.pult.voice

import android.content.Context
import android.util.Log
import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import java.nio.FloatBuffer
import java.nio.LongBuffer

/**
 * Детектор речи Silero VAD (ONNX, офлайн) на кадрах 32 мс.
 *
 * Зачем: нормализация громкости поднимает тихую речь, но не отличает её от
 * шума. VAD отсекает тишину и фон до Vosk: распознаватель получает только
 * речь, поэтому в шуме меньше ложных срабатываний, а между фразами
 * сбрасывается, и обрывки команд не склеиваются.
 *
 * Модель `silero_vad.onnx` лежит в assets (2,2 МБ, MIT, snakers4/silero-vad).
 * Вход модели — окно 512 отсчётов (32 мс при 16 кГц) с контекстом 64 отсчёта
 * от прошлого окна, состояние 2×1×128 и частота 16 кГц. Выход — вероятность
 * речи 0..1. Модель лёгкая: один поток, кадр считается за доли миллисекунды.
 *
 * Если модель не загрузилась или упала, [probability] возвращает 1 (речь):
 * сбой VAD не должен глушить команды, звук просто идёт в Vosk как раньше.
 */
class SileroVad private constructor(
    private val env: OrtEnvironment,
    private val session: OrtSession,
) : AutoCloseable {

    private val srTensor = OnnxTensor.createTensor(
        env, LongBuffer.wrap(longArrayOf(SAMPLE_RATE.toLong())), LongArray(0))
    private val state = FloatArray(STATE_SIZE)
    private val input = FloatArray(CONTEXT_SAMPLES + FRAME_SAMPLES)
    private val context = FloatArray(CONTEXT_SAMPLES)
    private var failed = false

    /** Вероятность речи 0..1 по кадру из [FRAME_SAMPLES] отсчётов. */
    fun probability(frame: ShortArray): Float {
        if (failed) return 1f
        return try {
            System.arraycopy(context, 0, input, 0, CONTEXT_SAMPLES)
            for (i in 0 until FRAME_SAMPLES) input[CONTEXT_SAMPLES + i] = frame[i] / 32768f

            val inputTensor = OnnxTensor.createTensor(
                env, FloatBuffer.wrap(input),
                longArrayOf(1, (CONTEXT_SAMPLES + FRAME_SAMPLES).toLong()))
            val stateTensor = OnnxTensor.createTensor(
                env, FloatBuffer.wrap(state), longArrayOf(2, 1, STATE_DIM.toLong()))
            try {
                session.run(mapOf(
                    "input" to inputTensor,
                    "state" to stateTensor,
                    "sr" to srTensor,
                )).use { res ->
                    val out = res.get("output").get().value as Array<FloatArray>
                    val newState = res.get("stateN").get().value as Array<Array<FloatArray>>
                    var k = 0
                    for (i in 0 until 2) for (j in 0 until STATE_DIM) state[k++] = newState[i][0][j]
                    // Контекст для следующего окна — последние 64 отсчёта кадра.
                    System.arraycopy(input, FRAME_SAMPLES, context, 0, CONTEXT_SAMPLES)
                    out[0][0]
                }
            } finally {
                inputTensor.close()
                stateTensor.close()
            }
        } catch (e: Exception) {
            failed = true
            Log.w(TAG, "VAD сбой (${e.message}) — звук идёт в Vosk без фильтра")
            1f
        }
    }

    override fun close() {
        runCatching { srTensor.close() }
        runCatching { session.close() }
    }

    companion object {
        private const val TAG = "PultVoice"
        private const val MODEL_ASSET = "silero_vad.onnx"
        private const val SAMPLE_RATE = 16000
        private const val CONTEXT_SAMPLES = 64
        private const val STATE_DIM = 128
        private const val STATE_SIZE = 2 * STATE_DIM

        /** Длина кадра VAD: 512 отсчётов = 32 мс при 16 кГц. */
        const val FRAME_SAMPLES = 512

        /** Загрузка модели из assets; null — модель недоступна, VAD выключен. */
        fun create(context: Context): SileroVad? = try {
            val bytes = context.assets.open(MODEL_ASSET).use { it.readBytes() }
            val env = OrtEnvironment.getEnvironment()
            val opts = OrtSession.SessionOptions()
            opts.setIntraOpNumThreads(1)
            SileroVad(env, env.createSession(bytes, opts))
        } catch (e: Throwable) {
            Log.w(TAG, "VAD не загружен (${e.message}) — звук идёт в Vosk без фильтра")
            null
        }
    }
}

/**
 * Ворота речи перед Vosk: копит нормализованный звук в кадры 32 мс, спрашивает
 * Silero VAD и отдаёт в распознаватель только речь.
 *
 *  - Начало речи: вероятность VAD >= [THRESHOLD]. Перед первым кадром речи
 *    отдаётся предзапас [PRE_ROLL_FRAMES] кадров (512 мс): в шуме VAD
 *    срабатывает с задержкой, и 128 мс не хватало — тихое начало «стоп»
 *    обрезалось, и Vosk слышал слово с середины.
 *  - Хвост: после речи ещё [HANGOVER_FRAMES] кадров (512 мс) уходят в Vosk,
 *    чтобы он сам закончил фразу по тишине; потом сбрасывается через
 *    `finalResult` в MainActivity.
 *  - Порог один и невысокий (0.35): на синтетике шум даёт < 0.1, тихая
 *    команда после нормализации — > 0.7. Пропустить «стоп» хуже, чем
 *    пропустить в Vosk лишний шум: грамматика отсеет его сама.
 */
class SpeechGate(private val vad: SileroVad) : AutoCloseable {

    private val frame = ShortArray(SileroVad.FRAME_SAMPLES)
    private val frameBytes = ByteArray(SileroVad.FRAME_SAMPLES * 2)
    private var filled = 0
    private var speaking = false
    private var hangover = 0
    private val preRoll = ArrayDeque<ByteArray>()

    /** Кадров, отданных в Vosk за текущую/последнюю речь, и максимум вероятности VAD. */
    var speechFrames = 0
        private set
    var speechMaxProb = 0f
        private set

    /**
     * Принимает очередную порцию PCM 16-бит моно (20 мс), вызывает [onFrame]
     * для кадров, которые надо отдать в Vosk, и [onSpeechEnd], когда речь
     * закончилась и распознаватель пора сбросить.
     */
    fun process(
        pcm: ByteArray,
        len: Int,
        onFrame: (ByteArray, Int) -> Unit,
        onSpeechEnd: () -> Unit,
    ) {
        var i = 0
        while (i + 1 < len) {
            val lo = pcm[i].toInt() and 0xFF
            val hi = pcm[i + 1].toInt()
            frame[filled++] = ((hi shl 8) or lo).toShort()
            i += 2
            if (filled == frame.size) {
                filled = 0
                processFrame(onFrame, onSpeechEnd)
            }
        }
    }

    private fun processFrame(onFrame: (ByteArray, Int) -> Unit, onSpeechEnd: () -> Unit) {
        for (j in frame.indices) {
            val s = frame[j].toInt()
            frameBytes[j * 2] = (s and 0xFF).toByte()
            frameBytes[j * 2 + 1] = ((s shr 8) and 0xFF).toByte()
        }
        val prob = vad.probability(frame)
        if (!speaking) {
            if (prob >= THRESHOLD) {
                speaking = true
                hangover = HANGOVER_FRAMES
                speechFrames = 0
                speechMaxProb = prob
                for (f in preRoll) {
                    onFrame(f, f.size)
                    speechFrames++
                }
                preRoll.clear()
                onFrame(frameBytes, frameBytes.size)
                speechFrames++
            } else {
                if (preRoll.size >= PRE_ROLL_FRAMES) preRoll.removeFirst()
                preRoll.addLast(frameBytes.copyOf())
            }
        } else {
            if (prob >= THRESHOLD) hangover = HANGOVER_FRAMES else hangover--
            if (prob > speechMaxProb) speechMaxProb = prob
            onFrame(frameBytes, frameBytes.size)
            speechFrames++
            if (hangover <= 0) {
                speaking = false
                preRoll.clear()
                onSpeechEnd()
            }
        }
    }

    override fun close() {
        vad.close()
    }

    private companion object {
        /** Порог вероятности речи для входа и удержания (ниже — чувствительнее). */
        const val THRESHOLD = 0.25f

        /** Хвост тишины после речи, кадров по 32 мс (16 = 512 мс). */
        const val HANGOVER_FRAMES = 16

        /** Предзапас перед началом речи, кадров по 32 мс (16 = 512 мс). */
        const val PRE_ROLL_FRAMES = 16
    }
}
