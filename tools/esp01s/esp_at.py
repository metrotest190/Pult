#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Интерактивная AT-консоль для ESP-01S.

Всё, что набрано, отправляется в модуль с терминатором CRLF (как требует AT).
Ответы модуля печатаются с пометкой времени; непечатаемые байты показываются
как \\r \\n, чтобы видеть реальный формат ответа.

Запуск:
    python -X utf8 tools/esp01s/esp_at.py -p COM6 -b 115200

Полезные команды внутри консоли:
    AT                - проверка связи (ответ OK)
    AT+GMR            - версия прошивки
    AT+CWMODE?        - режим Wi-Fi (1=STA, 2=AP, 3=оба)
    AT+CWLAP          - список сетей (время ожидания увеличено)
    AT+RST            - перезагрузка
    help              - подсказка по командам
    Ctrl+C            - выход
"""

import argparse
import sys
import threading
import time

import serial

HELP = """Команды ESP-01S (AT):
  AT+CWMODE=<1|2|3>     режим: 1=клиент, 2=точка доступа, 3=оба
  AT+CWJAP="<ssid>","<pass>"   подключиться к домашней сети
  AT+CWSAP="<ssid>","<pass>",<канал>,<шифр>  свою сеть (шифр 4=WPA+WPA2)
  AT+CIPMUX=1           несколько соединений одновременно
  AT+CIPSERVER=1,8080   включить TCP-сервер
  AT+CIFSR              свои IP-адреса
  AT+GMR                версия прошивки
  AT+RST                перезагрузка
"""


def reader(port):
    """Фоновый поток: печатает всё, что приходит из модуля."""
    buf = b""
    last = time.time()
    while True:
        chunk = port.read(256)
        now = time.time()
        if chunk:
            buf += chunk
            last = now
        if buf and (not chunk or now - last > 0.12):
            text = buf.decode("utf-8", "replace")
            printable = text.replace("\r", "\\r").replace("\n", "\\n ")
            print(f"[{time.strftime('%H:%M:%S')}] {printable}")
            sys.stdout.flush()
            buf = b""
        if not chunk:
            time.sleep(0.01)


def main():
    ap = argparse.ArgumentParser(description="AT-консоль ESP-01S")
    ap.add_argument("-p", "--port", default="COM6")
    ap.add_argument("-b", "--baud", type=int, default=115200)
    ap.add_argument("--raw", action="store_true", help="не добавлять CRLF")
    args = ap.parse_args()

    try:
        port = serial.Serial(args.port, args.baud, timeout=0.1)
    except serial.SerialException as exc:
        print(f"Не открыть {args.port}: {exc}")
        print("Закрой другие программы (Monitor, Arduino IDE), которые держат порт.")
        return 1

    port.dtr = False
    port.rts = False
    print(f"Открыт {args.port} @ {args.baud}. "
          f"Набери AT и Enter для проверки. help - подсказка, Ctrl+C - выход.")

    t = threading.Thread(target=reader, args=(port,), daemon=True)
    t.start()

    try:
        for line in sys.stdin:
            line = line.rstrip("\r\n")
            if not line:
                continue
            low = line.strip().lower()
            if low == "help":
                print(HELP)
                continue
            data = line.encode("utf-8") if args.raw else (line + "\r\n").encode("utf-8")
            port.write(data)
            port.flush()
            # ждём длинных ответов (CWLAP сканирует до 5 с)
            time.sleep(1.0 if "CWLAP" not in line.upper() else 6.0)
    except KeyboardInterrupt:
        print("\nвыход")
    finally:
        port.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
