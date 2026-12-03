#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Диагностика ESP-01S, подключённого к COM-порту.

Перебирает скорости и состояния линий DTR/RTS, ищет отклик на AT,
затем пытается увидеть загрузочный сообщение bootloader.

Запуск:
    python -X utf8 tools/esp01s/esp_probe.py -p COM6
"""

import argparse
import subprocess
import sys
import time

import serial

BAUDS = (115200, 9600, 57600, 74880, 38400, 19200, 4800)
DTR_RTS = ((False, False), (True, True), (True, False), (False, True))


def open_port(port, baud, dtr, rts):
    """Открывает порт и сразу выставляет известное состояние DTR/RTS.

    pyserial при открытии сам поднимает DTR/RTS, поэтому для FTDI это
    может удерживать модуль в сбросе. Здесь состояние задаётся явно.
    """
    s = serial.Serial()
    s.port = port
    s.baudrate = baud
    s.timeout = 0.4
    s.dtr = False
    s.rts = False
    s.open()
    s.dtr = dtr
    s.rts = rts
    time.sleep(0.35)  # дать модулю перезапуститься после снятия сброса
    return s


def try_at(port, baud, dtr, rts):
    """Шлёт AT и возвращает строку ответа либо None."""
    try:
        s = open_port(port, baud, dtr, rts)
    except serial.SerialException as exc:
        print(f" скорость {baud:>6} DTR={int(dtr)} RTS={int(rts)} -> ошибка порта: {exc}")
        return None
    answers = []
    try:
        for cmd in (b"\r\n", b"AT", b"AT", b"AT+GMR"):
            s.reset_input_buffer()
            s.write(cmd + b"\r\n")
            s.flush()
            time.sleep(0.35)
            raw = s.read(512)
            if raw:
                answers.append(raw)
    finally:
        s.close()
    if not answers:
        return None
    return b"".join(answers).decode("utf-8", "replace").strip()


def listen_boot(port, baud=74880, seconds=3.0):
    """Слушает порт после сброса: жив ли модуль вообще (BOOT-дамп).

    Если модуль жив, но прошивка не AT-совместимая, на 74880 виден
    загрузочный дамп ROM ("boot mode:...").
    """
    try:
        s = serial.Serial(port, baud, timeout=0.2)
    except serial.SerialException as exc:
        print(f"  не открыть порт: {exc}")
        return None
    s.dtr = True
    s.rts = True
    time.sleep(0.2)
    s.dtr = False
    s.rts = False
    end = time.time() + seconds
    buf = b""
    while time.time() < end:
        buf += s.read(256)
    s.close()
    return buf


def bootloader_check(port):
    """Пробует зайти в bootloader через esptool (если он установлен)."""
    cmd = [sys.executable, "-m", "esptool", "--chip", "esp8266", "--port", port,
           "--baud", "115200", "chip-id"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except FileNotFoundError:
        return "esptool не установлен (python -m pip install esptool)"
    out = (proc.stdout or "") + (proc.stderr or "")
    if "Chip ID" in out or "chip_id" in out or "MAC" in out:
        head = [ln for ln in out.splitlines() if "Chip" in ln or "MAC" in ln]
        return "BOOTLOADER ОТВЕЧАЕТ: " + "; ".join(head)
    if "No serial data received" in out:
        return "bootloader молчит (GPIO0/RST не переведены в режим прошивки либо нет связи)"
    return "esptool: " + (out.strip().splitlines()[-1] if out.strip() else "без вывода")


def loopback_check(port, baud=115200):
    """Проверяет сам переходник: замкни TX на RX и запусти с --loopback.

    Если эхо вернулось, порт и драйвер исправны - значит молчит ESP-01S.
    """
    probe = b"ESP-LOOPBACK-TEST\r\n"
    try:
        s = serial.Serial(port, baud, timeout=0.3)
    except serial.SerialException as exc:
        return f"не открыть порт: {exc}"
    s.dtr = False
    s.rts = False
    time.sleep(0.2)
    s.reset_input_buffer()
    s.write(probe)
    s.flush()
    time.sleep(0.4)
    got = s.read(256)
    s.close()
    if probe in got:
        return "ЭХО ЕСТЬ: переходник и порт исправны, молчит ESP-01S"
    if got:
        return f"пришли не те байты: {got[:40]!r}"
    return "эха нет: TX->RX не замкнут либо неисправен переходник/драйвер"


def main():
    ap = argparse.ArgumentParser(description="Поиск ESP-01S на COM-порту")
    ap.add_argument("-p", "--port", default="COM6")
    ap.add_argument("--loopback", action="store_true",
                    help="тест переходника: замкнуть TX и RX между собой")
    args = ap.parse_args()

    if args.loopback:
        print(f"=== Loopback-тест перехода {args.port} (TX замкнут на RX) ===")
        print(" ", loopback_check(args.port))
        return

    print(f"=== Поиск AT-отклика на {args.port} ===")
    found = None
    for baud in BAUDS:
        for dtr, rts in DTR_RTS:
            ans = try_at(args.port, baud, dtr, rts)
            if ans:
                print(f"  ОТКЛИК baud={baud} DTR={int(dtr)} RTS={int(rts)}:")
                print("   ", ans.replace("\r", "\\r").replace("\n", "\\n")[:200])
                found = (baud, dtr, rts)
                break
        if found:
            break
    if not found:
        print("  AT-отклика нет ни на одной скорости / комбинации DTR+RTS")

    print("\n=== Слушаю порт после сброса (74880, 3 с) ===")
    boot = listen_boot(args.port)
    if boot:
        print("  есть поток байтов:", boot[:120])
    else:
        print("  тишина: с TX модуля не приходит ничего")

    print("\n=== Проверка bootloader (esptool) ===")
    print(" ", bootloader_check(args.port))

    print("\nИТОГ:")
    if found:
        print(f"  модуль отвечает, рабочая скорость {found[0]}")
    elif boot:
        print("  модуль жив, но не отвечает на AT -> нужна AT-прошивка")
    else:
        print("  модуль не отвечает ничем -> проблема в питании/проводке (см. README.md)")


if __name__ == "__main__":
    main()
