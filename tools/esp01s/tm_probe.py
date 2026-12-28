#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Зонд телеметрии: как выжать из пульта кадр с силой (F) чаще 2 Гц.

Режим слежения на ESP (tools/esp01s/firmware/pult_esp_bridge) реагирует на F
только когда приходит TM_SYNC_CHANNELS, поэтому задержка упирается в период
этой телеметрии. Зонд отвечает на три вопроса:

  passive --seconds 10   какие кадры вообще есть на шине и с каким периодом
                         (в т. ч. TM_ASYNC_CHANNELS / TM_ADC_VALUES - вдруг
                         сила ходит по шине чаще, чем в TM_SYNC_CHANNELS);
  ask   --cmd HEX        слать один read-only запрос с периодом --every и
                         померить, приходит ли после него свежий кадр и за
                         сколько (это нижний предел реакции при опросе);
  scan                   прогнать список безопасных кандидатов по очереди и
                         показать, кто из них вызывает телеметрию.

Кадры движения зонд НЕ шлёт: только GET-запросы, рукопожатие FF FF и
параметры чтения. Но сам факт подключения к порту 5000 выключает на ESP режим
слежения (см. loop() в pult_esp_bridge.ino) - после зонда режим надо включить
снова.

Запуск:
    python -X utf8 tools/esp01s/tm_probe.py -H 192.168.18.13 passive
    python -X utf8 tools/esp01s/tm_probe.py -H 192.168.18.13 ask --cmd 0x0100008B --every 50
    python -X utf8 tools/esp01s/tm_probe.py -H 192.168.18.13 scan
"""
import argparse
import math
import os
import re
import socket
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ne_send  # noqa: E402

# Windows консоль в cp866 ломает кириллицу отчёта.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TM_SYNC_CHANNELS = 0x0800FFFF
TM_BOARD_STATUS = 0x08000000
# Типы каналов TM_SYNC_CHANNELS: 0x01 L, 0x02 F (сила), 0x03 D, 0x04 T.
FORCE_CHANNEL = 0x02
SIZES = {0x00: 4, 0x01: 8, 0x02: 8, 0x03: 4, 0x04: 2, 0x06: 8, 0x07: 4, 0x08: 2}

# Read-only кандидаты на опрос: коды из Modules/ne_protocol/ne_commands.h.
# GET_* пульт/плата отвечают тем же кодом команды, движения тут нет.
SCAN = [
    ("без запроса (пассивно)", None, None),
    ("рукопожатие FF FF", "raw", b"\xff\xff"),
    ("GET_CONST_DISP_SET_SPEED", 0x0100008B, b""),
    ("GET_GLOBAL_VARIABLE(7)", 0x02200002, bytes.fromhex("00000007")),
    ("GET_TCYCLE", 0x01001F00, b""),
    ("GET_DATA_DECIMATION_COEFF", 0x01000019, b""),
    ("GET_MODE", 0x01000001, b""),
    ("GET_TEST_SIGNAL_STRAIN_VALUE", 0x0100004A, b""),
]


def load_names():
    """Код -> имя команды из Modules/ne_protocol/pultwithgit_commands.md."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", "..", "Modules", "ne_protocol",
                        "pultwithgit_commands.md")
    names = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^([A-Z0-9_]+)\s+(0x[0-9A-Fa-f]{8})\s*$", line)
                if m:
                    names.setdefault(int(m.group(2), 16), m.group(1))
    except OSError:
        pass
    return names


NAMES = load_names()


def name_of(cmd):
    return NAMES.get(cmd, "?")


def channels(data):
    """Payload TM_SYNC_CHANNELS -> {тип канала: float}."""
    out = {}
    if len(data) < 3:
        return out
    count = data[0]
    chan_len = (data[1] << 8) | data[2]
    off = 3
    for _ in range(count):
        if off + 2 > len(data):
            break
        kind, fmt = data[off], data[off + 1]
        off += 2
        size = SIZES.get(fmt, 1)
        if off + size > len(data):
            break
        if fmt == 0x00:
            out[kind] = ne_send_f32(data[off:off + 4])
        off += size * chan_len
    return out


