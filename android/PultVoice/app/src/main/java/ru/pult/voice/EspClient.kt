package ru.pult.voice

import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import java.net.HttpURLConnection
import java.net.URL
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Связь с ESP по HTTP.
 *
 * Ход повторяет heartbeat страницы: GET /hw?c=±1 каждые 120 мс и идёт,
 * пока не придёт «стоп» (или СТОП на экране). На ESP сторож 600 мс —
 * если телефон потерял Wi-Fi, шток встанет сам.
 *
 * Управление наклоном: скорость ESP задаётся параметром /hw?c=±1&s=N
 * (0..25 мм/с). Приложение шлёт её вместе с каждым heartbeat, поэтому
 * скорость меняется на ходу без импульсов и остановок.
 */
class EspClient(
    private val host: () -> String,
    private val onLog: (String) -> Unit,
) {
    // Две очереди: быстрая — ход, стоп, скорость и наклон; медленная —
    // опрос /data, /speed и остальные GET, чтобы они не тормозили команды.
    private val fast = Executors.newSingleThreadExecutor()
    private val slow = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private val hold = Handler(Looper.getMainLooper())
    private val holdInFlight = AtomicBoolean(false)
    private var holdDir = 0
    private var holding = false
    @Volatile private var holdSpeed = HOLD_SPEED_DEFAULT

    /** Heartbeat хода: один запрос в полёте, ставит следующий тик. */
    private val holdBeat = object : Runnable {
        override fun run() {
            if (!holding) return
            if (holdInFlight.compareAndSet(false, true)) {
                val path = String.format(Locale.US, "/hw?c=%d&s=%.1f", holdDir, holdSpeed)
                fast.execute {
                    try {
                        request(path, FAST_TIMEOUT_MS)
                    } finally {
                        holdInFlight.set(false)
                    }
                }
            }
            hold.postDelayed(this, BEAT_MS)
        }
    }

    private val tiltHandler = Handler(Looper.getMainLooper())
    private var tiltRunning = false
    private var tiltDir = 0
    private var tiltSpeed = 0f
    private var tiltLastBeat = 0L
    private val tiltInFlight = AtomicBoolean(false)
    @Volatile private var tiltMaxSpeed = TILT_MAX_SPEED
    private val tiltTick = object : Runnable {
        override fun run() {
            if (!tiltRunning) return
            val now = SystemClock.uptimeMillis()
            if (tiltLastBeat == 0L || now - tiltLastBeat >= BEAT_MS) {
                if (tiltInFlight.compareAndSet(false, true)) {
                    tiltLastBeat = now
                    val dir = tiltDir
                    val speed = tiltSpeed
                    fast.execute {
                        try {
                            request(String.format(Locale.US, "/hw?c=%d&s=%.1f", dir, speed),
                                FAST_TIMEOUT_MS)
                        } finally {
                            tiltInFlight.set(false)
                        }
                    }
                }
            }
            tiltHandler.postDelayed(this, TILT_TICK_MS)
        }
    }

    fun get(path: String, log: Boolean = true, onResult: (String) -> Unit = {}) {
        slow.execute {
            val r = request(path)
            main.post {
                if (log) onLog("GET $path -> $r")
                onResult(r)
            }
        }
    }

    fun startHold(dir: Int) {
        cancelTilt()
        holdDir = dir
        holding = true
        onLog("${if (dir > 0) "ход вверх" else "ход вниз"} ${fmtSpeed(holdSpeed)} мм/с")
        sendHold()
    }

    /** Текущая скорость хода (для индикации), мм/с. */
    fun currentHoldSpeed(): Float = holdSpeed

    /**
     * Шаг скорости хода: +1 — быстрее, -1 — медленнее.
     * Меняет скорость и текущего хода (сразу шлёт /hw с новой s), и следующего.
     * Возвращает новую скорость, мм/с.
     */
    fun adjustHoldSpeed(step: Int): Float {
        val max = tiltMaxSpeed
        val next = Math.round((holdSpeed + step * HOLD_SPEED_STEP) * 10f) / 10f
        holdSpeed = next.coerceIn(HOLD_SPEED_MIN, max)
        onLog("скорость хода: ${fmtSpeed(holdSpeed)} мм/с")
        if (holding) sendHold()
        return holdSpeed
    }

    /** Стоп всегда: снимает повторы хода и шлёт /hw?c=0, даже если хода не было. */
    fun stopHold(reason: String) {
        cancelTilt()
        cancelHold()
        onLog("стоп ($reason)")
        fast.execute {
            val r = request("/hw?c=0", FAST_TIMEOUT_MS)
            main.post { onLog("GET /hw?c=0 -> $r") }
        }
    }

    /** Узнать у ESP предел скорости /hw (из настроек пульта, мм/с). */
    fun refreshMaxSpeed() {
        get("/speed", log = false) { resp ->
            resp.trim().toFloatOrNull()?.let {
                if (it >= 0.1f && it <= 1000f) {
                    tiltMaxSpeed = it
                    if (holdSpeed > it) holdSpeed = it
                }
            }
        }
    }

    /**
     * Ход от наклона телефона: dir=±1, duty=0..1 — доля от предела
     * скорости ESP (по умолчанию TILT_MAX_SPEED). dir=0 или duty<=0 — стоп.
     */
    fun setTilt(dir: Int, duty: Float) {
        val speed = Math.round(duty.coerceIn(0f, 1f) * tiltMaxSpeed * 10f) / 10f
        if (dir == 0 || speed <= 0f) {
            stopTilt()
            return
        }
        if (!tiltRunning) {
            cancelHold()
            tiltRunning = true
            tiltDir = dir
            tiltSpeed = speed
            tiltLastBeat = 0L
            onLog(if (dir > 0) "наклон: вверх $speed мм/с" else "наклон: вниз $speed мм/с")
            tiltHandler.removeCallbacks(tiltTick)
            tiltHandler.post(tiltTick)
        } else {
            if (dir != tiltDir) {
                onLog(if (dir > 0) "наклон: вверх $speed мм/с" else "наклон: вниз $speed мм/с")
                tiltLastBeat = 0L
            }
            tiltDir = dir
            tiltSpeed = speed
        }
    }

    /** Остановить ход от наклона и снять повторы. */
    fun stopTilt() {
        if (!tiltRunning) return
        cancelTilt()
        fast.execute { request("/hw?c=0", FAST_TIMEOUT_MS) }
    }

    fun shutdown() {
        cancelTilt()
        cancelHold()
        fast.shutdownNow()
        slow.shutdownNow()
    }

    private fun cancelHold() {
        hold.removeCallbacks(holdBeat)
        holding = false
    }

    private fun cancelTilt() {
        tiltHandler.removeCallbacks(tiltTick)
        tiltRunning = false
        tiltDir = 0
        tiltSpeed = 0f
        tiltLastBeat = 0L
    }

    /**
     * Сразу отправить ход/новую скорость в быструю очередь и перезапустить
     * heartbeat. Быстрая очередь одна и FIFO, поэтому старт, скорость и стоп
     * исполняются в порядке вызовов, без гонок между собой.
     */
    private fun sendHold() {
        val path = String.format(Locale.US, "/hw?c=%d&s=%.1f", holdDir, holdSpeed)
        fast.execute { request(path, FAST_TIMEOUT_MS) }
        hold.removeCallbacks(holdBeat)
        hold.postDelayed(holdBeat, BEAT_MS)
    }

    private fun request(path: String, timeoutMs: Int = SLOW_TIMEOUT_MS): String {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("http://${host()}$path").openConnection() as HttpURLConnection).apply {
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                useCaches = false
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() }?.trim() ?: ""
            if (code in 200..299) text else "HTTP $code"
        } catch (e: Exception) {
            "нет связи: ${e.message}"
        } finally {
            conn?.disconnect()
        }
    }

    companion object {
        private const val FAST_TIMEOUT_MS = 700
        private const val SLOW_TIMEOUT_MS = 1500
        const val BEAT_MS = 120L
        const val TILT_TICK_MS = 20L
        const val TILT_MAX_SPEED = 25f  // запасной предел, если ESP не ответил
        const val HOLD_SPEED_DEFAULT = 15f  // скорость хода без s= у ESP
        const val HOLD_SPEED_STEP = 2.5f
        const val HOLD_SPEED_MIN = 2.5f

        fun fmtSpeed(v: Float): String =
            String.format(Locale.US, "%.1f", v).removeSuffix(".0")
    }
}
