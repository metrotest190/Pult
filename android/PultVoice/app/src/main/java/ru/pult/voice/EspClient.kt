package ru.pult.voice

import android.os.Handler
import android.os.Looper
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Связь с ESP по HTTP.
 *
 * Ход повторяет heartbeat страницы: GET /hw?c=±1 каждые 120 мс, на ESP
 * сторож 600 мс — если телефон потерял Wi-Fi, шток встанет сам. Сверху
 * страховка HOLD_MS: голосом нельзя «отпустить кнопку», поэтому ход
 * всегда ограничен по времени.
 */
class EspClient(
    private val host: () -> String,
    private val onLog: (String) -> Unit,
) {
    private val single = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private val hold = Handler(Looper.getMainLooper())
    private val holdInFlight = AtomicBoolean(false)
    private var holdToken = 0

    fun get(path: String, onResult: (String) -> Unit = {}) {
        single.execute {
            val r = request(path)
            main.post {
                onLog("GET $path -> $r")
                onResult(r)
            }
        }
    }

    fun startHold(dir: Int) {
        hold.removeCallbacksAndMessages(null)
        val token = ++holdToken
        onLog(if (dir > 0) "ход вверх" else "ход вниз")
        beat(token, dir)
        hold.postDelayed({
            if (token == holdToken) stopHold("время вышло")
        }, HOLD_MS)
    }

    /** Стоп всегда: снимает повторы хода и шлёт /hw?c=0, даже если хода не было. */
    fun stopHold(reason: String) {
        hold.removeCallbacksAndMessages(null)
        holdToken++  // останавливает beat()
        onLog("стоп ($reason)")
        single.execute {
            val r = request("/hw?c=0")
            main.post { onLog("GET /hw?c=0 -> $r") }
        }
    }

    fun shutdown() {
        hold.removeCallbacksAndMessages(null)
        holdToken++
        single.shutdownNow()
    }

    private fun beat(token: Int, dir: Int) {
        if (token != holdToken) return
        // Один запрос в полёте: если ESP медлит, не копим очередь.
        if (holdInFlight.compareAndSet(false, true)) {
            single.execute {
                try {
                    request("/hw?c=$dir")
                } finally {
                    holdInFlight.set(false)
                }
            }
        }
        hold.postDelayed({ beat(token, dir) }, BEAT_MS)
    }

    private fun request(path: String): String {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("http://${host()}$path").openConnection() as HttpURLConnection).apply {
                connectTimeout = 1500
                readTimeout = 1500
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
        const val BEAT_MS = 120L
        const val HOLD_MS = 5000L
    }
}
