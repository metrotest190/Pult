#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Команды ne_protocol пульту через Wi-Fi (ESP-01S, TCP-мост).

ESP-01S прошит tools/esp01s/firmware/pult_esp_bridge и отдаёт порт 5000:
всё, что пришло в сокет, уходит в UART шины пульта, всё, что пришло с шины,
возвращается в сокет. Кадры те же, что у tools/ne_send.py по COM-порту.

Примеры:
    python -X utf8 tools/esp01s/pult_tcp.py set-hw 5
    python -X utf8 tools/esp01s/pult_tcp.py set-hw 0
    python -X utf8 tools/esp01s/pult_tcp.py --read get-pos
    python -X utf8 tools/esp01s/pult_tcp.py -H 192.168.4.1 monitor --seconds 20
    python -X utf8 tools/esp01s/pult_tcp.py --hex set-hw 5
"""
import argparse
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ne_send  # noqa: E402  (путь добавляется выше)


def open_link(host, port, timeout):
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(0.05)
    return s


def expected_len(action):
    if action in ne_send.GET_FLOAT:
        return 4
    if action == "get-hw":
        return 2
    return 0


def read_response(sock, action, timeout):
    """Ждать ответ на GET: свой кадр Wi-Fi не отражает, но фильтр по длине
    оставлен как в ne_send.py - на шине параллельно идёт обмен пульта."""
    want = expected_len(action)
    deadline = time.time() + timeout
    buf = b""
    pos = 0
    while time.time() < deadline:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            chunk = b""
        if chunk:
            buf += chunk
        while True:
            got = ne_send.parse(buf, pos)
            if got is None:
                break
            rx_cmd, rx_data, pos = got
            if want and len(rx_data) != want:
                continue
            print("rx: %s" % ne_send.describe(rx_cmd, rx_data))
            return True
        if pos > 4096:
            buf, pos = buf[pos:], 0
    return False


def monitor(sock, seconds):
    """Печать всего, что приходит с шины: разобранные кадры и сырые байты."""
    deadline = time.time() + seconds if seconds else None
    buf = b""
    pos = 0
    frames = 0
    noise = 0
    print("слушаю шину через мост... (Ctrl+C для выхода)")
    try:
        while deadline is None or time.time() < deadline:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                chunk = b""
            if not chunk:
                continue
            buf += chunk
            while True:
                got = ne_send.parse(buf, pos)
                if got is None:
                    break
                rx_cmd, rx_data, pos = got
                frames += 1
                print("[%7.3f] %s" % (time.time(), ne_send.describe(rx_cmd, rx_data)))
            if pos > 4096:
                raw = buf[:pos]
                pos = 0
                buf = b""
                if raw:
                    noise += len(raw)
                    print("[%7.3f] сырые байты: %s" % (time.time(), raw.hex(" ").upper()))
    except KeyboardInterrupt:
        pass
    print("кадров: %d, байт вне кадров: %d" % (frames, noise))


def main():
    ap = argparse.ArgumentParser(
        description="ne_protocol через Wi-Fi (TCP-мост ESP-01S)")
    ap.add_argument("action", choices=sorted(ne_send.CMD) + ["monitor"])
    ap.add_argument("value", nargs="?", type=float, help="значение для set-*")
    ap.add_argument("-H", "--host", default="192.168.4.1",
                    help="адрес ESP (по умолчанию 192.168.4.1 в режиме AP)")
    ap.add_argument("-P", "--port", type=int, default=5000,
                    help="порт моста (по умолчанию 5000)")
    ap.add_argument("--hex", action="store_true",
                    help="только напечатать кадр, к сети не подключаться")
    ap.add_argument("--read", action="store_true",
                    help="дождаться ответа на GET-команду")
    ap.add_argument("-t", "--timeout", type=float, default=1.0,
                    help="ожидание ответа, с (по умолчанию 1.0)")
    ap.add_argument("--retries", type=int,
                    help="попыток для GET (по умолчанию 3)")
    ap.add_argument("--seconds", type=float, default=0,
                    help="monitor: сколько слушать (0 - до Ctrl+C)")
    args = ap.parse_args()

    if args.action == "monitor":
        with open_link(args.host, args.port, 3.0) as sock:
            monitor(sock, args.seconds)
        return

    pkt = ne_send.build(ne_send.CMD[args.action],
                        ne_send.payload(args.action, args.value))
    print("tx: %s" % pkt.hex(" ").upper())
    if args.hex:
        return

    tries = args.retries if args.retries is not None else (
        3 if expected_len(args.action) else 1)
    tries = max(1, tries)

    with open_link(args.host, args.port, 3.0) as sock:
        for attempt in range(1, tries + 1):
            if attempt > 1:
                print("повтор %d/%d (ответа не было за %.1f с)"
                      % (attempt, tries, args.timeout))
            sock.sendall(pkt)
            if not args.read:
                return
            if read_response(sock, args.action, args.timeout):
                return
    sys.exit("ответа нет: %d попыток по %.1f с" % (tries, args.timeout))


if __name__ == "__main__":
    main()