def ne_send_f32(b):
    import struct
    return struct.unpack(">f", b)[0]


class Link:
    """TCP-мост ESP: шлёт байты в шину и отдаёт всё, что пришло с шины."""

    def __init__(self, host, port):
        self.s = socket.create_connection((host, port), timeout=3)
        self.s.settimeout(0.02)
        self.buf = b""
        self.sent = set()      # наши кадры: полудуплекс возвращает эхо
        self.rx_bytes = 0      # всего байт с шины: кадры + рукопожатия + мусор
        self.frame_bytes = 0   # байты, вошедшие в кадры с верным CRC
        self.tail = b""        # последние байты вне кадров (напр. FF FF пульта)

    def close(self):
        self.s.close()

    def drain(self, quiet_ms=60):
        """Вычитать всё, что уже накопилось: иначе пауза между запросами
        попадёт в окно как «мгновенный отклик»."""
        t_end = time.monotonic() + quiet_ms / 1000.0
        while time.monotonic() < t_end:
            self.recv_frames()
            time.sleep(0.005)
        self.rx_bytes = 0
        self.frame_bytes = 0

    def send(self, raw):
        self.sent.add(raw)
        self.s.sendall(raw)

    def recv_frames(self):
        """Список (t, cmd, data, is_echo) - цельные кадры с шины."""
        out = []
        try:
            chunk = self.s.recv(8192)
        except socket.timeout:
            return out
        except OSError:
            return out
        if not chunk:
            return out
        t = time.monotonic()
        self.buf += chunk
        self.rx_bytes += len(chunk)
        pos = 0
        while True:
            got = ne_send.parse(self.buf, pos)
            if got is None:
                break
            cmd, data, end = got
            raw = self.buf[pos:end]
            self.frame_bytes += len(raw)
            out.append((t, cmd, data, raw in self.sent))
            pos = end
        self.tail = (self.tail + self.buf[pos:])[-64:]
        if pos:
            self.buf = self.buf[pos:]
        if len(self.buf) > 4096:      # мусор без стартового слова
            self.buf = self.buf[-512:]
        return out


def stats(values):
    if not values:
        return "-"
    return ("медиана %.0f мс, мин %.0f, макс %.0f"
            % (statistics.median(values) * 1000, min(values) * 1000,
               max(values) * 1000))


def payload_hex(data, limit=24):
    """Payload в hex + попытка прочитать как float/double/u32."""
    if not data:
        return "(пусто)"
    parts = [data[:limit].hex(" ").upper()]
    if len(data) >= 8:
        import struct
        d = struct.unpack(">d", data[:8])[0]
        if math.isfinite(d) and abs(d) < 1e12:
            parts.append("double=%g" % d)
    if len(data) >= 4:
        import struct
        f = struct.unpack(">f", data[:4])[0]
        u = struct.unpack(">I", data[:4])[0]
        if math.isfinite(f) and abs(f) < 1e9:
            parts.append("f32=%g" % f)
        parts.append("u32=%d" % u)
    return " ".join(parts)


def cmd_table(events, show_payload=()):
    """По каждой команде: частота и период между кадрами."""
    seen = {}
    for t, cmd, _data, echo in events:
        if echo:
            continue
        seen.setdefault(cmd, []).append(t)
    print("%-10s %-38s %6s %7s  %s" % ("cmd", "имя", "кадров", "Гц", "период"))
    for cmd, stamps in sorted(seen.items(), key=lambda kv: -len(kv[1])):
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        hz = (len(stamps) - 1) / (stamps[-1] - stamps[0]) if len(stamps) > 1 else 0
        print("0x%08X %-38s %6d %7.1f  %s"
              % (cmd, name_of(cmd)[:38], len(stamps), hz, stats(gaps)))
        if cmd in show_payload:
            for t, c, d, echo in events:
                if c == cmd and not echo:
                    print("           payload: %s" % payload_hex(d))
                    break
    return seen


