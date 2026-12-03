#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Живой логгер порта для ловли периодических всплесков ESP-01S.

Модуль может молчать, а потом выдать пачку байтов (короткое питание, плохой
контакт, brownout при старте Wi-Fi). Этот скрипт долго слушает порт и печатает
каждый всплеск с временем, так что можно в это время нажимать RST или шевелить
провода и видеть реакцию.

Запуск (60 с, по кругу по нескольким скоростям):
    python -X utf8 tools/esp01s/esp_monitor.py -p COM13 --seconds 60

Одна скорость подробно, с hex-дампом:
    python -X utf8 tools/esp01s/esp_monitor.py -p COM13 -b 74880 --hex --seconds 30
"""

import argparse
import binascii
import sys
import time

import serial

DEFAULT_BAUDS = (74880, 76800, 115200, 9600)


def readable_ratio(data):
    """Доля печатаемых байтов: высокий процент = скорость угадана."""
    if not data:
        return 0.0
    good = sum(1 for b in data if 32 <= b < 127 or b in (9, 10, 13))
    return good / len(data)


def main():
    ap = argparse.ArgumentParser(description="Живой логгер порта ESP-01S")
    ap.add_argument("-p", "--port", default="COM13")
    ap.add_argument("-b", "--baud", help="одна скорость вместо перебора")
    ap.add_argument("--seconds", type=float, default=30.0, help="общее время")
    ap.add_argument("--pass-seconds", type=float, default=2.0,
                    help="сколько слушать каждую скорость за проход")
    ap.add_argument("--hex", action="store_true", help="печатать hex-дамп")
    ap.add_argument("--ask", action="store_true",
                    help="шлать AT каждые полсекунды на каждой скорости")
    ap.add_argument("--stop-on-hit", action="store_true",
                    help="остановиться, как только появится читаемый текст")
    args = ap.parse_args()

    bauds = [int(args.baud)] if args.baud else list(DEFAULT_BAUDS)
    try:
        port = serial.Serial(args.port, bauds[0], timeout=0.05)
    except serial.SerialException as exc:
        print(f"Не открыть {args.port}: {exc}")
        return 1

    port.dtr = False
    port.rts = False
    print(f"Слушаю {args.port}, {args.seconds:.0f} с, скорости {bauds}.")
    print("Крути/поджимай провода и держи модуль в разъёме: как только контакт")
    print("появится, тут же пойдут байты. Формат: время | скорость | байт | %текст")
    print("")

    stats = {b: 0 for b in bauds}
    best = {b: 0.0 for b in bauds}
    end_all = time.time() + args.seconds
    idx = 0
    hit = None
    try:
        while time.time() < end_all:
            baud = bauds[idx % len(bauds)]
            idx += 1
            port.baudrate = baud
            time.sleep(0.05)
            port.reset_input_buffer()
            stop = time.time() + args.pass_seconds
            buf = b""
            while time.time() < stop:
                chunk = port.read(512)
                if chunk:
                    buf += chunk
                else:
                    time.sleep(0.005)
                if args.ask:
                    port.write(b"AT\r\n")
                    port.flush()
                    time.sleep(0.5)
            if not buf:
                continue
            stats[baud] += len(buf)
            ratio = readable_ratio(buf)
            best[baud] = max(best[baud], ratio)
            stamp = time.strftime("%H:%M:%S")
            flag = "  <== ЧИТАЕМО" if ratio > 0.9 else ""
            text = buf.decode("utf-8", "replace").replace("\r", "\\r").replace("\n", "\\n")
            print(f"{stamp} | {baud:>6} | {len(buf):>4} | {ratio * 100:5.1f}% | "
                  f"{text[:70]}{flag}")
            if args.hex:
                print(f"          hex: {binascii.hexlify(buf[:96]).decode()}")
            if args.stop_on_hit and ratio > 0.9:
                hit = (baud, buf)
                break
    except KeyboardInterrupt:
        print("\nпрервано")
    finally:
        port.close()

    if hit:
        print(f"\nПОЙМАЛО ЧИТАЕМЫЙ ТЕКСТ на {hit[0]} бод:")
        print(hit[1].decode("utf-8", "replace")[:600])
        if b"OK" in hit[1].upper() or b"READY" in hit[1].upper():
            print(f"\nAT-прошивка жива. Дальше: python -X utf8 "
                  f"tools/esp01s/esp_softap.py -p {args.port} -b {hit[0]}")
        return 0

    print("\nИТОГ по скоростям (байт / лучшая доля печатаемых):")
    for b in bauds:
        mark = ""
        if best[b] > 0.9:
            mark = "  <-- здесь модуль говорит читаемым текстом"
        print(f"  {b:>7}: {stats[b]:>6} / {best[b] * 100:5.1f}%{mark}")
    if not any(stats.values()):
        print("\nЗа время наблюдения порт молчал полностью.")
        print("Проверь мультиметром: на VCC и CH_PD должно быть ~3.3 В, GND общий.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
