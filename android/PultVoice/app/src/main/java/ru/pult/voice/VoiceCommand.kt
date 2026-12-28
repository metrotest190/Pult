package ru.pult.voice

/**
 * Разбор распознанной фразы в действия для ESP.
 *
 * Никакой своей логики движения здесь нет: только перевод фразы в тот же
 * HTTP-запрос, который шлёт страница пульта (см. tools/esp01s/README.md).
 * Грамматика Vosk строится из той же таблицы фраз, поэтому распознаватель
 * и разбор не могут разойтись.
 *
 * Слово «маруся» включает голосовое управление на 30 секунд (таймер
 * ведёт MainActivity), после этого команды можно говорить без него.
 * «Стоп»/«стоять»/«хватит» работают всегда, с кодовым словом и без
 * него. Для «стоп» таймер не включается, но на активном таймере
 * он его перезапускает, как и любая другая команда.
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

        /** Прибавить скорость текущего/следующего хода. */
        object Faster : Action()

        /** Убавить скорость текущего/следующего хода. */
        object Slower : Action()
    }

    private const val SPEED_PREFIX = "скорость"
    private const val MAX_SPEED = 50
    const val WAKE_WORD = "маруся"

    /** Голос для шутки на кодовое слово. */
    enum class Gender { MALE, FEMALE }

    /** Шутка-ответ на «маруся» без команды. */
    data class WakeJoke(val text: String, val gender: Gender)

    /** Шутки по кругу: каждый второй раз на чистое «маруся» телефон отвечает одной из них. */
    val WAKE_JOKES: List<WakeJoke> = listOf(
        WakeJoke("Сам ты Маруся", Gender.MALE),
        WakeJoke("У меня сегодня выходной", Gender.FEMALE),
        WakeJoke("Шалунишка", Gender.FEMALE),
        WakeJoke("А вас как зовут?", Gender.FEMALE),
        WakeJoke("Кто здесь?", Gender.FEMALE),
        WakeJoke("А для вас Марья Ивановна", Gender.FEMALE),
        WakeJoke("Все, я увольняюсь", Gender.FEMALE),
        WakeJoke("Не хочу с тобой разговаривать, позовите Андрея", Gender.FEMALE),
        WakeJoke("Я тузик, тащи грелку порву ее", Gender.MALE),
        WakeJoke("У нас обед", Gender.FEMALE),
        WakeJoke("Ты уверен?", Gender.MALE),
        WakeJoke("Подожди, не видишь я занята", Gender.FEMALE),
        WakeJoke("У меня сегодня болит голова, сам справишься", Gender.FEMALE),
        WakeJoke("А налево не хочешь?", Gender.FEMALE),
    )

    // Фраза -> действие. Словарь голосового пульта закрытый; в одной записи
    // может быть несколько фраз подряд («вниз быстрее», «медленнее стоп»).
    private val PHRASES: Map<String, Action> = linkedMapOf(
        "стоп" to Action.Stop,
        "стоять" to Action.Stop,
        "хватит" to Action.Stop,

        "вверх" to Action.Hold(1),
        "подъем" to Action.Hold(1),
        "вниз" to Action.Hold(-1),
        "опусти" to Action.Hold(-1),

        "быстрее" to Action.Faster,
        "побыстрее" to Action.Faster,
        "медленнее" to Action.Slower,
        "помедленнее" to Action.Slower,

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

    /** Кнопки на экране: по одной на действие, синонимы остаются только для голоса. */
    val BUTTONS: List<Pair<String, Action>> = listOf(
        "стоп" to Action.Stop,
        "вверх" to Action.Hold(1),
        "вниз" to Action.Hold(-1),
        "в ноль" to Action.Get("/zero"),
        "тест" to Action.Get("/test?c=1"),
        "стоп тест" to Action.Get("/test?c=0"),
        "следи за силой" to Action.Get("/force?c=1"),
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

    /** Фразы «скорость N», N — мм/с для слежения за силой. */
    private val SPEED_PHRASES: Map<String, Action> =
        (0..MAX_SPEED).associate { "$SPEED_PREFIX ${ruNumber(it)}" to Action.Get("/force?s=$it") }

    /** Все фразы: команды + «скорость N». */
    private val ALL: Map<String, Action> = PHRASES + SPEED_PHRASES
    private val MAX_PHRASE_WORDS = ALL.keys.maxOf { it.count { c -> c == ' ' } + 1 }

    /** Фразы «стоп» без кодового слова: работают всегда. */
    private val STOP_KEYS: List<String> =
        ALL.filterValues { it is Action.Stop }.keys.toList()

    /**
     * Грамматика Vosk: само слово «маруся», все команды отдельно (для
     * активного таймера) и «маруся <команда>» одной фразой.
     */
    val GRAMMAR: List<String> =
        listOf(WAKE_WORD) + STOP_KEYS + ALL.keys + ALL.keys.map { "$WAKE_WORD $it" } + "[unk]"

    /** Нижний регистр, ё -> е, без знаков препинания, одиночные пробелы. */
    fun normalize(raw: String): String =
        raw.lowercase()
            .replace('ё', 'е')
            .replace(Regex("[^a-zа-я0-9 ]"), " ")
            .replace(Regex("\\s+"), " ")
            .trim()

    /** Результат разбора: было ли слово «маруся» и какие команды нашлись. */
    data class Parsed(val wake: Boolean, val actions: List<Action>)

    fun parse(raw: String): Parsed {
        val words = normalize(raw).split(' ').filter { it.isNotEmpty() }
        // Идём по словам и на каждом шаге берём самую длинную фразу из
        // словаря; незнакомое слово пропускаем. «Маруся» отмечается в
        // результате (wake), поэтому «маруся вниз быстрее» даёт
        // wake=true, Hold(-1), Faster. Проверка таймера — в MainActivity.
        val out = ArrayList<Action>()
        var wake = false
        var i = 0
        while (i < words.size) {
            if (words[i] == WAKE_WORD) {
                wake = true
                i++
                continue
            }
            var act: Action? = null
            var len = minOf(MAX_PHRASE_WORDS, words.size - i)
            while (len > 0) {
                act = ALL[words.subList(i, i + len).joinToString(" ")]
                if (act != null) break
                len--
            }
            if (act != null) {
                out.add(act)
                i += len
            } else {
                i++
            }
        }
        return Parsed(wake, out)
    }
}
