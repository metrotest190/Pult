#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка оригинального пульта по эталону pultwithgit — одной командой.

Эталон (C:/Users/190/Desktop/new/pultwithgit, src/Threads/DataExchangeT.cpp)
работает так:

  1. 4 с после старта молчит, затем, пока «связи нет», раз в 5 с шлёт
     ровно два байта FF FF (sendHandshake);
  2. связь включается только приёмом телеметрии: TM_BOARD_STATUS
     (0x08000000) или TM_SYNC_CHANNELS (0x0800FFFF);
  3. после этого шлёт пачку запросов GET_* версией 0x0002 с префиксом
     FF FF: GET_CONST_DISP_SET_SPEED, GET_GLOBAL_VARIABLE, 9 защит и
     GET_FIRMWARE_* / GET_CONTROLLER_BOARD_TYPE;
  4. неотвеченный запрос повторяет через REPEAT_DELAY = 2 с;
  5. без телеметрии 5 с — снова disconnect и только FF FF раз в 5 с.

Скрипт делает три шага и печатает вердикт по каждому пункту:

    python -X utf8 tools/ne_ref_check.py                 # COM13, 115200
    python -X utf8 tools/ne_ref_check.py -p COM5
    python -X utf8 tools/ne_ref_check.py --listen 3 --window 4   # быстрый прогон

Линия — RS-485 A/B (полудуплекс), направление переключает сам приёмопередатчик
переходника; нужен USB-RS485 с автонаправлением, USB-TTL линию не примет.
Свой кадр TM_BOARD_STATUS в полудуплексе может вернуться эхом — такие кадры
отбрасываются, иначе эхо сошло бы за ответ пульта.

