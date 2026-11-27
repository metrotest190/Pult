#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Отправитель пакетов NeModbus — прогон контракта на стенде.

Контракт: Modules/ne_protocol/README.md. Формат (big-endian):

    A55A | 0001 | cmd u32 | len u16 | data[len] | crc32

CRC32 — стандартный (zlib), считается по заголовку и данным, без самого поля CRC.

Примеры:
    python -X utf8 tools/ne_send.py --hex set-pos 12.5    # только пакет, без порта
    python -X utf8 tools/ne_send.py -p COM5 set-pos 12.5
    python -X utf8 tools/ne_send.py -p COM5 set-hw -5
    python -X utf8 tools/ne_send.py -p COM5 --read get-pos

Проверка приёма пульта (ожидается: мусор/битые кадры — молчание,
порча с --garbage — ответ, разбор после ресинхронизации):
    python -X utf8 tools/ne_send.py -p COM5 --read get-pos --split 2
    python -X utf8 tools/ne_send.py -p COM5 --read get-pos --garbage 8
    python -X utf8 tools/ne_send.py -p COM5 --read get-pos --corrupt-crc
    python -X utf8 tools/ne_send.py -p COM5 --read get-pos --bad-version
    python -X utf8 tools/ne_send.py -p COM5 --read get-pos --truncate 8

GET-запросы повторяются при таймауте (по умолчанию 3 попытки, --retries N):
потеря ответа на линии не роняет прогон.

Ключевые события в Svix (нужен SVIX_API_KEY, см. tools/svix_webhooks.py):
    python -X utf8 tools/ne_send.py -p COM13 --read get-pos --webhook
