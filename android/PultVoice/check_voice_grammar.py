#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка согласованности грамматики и разбора VoiceCommand.kt.

Читает исходник VoiceCommand.kt, достаёт из него таблицы PHRASES, UNITS,
TENS, SPEED_PREFIX и MAX_SPEED, повторяет на Python те же правила
(normalize, ruNumber, parseNumber, parse) и проверяет каждую фразу
GRAMMAR: она должна давать ровно то действие, что записано в таблице
(или /force?s=N для «скорость ...»). Плюс круговой тест чисел 0..50.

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

    units = {k: int(v) for k, v in strings(src, "UNITS").items()}
    tens = {k: int(v) for k, v in strings(src, "TENS").items()}

    phrases = {}
    for phrase, kind, arg in re.findall(
            r'"([^"]+)"\s+to\s+Action\.(\w+)(?:\(([^)]*)\))?', block(src, "PHRASES")):
        if kind == "Stop":
            phrases[phrase] = ("Stop", None)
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

    def parse_number(text):
        total, found = 0, False
        for tok in text.split(" "):
            if tok in tens:
                total += tens[tok]; found = True
            elif tok in units:
                total += units[tok]; found = True
            else:
                return None
        return total if found else None

    def parse(raw):
        s = normalize(raw)
        if not s:
            return None
        if s in phrases:
            return phrases[s]
        if s.startswith(prefix + " "):
            n = parse_number(s[len(prefix):].strip())
            if n is not None and 0 <= n <= max_speed:
                return ("Get", f"/force?s={n}")
        return None

    # --- сама грамматика, как её строит Kotlin -------------------------
    grammar = list(phrases) + [f"{prefix} {ru_number(n)}" for n in range(max_speed + 1)] + ["[unk]"]

    ok, bad, skipped = [], [], []
    for p in grammar:
        if p == "[unk]":
            skipped.append(p)  # служебный маркер Vosk, не команда
            continue
        if p in phrases:
            expected = phrases[p]
        elif p.startswith(prefix + " "):
            expected = ("Get", f"/force?s={parse_number(p[len(prefix):].strip())}")
        else:
            expected = None
        got = parse(p)
        (ok if got == expected and got is not None else bad).append((p, expected, got))

    # --- числа словами: ruNumber -> parseNumber ------------------------
    num_bad = []
    for n in range(max_speed + 1):
        back = parse_number(ru_number(n))
        if back != n:
            num_bad.append((n, ru_number(n), back))

    print(f"фраз в PHRASES: {len(phrases)}, фраз в GRAMMAR: {len(grammar)}")
    print(f"сопоставлено: {len(ok)}, не сопоставлено: {len(bad)}, пропущено: {skipped}")
    if bad:
        print("НЕ СОПОСТАВЛЕНЫ:")
        for p, expected, got in bad:
            print(f"  «{p}»: ожидалось {expected}, получено {got}")
    if num_bad:
        print("ОШИБКИ ЧИСЕЛ:")
        for n, w, back in num_bad:
            print(f"  {n}: «{w}» -> {back}")

    # что реально во что превращается
    print("\nдействия:")
    seen = {}
    for p in grammar:
        if p == "[unk]":
            continue
        a = parse(p)
        seen.setdefault(a, []).append(p)
    for a, ps in seen.items():
        tail = "…" if len(ps) > 6 else ""
        head = ", ".join(ps[:6])
        print(f"  {a}: {head}{tail} ({len(ps)})")

    return 1 if bad or num_bad else 0


if __name__ == "__main__":
    sys.exit(main())
