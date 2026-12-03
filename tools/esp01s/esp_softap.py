#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Превращает ESP-01S в точку доступа с сервером и принимает смартфон.

Сценарий A (по умолчанию, режим ap):
  ESP-01S сам создаёт Wi-Fi сеть. Телефон подключается к ней, как к роутеру,
  и открывает в браузере http://192.168.4.1 - получает страницу состояния.
  Интернет с телефона в этот момент недоступен (телефон в сети модуля).

Сценарий B (режим sta, ключи --ssid/--psk):
  ESP-01S подключается к домашней Wi-Fi сети, роутер выдаёт ему адрес вида
  192.168.1.X. Телефон остаётся в домашней сети и открывает http://192.168.1.X
  - интернет не теряется, этот вариант удобнее для постоянной работы.

Запуск:
    python -X utf8 tools/esp01s/esp_softap.py -p COM6
    python -X utf8 tools/esp01s/esp_softap.py -p COM6 --ssid MOY_WIFI --psk secret
"""

import argparse
import re
import sys
import threading
import time

import serial

IPD_RE = re.compile(rb"\+IPD,(\d+),(\d+):", re.S)


class AtLink:
    """Обмен AT-командами с модулем через последовательный порт."""

    def __init__(self, port, baud=115200):
        self.p = serial.Serial(port, baud, timeout=0.05)
        self.p.dtr = False
        self.p.rts = False
        self.buf = b""
        self.lock = threading.Lock()

    def reset(self):
        time.sleep(0.2)
        self.p.reset_input_buffer()
        self.buf = b""

    def write(self, data):
        with self.lock:
            self.p.write(data)
            self.p.flush()

    def read_some(self, max_bytes=512):
        """Читает байты из порта в общий буфер, возвращает новые байты."""
        chunk = self.p.read(max_bytes)
        if chunk:
            self.buf += chunk
        return chunk

    def command(self, cmd, wait=1.5, timeout=8.0):
        """Отправляет команду и ждёт OK/ERROR. Возвращает (ok, ответ)."""
        self.reset()
        self.write(cmd.encode() + b"\r\n")
        end = time.time() + timeout
        while time.time() < end:
            self.read_some()
            up = self.buf.upper()
            if b"OK" in up or b"ERROR" in up or b"FAIL" in up:
                ans = self.buf.decode("utf-8", "replace").strip()
                self.buf = b""
                return (b"OK" in up and b"ERROR" not in up and b"FAIL" not in up), ans
            time.sleep(0.02)
        ans = self.buf.decode("utf-8", "replace").strip()
        self.buf = b""
        return False, ans or "(таймаут, модуль молчит)"

    def wait_prompt(self, timeout=3.0):
        """Ждёт символ '>' от CIPSEND."""
        end = time.time() + timeout
        while time.time() < end:
            self.read_some()
            if b">" in self.buf:
                self.buf = b""
                return True
            time.sleep(0.02)
        return False


PAGE = """HTTP/1.1 200 OK\r
Content-Type: text/html; charset=utf-8\r
Connection: close\r
\r
<!DOCTYPE html><html><head><meta charset=utf-8>\
<meta name=viewport content="width=device-width,initial-scale=1">\
<meta http-equiv=refresh content=3>\
<title>ESP-01S пульт</title>\
<style>body{font-family:sans-serif;background:#111;color:#eee;padding:16px}\
a{display:block;padding:14px;margin:10px 0;background:#226;color:#fff;\
text-decoration:none;border-radius:10px;text-align:center}\
pre{background:#000;padding:10px;border-radius:8px;white-space:pre-wrap}</style>\
</head><body><h2>ESP-01S + STM32 пульт</h2>\
<pre>последняя команда: {cmd}
всего подключений: {n}</pre>\
<a href="/led/1">ВКЛ</a><a href="/led/0">ВЫКЛ</a>\
<a href="/st">ОПРОСИТЬ СОСТОЯНИЕ</a></body></html>\r
"""


def send_to_client(link, cid, body):
    """Отправляет body клиенту cid через AT+CIPSEND."""
    ok, ans = link.command(f"AT+CIPSEND={cid},{len(body)}", wait=0.6, timeout=5.0)
    if not ok and not link.wait_prompt():
        print(f"  клиент #{cid}: CIPSEND не принял команду ({ans})")
        return False
    link.write(body.encode())
    ok2, ans2 = (False, "")
    end = time.time() + 5.0
    while time.time() < end:
        link.read_some()
        up = link.buf.upper()
        if b"SEND OK" in up or b"SEND FAIL" in up:
            ok2 = b"SEND OK" in up
            link.buf = b""
            break
        time.sleep(0.02)
    if not ok2:
        print(f"  клиент #{cid}: отправка не подтверждена")
    return ok2


def main():
    ap = argparse.ArgumentParser(description="ESP-01S как точка доступа + сервер")
    ap.add_argument("-p", "--port", default="COM6")
    ap.add_argument("-b", "--baud", type=int, default=115200)
    ap.add_argument("--mode", choices=("ap", "sta"), default="ap",
                    help="ap - свою сеть (по умолчанию), sta - клиент домашней сети")
    ap.add_argument("--ssid", default="PULT_ESP", help="имя сети")
    ap.add_argument("--psk", default="12345678", help="пароль, минимум 8 символов")
    ap.add_argument("--channel", type=int, default=1)
    ap.add_argument("--http-port", type=int, default=80,
                    help="порт сервера: 80 = открывается браузером телефона")
    args = ap.parse_args()

    try:
        link = AtLink(args.port, args.baud)
    except serial.SerialException as exc:
        print(f"Не открыть {args.port}: {exc}")
        return 1

    print(f"Порт {args.port} @ {args.baud}. Ищу модуль...")
    ok, ans = link.command("AT")
    if not ok:
        # часто модуль живёт на 9600 (старые прошивки)
        print(f"  на {args.baud} нет ответа ({ans}), пробую 9600")
        link.p.baudrate = 9600
        ok, ans = link.command("AT")
        if not ok:
            print(f"Модуль не отвечает на AT: {ans}")
            print("Запусти сначала esp_probe.py - он покажет, жив ли модуль.")
            link.p.close()
            return 1

    _, ver = link.command("AT+GMR")
    print("Прошивка:", ver.replace("\r\n", " | ")[:160])

    if args.mode == "ap":
        print(f"Создаю сеть '{args.ssid}' (пароль {args.psk})...")
        link.command("AT+CWMODE=2")
        ok, ans = link.command(
            f'AT+CWSAP="{args.ssid}","{args.psk}",{args.channel},4', timeout=10.0)
        if not ok:
            print(f"  CWSAP: {ans}")
        addr = "192.168.4.1"
    else:
        print(f"Подключаюсь к домашней сети '{args.ssid}'...")
        link.command("AT+CWMODE=1")
        ok, ans = link.command(f'AT+CWJAP="{args.ssid}","{args.psk}"', timeout=25.0)
        print("  CWJAP:", ans.replace("\r\n", " | ")[:200])
        if not ok:
            print("Не удалось подключиться. Проверь имя сети, пароль и что сеть 2.4 ГГц.")
            link.p.close()
            return 1
        _, ip = link.command("AT+CIFSR")
        m = re.search(r"192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|"
                      r"172\.(1[6-9]|2\d|3[01])\.\d+\.\d+", ip)
        addr = m.group(0) if m else "(неизвестен, смотри AT+CIFSR)"

    link.command("AT+CIPMUX=1")
    ok, ans = link.command(f"AT+CIPSERVER=1,{args.http_port}")
    if not ok:
        print(f"Сервер не поднялся: {ans}")
    link.command("AT+CIPMODE=0")

    print("\n" + "=" * 58)
    print("ГОТОВО. Теперь на смартфоне:")
    if args.mode == "ap":
        print(f"  1. Настройки Wi-Fi -> подключиться к сети '{args.ssid}'"
              f" (пароль {args.psk})")
        print(f"  2. Открыть браузер:  http://{addr}")
    else:
        print(f"  1. Убедиться, что телефон в той же Wi-Fi сети, что и модуль")
        print(f"  2. Открыть браузер:  http://{addr}")
    print(f"  Порт сервера: {args.http_port}"
          + ("  (если не 80, добавь :порт в адрес)" if args.http_port != 80 else ""))
    print(f"  Или TCP-тестером (приложения TCP/UDP Client) на {addr}:{args.http_port}")
    print("  Ctrl+C - остановить. Модуль остаётся точкой доступа до выключения.")
    print("=" * 58 + "\n")

    hits = 0
    try:
        while True:
            link.read_some()
            m = IPD_RE.search(link.buf)
            if not m:
                # служебные сообщения о подключениях
                if b", CONNECT" in link.buf or b", CLOSED" in link.buf:
                    txt = link.buf.decode("utf-8", "replace").strip()
                    print(f"[{time.strftime('%H:%M:%S')}] {txt}")
                    link.buf = b""
                elif len(link.buf) > 4096:
                    link.buf = b""
                time.sleep(0.01)
                continue
            cid = int(m.group(1))
            ln = int(m.group(2))
            start = m.end()
            while len(link.buf) - start < ln:
                link.read_some(512)
                time.sleep(0.01)
            payload = link.buf[start:start + ln]
            link.buf = link.buf[start + ln:]
            hits += 1
            text = payload.decode("utf-8", "replace")
            print(f"[{time.strftime('%H:%M:%S')}] клиент #{cid}: {text[:160]!r}")

            if text.startswith("GET "):
                path = text.split(" ")[1]
                cmd = path.strip("/").replace("/", " ") or "-"
                body = PAGE.format(cmd=cmd, n=hits)
                send_to_client(link, cid, body)
                time.sleep(0.4)
                link.command(f"AT+CIPCLOSE={cid}", wait=1.0, timeout=3.0)
            else:
                send_to_client(link, cid, f"ECHO:{text}\r\nOK\r\n")
    except KeyboardInterrupt:
        print("\nОстанавливаю сервер...")
        link.command("AT+CIPSERVER=0", timeout=3.0)
    finally:
        link.p.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
