#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автоопределение скорости ESP-01S и состояния загрузки.

Модуль печатает сообщение загрузки ROM на 76800 бод, а AT-прошивка отвечает
на 115200 (новые прошивки) или 9600 (старые). Если читать не с той скоростью,
вместо текста идёт мусор - этот скрипт перебирает скорости и ищет узнаваемые
слова загрузчика, а затем проверяет AT на каждой из них.

Запуск:
    python -X utf8 tools/esp01s/esp_baud.py -p COM13
"""

import argparse
import re
import sys
import time

import serial

# скорости, которые стоит проверить: загрузчик (74880/76800) и прошивки AT
BAUDS = (74880, 76800, 115200, 9600, 57600, 38400, 4800, 19200, 230400, 460800)

# узнаваемые фрагменты ROM-загрузчика ESP8266
BOOT_WORDS = (b"boot", b"mode:", b"cnt", b"load 0x", b"ets ", b"csum",
              b"flash", b"ready", b"rst:", b"v1.0", b"SDK", b"Ver:")
# признаки живой AT-прошивки
AT_WORDS = (b"OK", b"ERROR", b"READY", b"WIFI ", b"CONNECT")


def reset_module(port):
    """Дёргает DTR/RTS: на платах со схемой автопрошивки это сброс модуля.

    После импульса оставляем DTR=1, RTS=0: на наблюденной здесь разводке
    только в этом состоянии модуль что-то выдавал в порт.
    """
    port.dtr = True
    port.rts = True
    time.sleep(0.2)
    port.dtr = True
    port.rts = False
    time.sleep(0.2)


def readable_ratio(data):
    """Доля «осмысленных» байтов: текст ASCII, табуляция и переводы строк."""
    if not data:
        return 0.0
    good = sum(1 for b in data if 32 <= b < 127 or b in (9, 10, 13))
    return good / len(data)


def listen(port, seconds):
    """Собирает поток из порта указанное время."""
    buf = b""
    end = time.time() + seconds
    while time.time() < end:
        buf += port.read(512)
    return buf


def scan_boot(port, baud, seconds=2.5):
    """Ищет слова загрузчика на выбранной скорости после сброса."""
    port.baudrate = baud
    time.sleep(0.1)
    reset_module(port)
    data = listen(port, seconds)
    low = data.lower()
    hits = [w for w in BOOT_WORDS if w.lower() in low]
    return data, hits


def try_at(port, baud):
    """Проверяет AT-прошивку на выбранной скорости."""
    port.baudrate = baud
    time.sleep(0.1)
    answers = []
    for cmd in (b"AT\r\n", b"AT\r\n", b"AT+GMR\r\n"):
        port.reset_input_buffer()
        port.write(cmd)
        port.flush()
        time.sleep(0.35)
        data = port.read(512)
        if data:
            answers.append(data)
    if not answers:
        return None, []
    joined = b"".join(answers)
    hits = [w for w in AT_WORDS if w in joined.upper()]
    return joined, hits


def main():
    ap = argparse.ArgumentParser(description="Поиск рабочей скорости ESP-01S")
    ap.add_argument("-p", "--port", default="COM13")
    args = ap.parse_args()

    try:
        port = serial.Serial(args.port, 115200, timeout=0.1)
    except serial.SerialException as exc:
        print(f"Не открыть {args.port}: {exc}")
        return 1

    print(f"=== Сообщение загрузчика по скоростям ({args.port}) ===")
    boot_best = None
    for baud in BAUDS:
        data, hits = scan_boot(port, baud)
        ratio = readable_ratio(data)
        mark = "  <== ЧИТАЕМО" if hits else ""
        print(f"  {baud:>7}: {len(data):>5} байт, текст {ratio * 100:5.1f}% "
              f"{hits if hits else ''}{mark}")
        if hits and boot_best is None:
            boot_best = (baud, data)
        if not data:
            continue

    if boot_best:
        baud, data = boot_best
        print(f"\nЗагрузчик читается на {baud} бод:")
        text = data.decode("utf-8", "replace")
        for line in text.replace("\r", "\n").split("\n"):
            line = line.strip()
            if line:
                print("   ", line[:120])
        # частые диагнозы по тексту загрузчика
        low = data.lower()
        if b"csum" in low or b"flash read" in low or b"flash init" in low:
            print("\n  внимание: ошибки чтения flash - прошивка повреждена "
                  "или flash не инициализируется")
        if low.count(b"boot") >= 3 or b"reboot" in low:
            print("\n  внимание: модуль перезагружается по кругу - скорее всего "
                  "не хватает тока (brownout) либо прошивка падает")
    else:
        print("\n  ни на одной скорости загрузчик не читается")

    print(f"\n=== Проверка AT-прошивки по скоростям ===")
    at_best = None
    for baud in BAUDS:
        data, hits = try_at(port, baud)
        if data:
            ratio = readable_ratio(data)
            print(f"  {baud:>7}: {data[:70]!r} текст {ratio * 100:.0f}% "
                  f"{hits if hits else ''}")
            if hits and at_best is None:
                at_best = baud
        time.sleep(0.05)

    port.close()

    print("\nИТОГ:")
    if at_best:
        print(f"  AT-прошивка отвечает на {at_best} бод - дальше работай с esp_at.py "
              f"и esp_softap.py с ключом -b {at_best}")
    elif boot_best:
        print(f"  модуль жив (загрузчик на {boot_best[0]}), но AT не отвечает - "
              "прошивка отсутствует/повреждена, нужна прошивка AT (см. README)")
    else:
        print("  ни загрузчика, ни AT - проверь питание 3.3 В и CH_PD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
