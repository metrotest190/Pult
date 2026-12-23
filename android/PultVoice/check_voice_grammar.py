#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка согласованности грамматики и разбора VoiceCommand.kt.

Читает исходник VoiceCommand.kt, достаёт из него таблицы PHRASES, UNITS,
TENS, SPEED_PREFIX, MAX_SPEED и WAKE_WORD, повторяет на Python те же
правила (normalize, ruNumber, parse) и проверяет:
- каждая фраза GRAMMAR даёт нужное действие (wake и список команд);
- «маруся» без команды даёт wake=true, пустой список;
- «маруся вниз быстрее» даёт wake=true, Hold(-1), Faster;
- числа «скорость N» 0..50 разбираются обратно в N.

Запуск:
    python -X utf8 android/PultVoice/check_voice_grammar.py
"""
import re
import sys
from pathlib import Path

SRC = Path(__file__).with_name("app") / "src" / "main" / "java" / "ru" / "pult" / "voice" / "VoiceCommand.kt"


def block(src, name):
    """Тело объявления val NAME ... = ... до парной закрывающей скобки."""
    m = re.search(rf"\b{name}\b[^=]*=\s*linkedMapOf\s*\(", src)
    if not m:
        raise SystemExit(f"в VoiceCommand.kt не найден {name}")
    i = m.end()
    depth = 1
    while depth:
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
        i += 1
    return src[m.end():i - 1]


def strings(src, name):
    return dict(re.findall(r'"([^"]*)"\s+to\s+(\d+)', block(src, name)))


def main():
    src = SRC.read_text(encoding="utf-8")

    prefix = re.search(r'SPEED_PREFIX\s*=\s*"([^"]+)"', src).group(1)
    max_speed = int(re.search(r"MAX_SPEED\s*=\s*(\d+)", src).group(1))
    wake = re.search(r'WAKE_WORD\s*=\s*"([^"]+)"', src).group(1)

    units = {k: int(v) for k, v in strings(src, "UNITS").items()}
    tens = {k: int(v) for k, v in strings(src, "TENS").items()}

    phrases = {}
    # разбор PHRASES: Stop/Faster/Slower без аргумента, Hold(int), Get("path")
    for m in re.finditer(
            r'"([^"]+)"\s+to\s+Action\.(Stop|Faster|Slower|Hold|Get)(?:\(([^)]*)\))?',
            block(src, "PHRASES")):
        phrase, kind, arg = m.group(1), m.group(2), m.group(3)
        if kind in ("Stop", "Faster", "Slower"):
            phrases[phrase] = (kind, None)
        elif kind == "Hold":
            phrases[phrase] = ("Hold", int(arg))
        elif kind == "Get":
            phrases[phrase] = ("Get", arg.strip().strip('"'))

    # --- зеркало логики VoiceCommand.kt -------------------------------
    def word(n, table):
        return next(k for k, v in table.items() if v == n)

    def ru_number(n):
        if n < 20:
            return word(n, units)
        t = n // 10 * 10
        return word(t, tens) if n % 10 == 0 else f"{word(t, tens)} {word(n % 10, units)}"

    def normalize(s):
        s = s.lower().replace("ё", "е")
        s = re.sub(r"[^a-zа-я0-9 ]", " ", s)
        return re.sub(r"\s+", " ", s).strip()

    speed_phrases = {f"{prefix} {ru_number(n)}": ("Get", f"/force?s={n}")
                     for n in range(max_speed + 1)}
    all_phrases = {**phrases, **speed_phrases}
    max_words = max(k.count(" ") + 1 for k in all_phrases)

    def parse(raw):
        words = [w for w in normalize(raw).split(" ") if w]
        out, has_wake, i = [], False, 0
        while i < len(words):
            if words[i] == wake:
                has_wake = True
                i += 1
                continue
            act, ln = None, min(max_words, len(words) - i)
            while ln > 0:
                act = all_phrases.get(" ".join(words[i:i + ln]))
                if act is not None:
                    break
                ln -= 1
            if act is not None:
                out.append(act)
                i += ln
            else:
                i += 1
        return has_wake, out

    # --- сама грамматика, как её строит Kotlin -------------------------
    stop_keys = [k for k, v in all_phrases.items() if v[0] == "Stop"]
    grammar = [wake] + stop_keys + list(all_phrases) + \
              [f"{wake} {k}" for k in all_phrases] + ["[unk]"]

    ok, bad, skipped = [], [], []
    for p in grammar:
        if p == "[unk]":
            skipped.append(p)  # служебный маркер Vosk, не команда
            continue
        if p == wake:
            expected = (True, [])
        elif p.startswith(wake + " "):
            expected = (True, [all_phrases[p[len(wake) + 1:]]])
        elif p in all_phrases:
            expected = (False, [all_phrases[p]])
        else:
            expected = (False, [])
        got = parse(p)
        (ok if got == expected else bad).append((p, expected, got))

    # слитная фраза с кодовым словом и без него
    combo = parse(f"{wake} вниз быстрее")
    expected_combo = (True, [("Hold", -1), ("Faster", None)])
    if combo != expected_combo:
        bad.append((f"{wake} вниз быстрее", expected_combo, combo))
    bare_combo = parse("вниз быстрее")
    expected_bare = (False, [("Hold", -1), ("Faster", None)])
    if bare_combo != expected_bare:
        bad.append(("вниз быстрее", expected_bare, bare_combo))

    # число слов обратно в число: 0..50
    num_bad = []
    for n in range(max_speed + 1):
        got = parse(f"{prefix} {ru_number(n)}")
        if got != (False, [("Get", f"/force?s={n}")]):
            num_bad.append((n, ru_number(n), got))

    print(f"фраз в PHRASES: {len(phrases)}, фраз в GRAMMAR: {len(grammar)}, кодовое слово: «{wake}»")
    print(f"сопоставлено: {len(ok)}, не сопоставлено: {len(bad)}, пропущено: {skipped}")
    if bad:
        print("НЕ СОПОСТАВЛЕНЫ:")
        for p, expected, got in bad:
            print(f"  «{p}»: ожидалось {expected}, получено {got}")
    if num_bad:
        print("ОШИБКИ ЧИСЕЛ:")
        for n, w, got in num_bad:
            print(f"  {n}: «{w}» -> {got}")

    print("\nдействия (без кодового слова):")
    seen = {}
    for p in all_phrases:
        a = tuple(parse(p)[1]) if parse(p)[1] else None
        seen.setdefault(a, []).append(p)
    for a, ps in seen.items():
        tail = "…" if len(ps) > 6 else ""
        head = ", ".join(ps[:6])
        print(f"  {a}: {head}{tail} ({len(ps)})")

    return 1 if bad or num_bad else 0


if __name__ == "__main__":
    sys.exit(main())