def report_force(events):
    """Как ведёт себя сила F в приходящей телеметрии."""
    rows = [(t, channels(d).get(FORCE_CHANNEL))
            for t, c, d, echo in events if c == TM_SYNC_CHANNELS and not echo]
    raw = [f for _t, f in rows if f is not None]
    # В каналах реально встречаются NaN/Inf (проверено на стенде) - для ESP
    # это опасно: fabs(NaN) < порог == false и режим силы трогается с места.
    vals = [f for f in raw if math.isfinite(f)]
    bad = len(raw) - len(vals)
    if not vals:
        print("TM_SYNC_CHANNELS с конечным значением силы: нет")
        return
    print("F: %d кадров (не-чисел: %d), размах %.4f, шум (std) %.4f"
          % (len(vals), bad, max(vals) - min(vals),
             statistics.pstdev(vals) if len(vals) > 1 else 0.0))
    print("F (первые 40):", " ".join("%.4f" % v for v in vals[:40]))


def do_passive(link, seconds):
    print("слушаю шину %.1f с (клиент моста выключил режим слежения на ESP)"
          % seconds)
    t0 = time.monotonic()
    events = []
    while time.monotonic() - t0 < seconds:
        events.extend(link.recv_frames())
    frames = len([e for e in events if not e[3]])
    print("всего кадров: %d, байт с шины: %d" % (frames, link.rx_bytes))
    if not frames and link.rx_bytes:
        print("байты вне кадров ne_protocol: %s"
              % link.tail.hex(" ").upper())
        print("(например FF FF - рукопожатие пульта без установленной связи)")
    elif not frames:
        print("шина молчит: ни кадров, ни байтов - пульт/стенд не запитаны "
              "или ESP не на линии")
    cmd_table(events)
    report_force(events)


def do_ask(link, raw, seconds, every_ms, label):
    """Опрос: шлём raw каждые every_ms, мерим отклик шины."""
    print("опрос «%s» каждые %d мс в течение %.1f с" % (label, every_ms, seconds))
    tm_gaps, all_gaps = [], []
    events = []
    t_last = None
    t0 = time.monotonic()
    period = every_ms / 1000.0
    while time.monotonic() - t0 < seconds:
        link.drain(20)
        link.send(raw)
        t_last = time.monotonic()
        stop = time.monotonic() + period
        while time.monotonic() < stop:
            for ev in link.recv_frames():
                events.append(ev)
                if ev[3]:
                    continue
                dt = time.monotonic() - t_last
                all_gaps.append(dt)
                if ev[1] == TM_SYNC_CHANNELS:
                    tm_gaps.append(dt)
    print("пришло кадров: %d, ответов после запроса: %d"
          % (len([e for e in events if not e[3]]), len(all_gaps)))
    garbage = link.rx_bytes - link.frame_bytes
    print("байт вне кадров (обрыв/коллизия на полудуплексе): %d из %d (%.1f%%)"
          % (garbage, link.rx_bytes,
             100.0 * garbage / link.rx_bytes if link.rx_bytes else 0.0))
    print("любой кадр после запроса: %s" % stats(all_gaps))
    print("TM_SYNC_CHANNELS после запроса: %d шт, %s"
          % (len(tm_gaps), stats(tm_gaps)))
    answered = {c for _t, c, _d, e in events if not e} - {TM_SYNC_CHANNELS,
                                                          TM_BOARD_STATUS}
    cmd_table(events, show_payload=answered)
    report_force(events)


