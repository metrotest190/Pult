package ru.pult.voice

import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.net.HttpURLConnection
import java.net.URL
import java.util.ArrayDeque
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Связь с ESP: постоянный WebSocket (порт 81) с резервом по HTTP (порт 80).
 *
 * ESP сразу присылает «live L F D mode» после приёма телеметрии с пульта;
 * приложение показывает значения без опроса /data раз в 400 мс. Команды
 * управления идут по тому же WebSocket, а если канал недоступен или кадр не
 * отправился — немедленно уходят прежним HTTP-запросом.
 *
 * Ход повторяет heartbeat страницы: команда /hw?c=±1 каждые 120 мс и идёт,
 * пока не придёт «стоп» (или СТОП на экране). На ESP сторож 600 мс — если
 * телефон потерял Wi-Fi, шток встанет сам.
 *
 * Управление наклоном: скорость ESP задаётся параметром /hw?c=±1&s=N
 * (0..25 мм/с). Приложение шлёт её вместе с каждым heartbeat, поэтому
 * скорость меняется на ходу без импульсов и остановок.
 */
class EspClient(
    private val host: () -> String,
    private val onLog: (String) -> Unit,
    private val onData: (String) -> Unit = {},
) {
    // Две очереди: быстрая — ход, стоп, скорость и наклон; медленная —
    // опрос /speed, /machine и остальные GET, чтобы они не тормозили команды.
    private val fast = Executors.newSingleThreadExecutor()
    private val slow = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private val hold = Handler(Looper.getMainLooper())
    private val holdInFlight = AtomicBoolean(false)
    private var holdDir = 0
    private var holding = false
    @Volatile private var holdSpeed = HOLD_SPEED_DEFAULT

    // --- WebSocket ----------------------------------------------------------
    private data class Pending(
        val path: String,
        val log: Boolean,
        val onResult: (String) -> Unit,
        val retry: Boolean,
    )

    private val wsHandler = Handler(Looper.getMainLooper())
    private val wsLock = Any()
    private val pending = ArrayDeque<Pending>()
    private val okHttp = OkHttpClient.Builder()
        .connectTimeout(WS_CONNECT_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        .pingInterval(WS_PING_INTERVAL_S, TimeUnit.SECONDS)
        .build()
    @Volatile private var ws: WebSocket? = null
    @Volatile private var wsGen = 0
    @Volatile private var wsShutdown = false
    @Volatile private var lastLiveAt = 0L
    private var wsAttempt = 0          // только wsHandler
    @Volatile private var wsHost = ""  // главный поток и wsHandler
    private val wsReconnect = Runnable { connectWebSocket() }

    init {
        wsHandler.post { connectWebSocket() }
    }

    /** Heartbeat хода: один запрос в полёте, ставит следующий тик. */
    private val holdBeat = object : Runnable {
        override fun run() {
            if (!holding) return
            if (holdInFlight.compareAndSet(false, true)) {
                val path = String.format(Locale.US, "/hw?c=%d&s=%.1f", holdDir, holdSpeed)
                fast.execute {
                    try {
                        executeCommand(path, FAST_TIMEOUT_MS, retryOnWsFail = false)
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
                            executeCommand(String.format(Locale.US, "/hw?c=%d&s=%.1f", dir, speed),
                                FAST_TIMEOUT_MS, retryOnWsFail = false)
                        } finally {
                            tiltInFlight.set(false)
                        }
                    }
                }
            }
            tiltHandler.postDelayed(this, TILT_TICK_MS)
        }
    }

    /** Свежие push-кадры L/F/D идут по WebSocket; если их нет — опрашиваем HTTP. */
    fun isTelemetryStreaming(): Boolean =
        ws != null && SystemClock.uptimeMillis() - lastLiveAt < LIVE_TIMEOUT_MS

    /** Адрес ESP изменили вручную — переподключить WebSocket к новому адресу. */
    fun onHostChanged() {
        if (wsShutdown) return
        val newHost = host().trim()
        if (newHost == wsHost) return
        val old: WebSocket?
        val failed: List<Pending>
        synchronized(wsLock) {
            wsGen++
            old = ws
            ws = null
            failed = ArrayList(pending)
            pending.clear()
        }
        lastLiveAt = 0L
        old?.close(1000, "смена адреса")
        if (failed.isNotEmpty()) failPending(failed, retryHttp = false)
        wsHost = newHost
        wsHandler.removeCallbacks(wsReconnect)
        wsHandler.post {
            wsAttempt = 0
            connectWebSocket()
        }
    }

    fun get(path: String, log: Boolean = true, onResult: (String) -> Unit = {}) {
        // Команды (/force, /zero, /cal, /test) идут мимо медленной очереди
        // опроса: даже резервный HTTP для них не должен ждать /data или /machine.
        if (isCommand(path)) {
            fast.execute { executeCommand(path, FAST_TIMEOUT_MS, log, onResult) }
        } else {
            slow.execute { executeCommand(path, SLOW_TIMEOUT_MS, log, onResult) }
        }
    }

    /** Всё, кроме опроса /data, /machine и /speed, — короткая команда. */
    private fun isCommand(path: String): Boolean =
        path != "/data" && !path.startsWith("/machine") && !path.startsWith("/speed")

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
        fast.execute { executeCommand("/hw?c=0", FAST_TIMEOUT_MS, log = true) }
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
        fast.execute { executeCommand("/hw?c=0", FAST_TIMEOUT_MS) }
    }

    fun shutdown() {
        wsShutdown = true
        wsHandler.removeCallbacksAndMessages(null)
        val old: WebSocket?
        synchronized(wsLock) {
            wsGen++
            old = ws
            ws = null
            pending.clear()
        }
        lastLiveAt = 0L
        old?.close(1000, "shutdown")
        cancelTilt()
        cancelHold()
        fast.shutdownNow()
        slow.shutdownNow()
        okHttp.dispatcher.executorService.shutdown()
        okHttp.connectionPool.evictAll()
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
     * исполняются в порядке вызовов, без гонок между собой. Повтор старта при
     * обрыве WS не нужен: если ход ещё идёт, его повторит следующий heartbeat
     * через 120 мс; иначе старый старт мог бы выполниться после СТОП.
     */
    private fun sendHold() {
        val path = String.format(Locale.US, "/hw?c=%d&s=%.1f", holdDir, holdSpeed)
        fast.execute { executeCommand(path, FAST_TIMEOUT_MS, retryOnWsFail = false) }
        hold.removeCallbacks(holdBeat)
        hold.postDelayed(holdBeat, BEAT_MS)
    }

    // --- WebSocket: подключение, приём, переподключение ---------------------

    private fun connectWebSocket() {
        if (wsShutdown) return
        val h = host().trim()
        if (h.isEmpty()) {
            scheduleReconnect()
            return
        }
        wsHost = h
        val gen = synchronized(wsLock) { ++wsGen }
        val request = try {
            Request.Builder().url("ws://$h:$WS_PORT/ws").build()
        } catch (e: Exception) {
            scheduleReconnect()
            return
        }
        val listener = object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                synchronized(wsLock) {
                    if (gen != wsGen || wsShutdown) {
                        webSocket.close(1000, null)
                        return
                    }
                    ws = webSocket
                }
                wsHandler.post { wsAttempt = 0 }
                main.post { onLog("связь: WebSocket (push)") }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                synchronized(wsLock) {
                    if (gen != wsGen || ws !== webSocket) return
                }
                handleWsMessage(text)
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                handleWsDown(webSocket, gen, reason.ifEmpty { "закрыто" })
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                handleWsDown(webSocket, gen, t.message ?: "ошибка связи")
            }
        }
        okHttp.newWebSocket(request, listener)
    }

    private fun handleWsMessage(text: String) {
        if (text.startsWith("live ")) {
            lastLiveAt = SystemClock.uptimeMillis()
            main.post { onData(text) }
            return
        }
        // Ответы на команды приходят по тому же соединению строго по очереди.
        val p = synchronized(wsLock) { pending.pollFirst() } ?: return
        main.post {
            if (p.log) onLog("GET ${p.path} -> $text")
            p.onResult(text)
        }
    }

    private fun handleWsDown(webSocket: WebSocket, gen: Int, reason: String) {
        val hadSocket: Boolean
        val failed: List<Pending>
        synchronized(wsLock) {
            if (gen != wsGen) return
            hadSocket = ws === webSocket
            if (hadSocket) ws = null
            failed = ArrayList(pending)
            pending.clear()
        }
        lastLiveAt = 0L
        if (failed.isNotEmpty()) failPending(failed, retryHttp = true)
        if (hadSocket) main.post { onLog("WS отключён: $reason; HTTP-резерв") }
        wsHandler.post { scheduleReconnect() }
    }

    /**
     * Оборванные команды по WS повторяем по HTTP, чтобы стоп или ход не
     * потерялись. Повторы heartbeat и старта хода не нужны: следующий тик и
     * так уйдёт по HTTP, а старый старт не должен сработать после СТОП.
     */
    private fun failPending(failed: List<Pending>, retryHttp: Boolean) {
        val retries = ArrayList<Pending>()
        val lost = ArrayList<Pending>()
        for (p in failed) {
            if (retryHttp && p.retry) retries.add(p) else lost.add(p)
        }
        if (lost.isNotEmpty()) main.post {
            for (p in lost) {
                if (p.log) onLog("GET ${p.path} -> нет связи: WS")
                p.onResult("нет связи: WS")
            }
        }
        if (retries.isNotEmpty()) fast.execute {
            for (p in retries) {
                val r = request(p.path, FAST_TIMEOUT_MS)
                main.post {
                    if (p.log) onLog("GET ${p.path} -> $r (HTTP-резерв)")
                    p.onResult(r)
                }
            }
        }
    }

    private fun scheduleReconnect() {
        if (wsShutdown) return
        wsHandler.removeCallbacks(wsReconnect)
        val delay = when (wsAttempt) {
            0 -> 1000L
            1 -> 2000L
            else -> 5000L
        }
        wsAttempt++
        wsHandler.postDelayed(wsReconnect, delay)
    }

    // --- Отправка команды: WebSocket, при неудаче — HTTP --------------------

    private fun executeCommand(
        path: String,
        timeoutMs: Int = SLOW_TIMEOUT_MS,
        log: Boolean = false,
        onResult: (String) -> Unit = {},
        retryOnWsFail: Boolean = true,
    ) {
        // /data всегда по HTTP: ответ «live ...» неотличим от push-кадра и не
        // должен сдвигать очередь ответов на команды.
        if (path != "/data") {
            val socket = ws
            if (socket != null) {
                var sent = false
                synchronized(wsLock) {
                    if (ws === socket && pending.size < WS_PENDING_MAX) {
                        pending.addLast(Pending(path, log, onResult, retryOnWsFail))
                        sent = try {
                            socket.send(path)
                        } catch (e: Exception) {
                            false
                        }
                        if (!sent) pending.removeLast()
                    }
                }
                if (sent) return
            }
        }
        val r = request(path, timeoutMs)
        main.post {
            if (log) onLog("GET $path -> $r")
            onResult(r)
        }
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
        private const val WS_PORT = 81
        private const val WS_CONNECT_TIMEOUT_MS = 1200L
        private const val WS_PING_INTERVAL_S = 10L
        private const val LIVE_TIMEOUT_MS = 900L
        private const val WS_PENDING_MAX = 64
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