"""
import argparse
import struct
import sys
import time
import zlib

START_WORD = 0xA55A
VERSION = 0x0001
MAX_DATA = 185

CMD = {
    "set-pos":    0x00000049,
    "set-strain": 0x0000004A,
    "set-deform": 0x0000009F,
    "set-hw":     0x00000046,
    "get-pos":    0x01000049,
    "get-strain": 0x0100004A,
    "get-deform": 0x0100009F,
    "get-hw":     0x01000046,
}
SET_FLOAT = ("set-pos", "set-strain", "set-deform")
GET_FLOAT = ("get-pos", "get-strain", "get-deform")


def build(cmd, data=b""):
    """Собрать пакет: заголовок, данные, CRC32."""
    if len(data) > MAX_DATA:
        raise ValueError("payload больше %d байт" % MAX_DATA)
    body = struct.pack(">HHIH", START_WORD, VERSION, cmd, len(data)) + data
    return body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def parse(buf, start=0):
    """Первый валидный пакет с позиции start -> (cmd, data, end) или None."""
    i = start
    while True:
        i = buf.find(b"\xA5\x5A", i)
        if i < 0:
            return None
        chunk = buf[i:]
        if len(chunk) < 10:
            return None
        ver, cmd, ln = struct.unpack(">HIH", chunk[2:10])
        if ver not in (1, 2) or ln > MAX_DATA:
            i += 1
            continue
        total = 10 + ln + 4
        if len(chunk) < total:
            return None
        body = chunk[:10 + ln]
        crc = struct.unpack(">I", chunk[10 + ln:total])[0]
        if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
            i += 1
            continue
        return cmd, chunk[10:10 + ln], i + total


def payload(command, value):
    """Payload по типу команды: float32 / int16 / пусто."""
    if command in SET_FLOAT:
        if value is None:
            sys.exit("%s: нужно значение" % command)
        return struct.pack(">f", value)
    if command == "set-hw":
        if value is None:
            sys.exit("set-hw: нужно целое значение")
        return struct.pack(">h", int(value))
    if value is not None:
        sys.exit("%s: значение не нужно" % command)
    return b""


def describe(cmd, data):
    """Читаемый вид ответа пульта."""
    names = {v: k for k, v in CMD.items()}
    name = names.get(cmd, "0x%08X" % cmd)
    if name in GET_FLOAT and len(data) == 4:
        return "%s -> %.4f" % (name, struct.unpack(">f", data)[0])
    if name == "get-hw" and len(data) == 2:
        return "%s -> %d" % (name, struct.unpack(">h", data)[0])
    return "%s, data=%s" % (name, data.hex(" ").upper())


def corrupt(pkt, bad_version=False, bad_crc=False, garbage=0, truncate=None):
    """Порча кадра для проверки приёмника.

    Порядок важен: версия пересобирает CRC (иначе поймается не та ошибка), затем
    портится CRC, затем кадр обрезается, затем добавляется мусор впереди.
    Мусор не содержит пары A5 5A, чтобы не подменить стартовое слово.
    """
    out = pkt
    if bad_version:
        out = out[:2] + struct.pack(">H", 0) + out[4:]
        out = out[:-4] + struct.pack(">I", zlib.crc32(out[:-4]) & 0xFFFFFFFF)
    if bad_crc:
        out = out[:-1] + bytes([out[-1] ^ 0xFF])
    if truncate is not None:
        out = out[:max(0, truncate)]
    if garbage > 0:
        pattern = bytes((0x11, 0x22, 0x33, 0x44, 0x5A, 0x00, 0x7E, 0xA4))
        out = (pattern * (garbage // len(pattern) + 1))[:garbage] + out
    return out


def webhook_response(sender, name, cmd, data, port):
    """Увести ответ пульта в Svix (--webhook)."""
    sender.send("pult.response", {
        "command": name,
        "cmd": "0x%08X" % cmd,
        "port": port,
        "data_hex": data.hex(" ").upper(),
        "text": describe(cmd, data),
    })


def main():
    ap = argparse.ArgumentParser(
        description="Отправитель пакетов NeModbus (USART1, 115200 8N1)")
    ap.add_argument("command", choices=sorted(CMD))
    ap.add_argument("value", nargs="?", type=float, help="значение для set-*")
    ap.add_argument("-p", "--port", help="COM-порт, например COM5")
    ap.add_argument("-b", "--baud", type=int, default=115200)
    ap.add_argument("--hex", action="store_true",
                    help="только напечатать пакет, порт не открывать")
    ap.add_argument("--read", action="store_true",
                    help="дождаться ответа и разобрать его")
    ap.add_argument("-t", "--timeout", type=float, default=1.0,
                    help="ожидание ответа, с (по умолчанию 1.0)")
    ap.add_argument("--repeat", type=int, default=1,
                    help="отправить пакет N раз (для set-*)")
    ap.add_argument("--retries", type=int, metavar="N",
                    help="попыток при таймауте (по умолчанию 3 для get-*, "
                         "1 для set-*)")
    ap.add_argument("--split", type=float, metavar="MS",
                    help="слать по одному байту с паузой MS мс "
                         "(проверка склейки пакета через границы опроса)")
    ap.add_argument("--garbage", type=int, default=0, metavar="N",
                    help="добавить N байт мусора перед пакетом")
    ap.add_argument("--truncate", type=int, metavar="N",
                    help="обрезать пакет до N байт")
    ap.add_argument("--corrupt-crc", action="store_true",
                    help="испортить CRC (пульт должен молчать)")
    ap.add_argument("--bad-version", action="store_true",
                    help="версия 0x0000 с верным CRC (пульт должен молчать)")
    ap.add_argument("--webhook", action="store_true",
                    help="отправить ответ и таймаут в Svix (нужен SVIX_API_KEY)")
    args = ap.parse_args()

    sender = None
    if args.webhook:
        try:
            from svix_webhooks import WebhookSender
        except ImportError:
            sys.exit("нет svix: python -m pip install svix")
        sender = WebhookSender.from_env()
        if sender is None:
            sys.exit("SVIX_API_KEY не задан в окружении — вебхуки выключены")

    cmd = CMD[args.command]
    pkt = build(cmd, payload(args.command, args.value))
    # Длина payload в ответе: float32 для get-*, int16 для get-hw.
    expect_len = 0
    if args.command in GET_FLOAT:
        expect_len = 4
    elif args.command == "get-hw":
        expect_len = 2
    if (args.corrupt_crc or args.bad_version or args.garbage > 0
            or args.truncate is not None):
        pkt = corrupt(pkt, args.bad_version, args.corrupt_crc,
                      args.garbage, args.truncate)
        print("tx (порча кадра): %s" % pkt.hex(" ").upper())
    else:
        print("tx: %s" % pkt.hex(" ").upper())

    # Повтор по таймауту: потерянный ответ GET не должен ронять прогон.
    if args.retries is None:
        tries = 3 if (args.command in GET_FLOAT
                      or args.command == "get-hw") else 1
    else:
        tries = args.retries
    tries = max(1, tries)

    if args.hex:
        return
    if not args.port:
        sys.exit("нужен --port (или --hex, чтобы только напечатать пакет)")

    try:
        import serial
    except ImportError:
        sys.exit("нет pyserial: python -m pip install pyserial")

    with serial.Serial(args.port, args.baud, timeout=0.05) as port:
        for attempt in range(1, tries + 1):
            if attempt > 1:
                print("повтор %d/%d (ответа не было за %.1f с)"
                      % (attempt, tries, args.timeout))
            for _ in range(max(1, args.repeat)):
                if args.split is not None:
                    for b in pkt:
                        port.write(bytes([b]))
                        port.flush()
                        time.sleep(args.split / 1000.0)
                else:
                    port.write(pkt)
                    port.flush()
            if not args.read:
                return

            deadline = time.time() + args.timeout
            buf = b""
            pos = 0
            while time.time() < deadline:
                buf += port.read(port.in_waiting or 1)
                while True:
                    got = parse(buf, pos)
                    if got is None:
                        break
                    rx_cmd, rx_data, pos = got
                    # Полудуплекс RS-485: собственный запрос возвращается эхом —
                    # тот же код, но с payload запроса (у GET_* — пустым).
                    # Эхо пропускаем, настоящий ответ ждём дальше.
                    if len(rx_data) != expect_len:
                        continue
                    print("rx: %s" % describe(rx_cmd, rx_data))
                    if sender is not None:
                        webhook_response(sender, args.command, rx_cmd, rx_data,
                                         args.port)
                    return
                if pos > 4096:
                    buf, pos = buf[pos:], 0
        if sender is not None:
            sender.send("pult.link.timeout", {
                "command": args.command, "port": args.port,
                "timeout_s": args.timeout,
            })
        sys.exit("ответа нет: %d попыток по %.1f с" % (tries, args.timeout))


if __name__ == "__main__":
    main()