def do_burst(link, shots, window, gap):
    """Импульсный отклик: один FF FF - и слушаем window секунд.

    Показывает, идёт ли телеметрия пачкой по запросу (тогда ESP может просить
    редко и получать свежие кадры дёшево) или пачка не связана с запросом.
    """
    print("импульсный тест: %d выстрелов FF FF, окно %d мс, пауза %d мс"
          % (shots, window, gap))
    all_tm = []
    for i in range(shots):
        link.drain()
        base = time.monotonic()
        link.send(b"\xff\xff")
        events = []
        stop = time.monotonic() + window / 1000.0
        while time.monotonic() < stop:
            events.extend(link.recv_frames())
        tm = [(t - base) * 1000 for t, c, _d, echo in events
              if c == TM_SYNC_CHANNELS and not echo]
        other = {}
        for _t, c, _d, echo in events:
            if not echo and c != TM_SYNC_CHANNELS:
                other[name_of(c)] = other.get(name_of(c), 0) + 1
        all_tm += tm
        print("  #%d: TM x%d в (%s) мс после FF FF, прочее: %s"
              % (i + 1, len(tm),
                 " ".join("%.0f" % v for v in tm),
                 other if other else "нет"))
        time.sleep(gap / 1000.0)
    print("итого TM за %d выстрелов: %d (%.1f Гц на 1 с окна)"
          % (shots, len(all_tm), len(all_tm) / (shots * window / 1000.0)))
    gaps = sorted((b - a) for a, b in zip(all_tm, all_tm[1:]) if b - a < window)
    print("внутрипачечный период TM: %s" % stats(gaps))


def do_scan(link, seconds, every_ms):
    for label, cmd, data in SCAN:
        if cmd is None:
            do_passive(link, seconds)
        elif cmd == "raw":
            do_ask(link, data, seconds, every_ms, label)
        else:
            do_ask(link, ne_send.build(cmd, data or b""), seconds, every_ms,
                   "%s 0x%08X" % (label, cmd))
        print("-" * 72)


def main():
    ap = argparse.ArgumentParser(description="зонд телеметрии пульта через ESP")
    ap.add_argument("mode", choices=("passive", "ask", "scan", "burst"))
    ap.add_argument("-H", "--host", default="192.168.18.13",
                    help="адрес ESP (по умолчанию STA-адрес из прошлой сессии)")
    ap.add_argument("-P", "--port", type=int, default=5000)
    ap.add_argument("--seconds", type=float, default=8.0,
                    help="сколько слушать/опрашивать (по умолчанию 8)")
    ap.add_argument("--every", type=int, default=50,
                    help="ask: период опроса, мс (по умолчанию 50)")
    ap.add_argument("--cmd", default=None,
                    help="ask: код команды, напр. 0x0100008B")
    ap.add_argument("--data", default="",
                    help="ask: payload в hex, напр. 00000007")
    ap.add_argument("--raw", default="",
                    help="ask: сырые байты вместо кадра, напр. FFFF")
    ap.add_argument("--shots", type=int, default=6,
                    help="burst: сколько раз послать FF FF (по умолчанию 6)")
    ap.add_argument("--window", type=int, default=1000,
                    help="burst: окно прослушивания после запроса, мс")
    ap.add_argument("--gap", type=int, default=1200,
                    help="burst: пауза между выстрелами, мс")
    args = ap.parse_args()

    link = Link(args.host, args.port)
    try:
        if args.mode == "passive":
            do_passive(link, args.seconds)
        elif args.mode == "scan":
            do_scan(link, args.seconds, args.every)
        elif args.mode == "burst":
            do_burst(link, args.shots, args.window, args.gap)
        else:
            if args.raw:
                raw = bytes.fromhex(args.raw)
                label = "raw %s" % args.raw.upper()
            elif args.cmd:
                raw = ne_send.build(int(args.cmd, 16),
                                    bytes.fromhex(args.data))
                label = "0x%08X" % int(args.cmd, 16)
            else:
                sys.exit("ask: нужен --cmd (или --raw)")
            do_ask(link, raw, args.seconds, args.every, label)
    finally:
        link.close()


if __name__ == "__main__":
    main()
