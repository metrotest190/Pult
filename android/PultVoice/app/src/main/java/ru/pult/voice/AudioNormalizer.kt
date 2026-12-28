package ru.pult.voice

import kotlin.math.abs
import kotlin.math.min

/**
 * Нормализация громкости микрофона перед распознаванием.
 *
 * Vosk заметно теряет на тихой речи: в бенчмарке TinyASR на 240 голосовых
 * командах 21 запись вернула пустой ответ, и после выравнивания пика к
 * -3 дБFS ошибок стало меньше (22.15% -> 17.48% WER). Здесь тот же приём,
 * но без тяжёлого AGC: пиковый детектор с целевым уровнем и шумовым полом.
 *
 * Почему нужен шумовой пол, а не просто порог: абсолютный порог не может
 * одновременно пропустить тихую речь и не усилить фоновый шум. Пол
 * оценивается квантилем пиков за окно WINDOW_BLOCKS блоков — это уровень
 * тишины в комнате. Экспоненциальное среднее для этого не годится: оно
 * догоняет уровень самой речи, и через несколько секунд тихая речь
 * считается шумом.
 *
 * Как работает:
 *  - пик блока (20 мс) пишется в кольцевое окно и сравнивается со
 *    скользящим пиком речи;
 *  - скользящий пик растёт мгновенно и падает за RELEASE_MS, поэтому
 *    одиночный щелчок не задирает уровень надолго;
 *  - шумовой пол = FLOOR_PERCENTILE-й перцентиль пиков за окно, пересчёт
 *    раз в PERCENTILE_EVERY блоков;
 *  - усиление = TARGET_PEAK / пик речи, но не больше MAX_GAIN и не меньше 1
 *    (громкий сигнал не ослабляем);
 *  - если пик речи не превышает пол в SNR_FACTOR раза — это шум, усиления
 *    нет. Переход к усилению плавный, чтобы не щёлкать на границах фраз.
 *
 * Ограничение: без детектора речи (VAD) непрерывная тихая речь без пауз
 * похожа на шум, и пол её не поднимет. Реальная речь модулируется слогами
 * и паузами, поэтому квантиль её пропускает.
 *
 * Уровень считается по сырому сигналу до применения усиления, иначе
 * усиленный пик сам себе поднимет цель и усиление свалится к единице.
 */
class AudioNormalizer(
    private val targetPeak: Float = 0.70f,   // -3 дБFS
    private val maxGain: Float = 16.0f,      // +24 дБ, не больше
    private val snrFactor: Float = 2.5f,     // во сколько раз речь выше пола
    private val floorPercentile: Int = 15,   // перцентиль пиков за окно — уровень тишины
    private val releaseMs: Float = 800f,     // спад пика речи, мс
    private val blockMs: Float = 20f,        // длина блока: 640 байт = 320 отсчётов
) {

    private val windowBlocks = (WINDOW_SECONDS * 1000 / blockMs).toInt()  // 8 с
    private val window = FloatArray(windowBlocks)
    private val scratch = FloatArray(windowBlocks)
    private var windowPos = 0
    private var windowFilled = 0
    private var sincePercentile = 0

    private var speechPeak = 0f   // скользящий пик речи, 0..1
    private var floor = 0f        // шумовой пол, 0..1
    private var gain = 1f         // текущее усиление, 1..maxGain
    private var primed = false    // первый блок уже задал уровень

    /**
     * Усиливает PCM 16-бит моно на месте. [len] — число байт (чётное).
     * Возвращает текущее усиление — для отладки и статуса.
     */
    fun process(buf: ByteArray, len: Int): Float {
        val samples = len / 2
        if (samples <= 0) return gain

        // 1. Пик блока по сырому сигналу.
        var absPeak = 0
        for (i in 0 until samples) {
            val lo = buf[i * 2].toInt() and 0xFF
            val hi = buf[i * 2 + 1].toInt()
            val s = (hi shl 8) or lo
            val a = if (s == -32768) 32767 else abs(s)
            if (a > absPeak) absPeak = a
        }
        val cur = absPeak / 32768f

        if (!primed) {
            primed = true
            speechPeak = cur
            return gain
        }

        // 2. Кольцевое окно пиков и квантильный пол.
        window[windowPos] = cur
        windowPos = (windowPos + 1) % windowBlocks
        if (windowFilled < windowBlocks) windowFilled++
        if (++sincePercentile >= PERCENTILE_EVERY) {
            sincePercentile = 0
            recalcFloor()
        }

        // 3. Скользящий пик речи: attack быстрый, release медленный.
        val releaseAlpha = min(1f, blockMs / releaseMs)
        speechPeak = if (cur > speechPeak) cur
                     else speechPeak + (cur - speechPeak) * releaseAlpha

        // 4. Усиление: только вверх, с ограничением и порогом по шумовому полу.
        // Пока окно не заполнено хотя бы на WARMUP_FRACTION, ничего не трогаем:
        // пол ещё не отражает тишину в комнате.
        val want = if (windowFilled < windowBlocks * WARMUP_FRACTION) 1f
                   else {
                       // Пол не может быть нулевым: в идеальной тишине квантиль
                       // даёт 0, и тогда тихая команда не усилилась бы вовсе.
                       val floorNow = if (floor > MIN_FLOOR) floor else MIN_FLOOR
                       val threshold = floorNow * snrFactor
                       val raw = (targetPeak / speechPeak).coerceIn(1f, maxGain)
                       // 0 при пороге, 1 когда пик вдвое выше порога: без щелчков.
                       val boost = ((speechPeak / threshold - 1f) / 2f).coerceIn(0f, 1f)
                       1f + (raw - 1f) * boost
                   }
        gain += (want - gain) * 0.2f
        if (gain < 1f) gain = 1f

        // 5. Применение с защитой от клиппинга.
        val g = gain
        if (g > 1.001f) {
            for (i in 0 until samples) {
                val lo = buf[i * 2].toInt() and 0xFF
                val hi = buf[i * 2 + 1].toInt()
                val c = clip(((hi shl 8) or lo) * g)
                buf[i * 2] = (c and 0xFF).toByte()
                buf[i * 2 + 1] = ((c shr 8) and 0xFF).toByte()
            }
        }
        return gain
    }

    /** Пол = квантиль пиков за окно. Считается не каждый блок, а раз в PERCENTILE_EVERY. */
    private fun recalcFloor() {
        if (windowFilled <= 0) return
        System.arraycopy(window, 0, scratch, 0, windowFilled)
        scratch.sort()
        val idx = (windowFilled * floorPercentile / 100).coerceIn(0, windowFilled - 1)
        floor = scratch[idx]
    }

    /** Сброс состояния — при перезапуске прослушивания. */
    fun reset() {
        windowPos = 0
        windowFilled = 0
        sincePercentile = 0
        speechPeak = 0f
        floor = 0f
        gain = 1f
        primed = false
    }

    /** Значение в диапазон int16, чтобы усиление не давало переполнения. */
    private fun clip(v: Float): Int = when {
        v > 32767f -> 32767
        v < -32768f -> -32768
        else -> v.toInt()
    }

    private companion object {
        /** Окно пиков для оценки пола, с. */
        const val WINDOW_SECONDS = 8f

        /** Как часто пересчитывать перцентиль, в блоках (5 = 100 мс). */
        const val PERCENTILE_EVERY = 5

        /** Не трогать усиление, пока окно не заполнено на эту долю. */
        const val WARMUP_FRACTION = 0.25f

        /** Нижний порог пола, -66 дБFS: ниже сигнала в комнате не бывает. */
        const val MIN_FLOOR = 0.0005f
    }
}