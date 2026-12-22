package ru.pult.voice

/**
 * Разбор распознанной фразы в действия для ESP.
 *
 * Никакой своей логики движения здесь нет: только перевод фразы в тот же
 * HTTP-запрос, который шлёт страница пульта (см. tools/esp01s/README.md).
 * Грамматика Vosk строится из той же таблицы фраз, поэтому распознаватель
 * и разбор не могут разойтись.
 */
object VoiceCommand {

    sealed class Action {
        /** Одиночный GET к ESP. */
        data class Get(val path: String) : Action()

        /**
         * Ход: ESP держит движение только пока идут повторы /hw?c=±1
         * (сторож 600 мс). Повторы шлёт EspClient, как heartbeat страницы.
         */
        data class Hold(val dir: Int) : Action()

        /** Стоп и отмена повторов. */
        object Stop : Action()
    }

    private const val SPEED_PREFIX = "скорость"
    private const val MAX_SPEED = 50

    // Фраза -> действие. Только точные фразы: словарь голосового пульта
    // закрытый, а порядок не важен, потому что «стоп тест» и «ноль силы»
    // ищутся как целая строка, а не по отдельным словам.
    private val PHRASES: Map<String, Action> = linkedMapOf(
        "стоп" to Action.Stop,
        "стоять" to Action.Stop,
        "хватит" to Action.Stop,

        "вверх" to Action.Hold(1),
        "подъем" to Action.Hold(1),
        "вниз" to Action.Hold(-1),
        "опусти" to Action.Hold(-1),

        "в ноль" to Action.Get("/zero"),
        "верни в ноль" to Action.Get("/zero"),
        "обнули" to Action.Get("/cal"),
        "калибровка" to Action.Get("/cal"),

        "тест" to Action.Get("/test?c=1"),
        "запусти тест" to Action.Get("/test?c=1"),
        "стоп тест" to Action.Get("/test?c=0"),

        "следи за силой" to Action.Get("/force?c=1"),
        "режим силы" to Action.Get("/force?c=1"),
        "выключи силу" to Action.Get("/force?c=0"),
        "сила вверх" to Action.Get("/force?d=1"),
        "сила вниз" to Action.Get("/force?d=-1"),
        "ноль силы" to Action.Get("/force?z=1"),

        "покажи силу" to Action.Get("/data"),
        "покажи данные" to Action.Get("/data"),
    )

    private val UNITS = linkedMapOf(
        "ноль" to 0, "один" to 1, "два" to 2, "три" to 3, "четыре" to 4,
        "пять" to 5, "шесть" to 6, "семь" to 7, "восемь" to 8, "девять" to 9,
        "десять" to 10, "одиннадцать" to 11, "двенадцать" to 12,
        "тринадцать" to 13, "четырнадцать" to 14, "пятнадцать" to 15,
        "шестнадцать" to 16, "семнадцать" to 17, "восемнадцать" to 18,
        "девятнадцать" to 19,
    )
    private val TENS = linkedMapOf(
        "двадцать" to 20, "тридцать" to 30, "сорок" to 40, "пятьдесят" to 50,
    )

    private fun word(n: Int, table: Map<String, Int>): String =
        table.entries.first { it.value == n }.key

    private fun ruNumber(n: Int): String {
        if (n < 20) return word(n, UNITS)
        val tens = n / 10 * 10
        return if (n % 10 == 0) word(tens, TENS) else "${word(tens, TENS)} ${word(n % 10, UNITS)}"
    }

    /** Грамматика Vosk: распознаватель выбирает только из этих фраз. */
    val GRAMMAR: List<String> = PHRASES.keys.toList() +
        (0..MAX_SPEED).map { "$SPEED_PREFIX ${ruNumber(it)}" } +
        "[unk]"

    /** Нижний регистр, ё -> е, без знаков препинания, одиночные пробелы. */
    fun normalize(raw: String): String =
        raw.lowercase()
            .replace('ё', 'е')
            .replace(Regex("[^a-zа-я0-9 ]"), " ")
            .replace(Regex("\\s+"), " ")
            .trim()

    /** Число словами («двадцать пять» -> 25). null, если это не число. */
    private fun parseNumber(text: String): Int? {
        var total = 0
        var found = false
        for (tok in text.split(' ')) {
            val t = TENS[tok]
            val u = UNITS[tok]
            when {
                t != null -> { total += t; found = true }
                u != null -> { total += u; found = true }
                else -> return null
            }
        }
        return if (found) total else null
    }

    fun parse(raw: String): List<Action> {
        val s = normalize(raw)
        if (s.isEmpty()) return emptyList()
        PHRASES[s]?.let { return listOf(it) }
        if (s.startsWith("$SPEED_PREFIX ")) {
            val n = parseNumber(s.removePrefix(SPEED_PREFIX).trim())
            if (n != null && n in 0..MAX_SPEED) return listOf(Action.Get("/force?s=$n"))
        }
        return emptyList()
    }
}