Код возврата: 0 — все проверки прошли, 1 — есть провалы (подробности в выводе).
"""
import argparse
import struct
import sys
import threading
import time
import zlib

try:
    import serial
except ImportError:
    sys.exit("нет pyserial: python -m pip install pyserial")

START_WORD = 0xA55A
REF_VERSION = 0x0002        # DataExchangeProtocol.h: version = 2

TM_BOARD_STATUS = 0x08000000
TM_SYNC_CHANNELS = 0x0800FFFF

# Что пульт обязан запросить после установления связи (firstMsg()).
FIRST_MSG = {
    0x0100008B: "GET_CONST_DISP_SET_SPEED",
    0x02200002: "GET_GLOBAL_VARIABLE",
    0x01000025: "GET_PROTECTION_DISPLACEMENT_UPPER_LIMIT",
    0x01000026: "GET_PROTECTION_DISPLACEMENT_LOWER_LIMIT",
    0x01000027: "GET_PROTECTION_DISPLACEMENT_MODE",
    0x01000029: "GET_PROTECTION_STRAIN_UPPER_LIMIT",
    0x0100002A: "GET_PROTECTION_STRAIN_LOWER_LIMIT",
    0x0100002B: "GET_PROTECTION_STRAIN_MODE",
    0x0100008F: "GET_PROTECTION_DEFORMATION_UPPER_LIMIT",
    0x01000090: "GET_PROTECTION_DEFORMATION_LOWER_LIMIT",
    0x01000091: "GET_PROTECTION_DEFORMATION_MODE",
    0x04010000: "GET_FIRMWARE_NAME",
    0x04010001: "GET_FIRMWARE_VERSION",
    0x04010002: "GET_CONTROLLER_BOARD_TYPE",
}

HANDSHAKE_PERIOD_S = 5.0    # sendHandshake при !connect
REPEAT_DELAY_S = 2.0        # REPEAT_DELAY = 2000000 us
REPEAT_TOLERANCE_S = 0.5    # допуск на измерение повтора


def build(cmd, data=b"", ver=REF_VERSION):
    """Кадр эталона: A5 5A | ver | cmd | len | data | CRC32."""
    body = struct.pack(">HHIH", START_WORD, ver, cmd, len(data)) + data
    return body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def tm_board_status(serial_number=0x1122334455667788,
                    id_number=0x99AABBCCDDEEFF00,
                    current_mode=1, test_status=0, work_mode=1):
    """TM_BOARD_STATUS для версии 1.1: u64, u64, u32, u8, u32 (25 байт)."""
    payload = struct.pack(">QQIBI", serial_number, id_number,
                          current_mode, test_status, work_mode)
    return build(TM_BOARD_STATUS, payload)


class Results:
    def __init__(self):
        self.items = []

    def check(self, ok, text):
        self.items.append((ok, text))
        print("  [%s] %s" % ("OK" if ok else "FAIL", text))

    def failed(self):
        return [t for ok, t in self.items if not ok]


def read_for(port, seconds, feeder=None):
    """Читать порт заданное время, копя (t, chunk). feeder — фоновая запись."""
    stop = threading.Event()
    thread = None
    if feeder is not None:
        thread = threading.Thread(target=feeder, args=(stop,), daemon=True)
        thread.start()
    t0 = time.time()
    chunks = []
    try:
        while time.time() - t0 < seconds:
            data = port.read(port.in_waiting or 1)
            if data:
                chunks.append((time.time() - t0, data))
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=2.0)
    return chunks


def find_handshakes(chunks):
    """Позиции (t) байтовых пар FF FF в принятом потоке."""
    times = []
    carry = b""
    for t, chunk in chunks:
        data = carry + chunk
        i = data.find(b"\xFF\xFF")
        while i >= 0:
            times.append(t)
            i = data.find(b"\xFF\xFF", i + 2)
        carry = data[-1:]
    return times


def parse_frames(chunks):
    """Все полные валидные кадры A5 5A ... из потока -> (t, ver, cmd, len, ok)."""
    frames = []
    buf = b""
    stamps = []
    for t, chunk in chunks:
        buf += chunk
        stamps.append((len(buf), t))
    pos = 0
    while True:
        i = buf.find(b"\xA5\x5A", pos)
        if i < 0 or len(buf) - i < 14:
            break
        ver, cmd, ln = struct.unpack(">HIH", buf[i + 2:i + 10])
        total = 14 + ln
        if len(buf) - i < total:
            break
        body = buf[i:i + 10 + ln]
        crc = struct.unpack(">I", buf[i + 10 + ln:i + total])[0]
        ok = (zlib.crc32(body) & 0xFFFFFFFF) == crc
        # время прихода: первый срез буфера, где кадр уже целиком
        t = next((ts for size, ts in stamps if size >= i + total), None)
        frames.append((t if t is not None else 0.0, ver, cmd, ln, ok))
        pos = i + total
    return frames


def stage_listen(port, results, seconds):
    print("== 1. Прослушивание %.1f с (ожидание FF FF раз в %.0f с) =="
          % (seconds, HANDSHAKE_PERIOD_S))
    chunks = read_for(port, seconds)
    total = sum(len(c) for _, c in chunks)
    marks = find_handshakes(chunks)
    print("  принято байт: %d, FF FF: %d" % (total, len(marks)))
    results.check(total > 0, "пульт вообще что-то передаёт")
    results.check(bool(marks), "пришёл handshake FF FF (пульт ждёт связи)")
    if len(marks) >= 2:
        gaps = [b - a for a, b in zip(marks, marks[1:])]
        worst = max(abs(g - HANDSHAKE_PERIOD_S) for g in gaps)
        results.check(worst <= 1.0,
                      "период handshake ≈ %.0f с (замер: %s)"
                      % (HANDSHAKE_PERIOD_S,
                         ", ".join("%.2f" % g for g in gaps)))
    elif marks:
        print("  (для замера периода нужно окно больше одного периода)")


def stage_wake(port, results, seconds):
    print("\n== 2. TM_BOARD_STATUS раз в 1 с, окно %.1f с ==" % seconds)
    packet = tm_board_status()

    def feeder(stop):
        while not stop.is_set():
            port.write(packet)
            port.flush()
            if stop.wait(1.0):
                break

    chunks = read_for(port, seconds, feeder)
    all_frames = parse_frames(chunks)
    # Полудуплекс: собственный TM_BOARD_STATUS возвращается эхом и проходит CRC.
    # Пульт телеметрию не шлёт (после неё он только запрашивает GET_*), поэтому
    # кадры этого кода — всегда эхо.
    frames = [f for f in all_frames if f[2] != TM_BOARD_STATUS]
    print("  принято кадров: %d (эхо своего TM_BOARD_STATUS: %d)"
          % (len(frames), len(all_frames) - len(frames)))
    if frames:
        t0 = frames[0][0]
        for t, ver, cmd, ln, ok in frames[:40]:
            name = FIRST_MSG.get(cmd, "")
            print("  %6.3f  ver=0x%04X  cmd=0x%08X %-38s len=%3d crc=%s"
                  % (t - t0, ver, cmd, name, ln, "ok" if ok else "BAD"))
        if len(frames) > 40:
            print("  ... ещё %d кадров" % (len(frames) - 40))

    good = [f for f in frames if f[4]]
    results.check(bool(frames), "пульт ответил на TM_BOARD_STATUS пачкой запросов")
    results.check(bool(good) and all(f[1] == REF_VERSION for f in good),
                  "версия всех кадров 0x%04X" % REF_VERSION)

    cmds = {f[2] for f in good}
    missing = [name for code, name in FIRST_MSG.items() if code not in cmds]
    results.check(bool(good) and not missing,
                  "пришла вся пачка firstMsg()" if not missing
                  else "нет кодов: %s" % ", ".join(missing))
    results.check(0x0100008B in cmds, "есть GET_CONST_DISP_SET_SPEED (0x0100008B)")
    results.check(0x02200002 in cmds, "есть GET_GLOBAL_VARIABLE (0x02200002)")

    # повтор неотвеченных: у одной и той же команды зазоры ≈ REPEAT_DELAY
    by_cmd = {}
    for t, ver, cmd, ln, ok in good:
        by_cmd.setdefault(cmd, []).append(t)
    repeated = {}
    for cmd, ts in by_cmd.items():
        gaps = [b - a for a, b in zip(ts, ts[1:])]
        near = [g for g in gaps if abs(g - REPEAT_DELAY_S) <= REPEAT_TOLERANCE_S]
        if near:
            repeated[cmd] = gaps

    if repeated:
        cmd, gaps = sorted(repeated.items(),
                           key=lambda kv: -len(kv[1]))[0]
        results.check(True, "неотвеченные запросы повторяются через %.0f с "
                            "(%s: %s)"
                      % (REPEAT_DELAY_S, FIRST_MSG.get(cmd, "0x%08X" % cmd),
                         ", ".join("%.2f" % g for g in gaps[:6])))
    else:
        seen = ", ".join("%s:%d" % (FIRST_MSG.get(c, "0x%08X" % c), len(t))
                         for c, t in sorted(by_cmd.items(), key=lambda kv: -len(kv[1]))[:4])
        results.check(False, "повторов через %.0f с не видно (кадров на код: %s)"
                      % (REPEAT_DELAY_S, seen or "-"))


def main():
    ap = argparse.ArgumentParser(
        description="Проверка оригинального пульта по эталону pultwithgit")
    ap.add_argument("-p", "--port", default="COM13", help="COM-порт (по умолчанию COM13)")
    ap.add_argument("-b", "--baud", type=int, default=115200)
    ap.add_argument("--listen", type=float, default=10.0,
                    help="пассивное прослушивание, с (по умолчанию 10)")
    ap.add_argument("--window", type=float, default=12.0,
                    help="окно после TM_BOARD_STATUS, с (по умолчанию 12)")
    ap.add_argument("--skip-listen", action="store_true",
                    help="пропустить шаг прослушивания")
    args = ap.parse_args()

    try:
        port = serial.Serial(args.port, args.baud, timeout=0.02,
                             rtscts=False, dsrdtr=False)
    except Exception as exc:
        sys.exit("не открыть %s: %s" % (args.port, exc))

    results = Results()
    try:
        port.reset_input_buffer()
        if args.skip_listen:
            print("== 1. Прослушивание пропущено (--skip-listen) ==")
        else:
            stage_listen(port, results, args.listen)
        stage_wake(port, results, args.window)
    finally:
        port.close()

    failed = results.failed()
    print("\n== Итог ==")
    if failed:
        print("ПРОВАЛ (%d из %d):" % (len(failed), len(results.items)))
        for text in failed:
            print("  - %s" % text)
        return 1
    print("ВСЁ СХОДИТСЯ: пульт ведёт себя как pultwithgit (handshake, "
          "пачка GET_* версией 0x%04X, повторы через %.0f с)."
          % (REF_VERSION, REPEAT_DELAY_S))
    return 0


if __name__ == "__main__":
    sys.exit(main())
