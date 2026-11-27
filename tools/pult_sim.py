#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Имитатор пульта по эталону pultwithgit (src/Threads/DataExchangeT.cpp).

Пульт в эталоне — не ведомый Modbus и не отвечающий узел: он сам ведущий
обмена. Имитатор повторяет DataExchangeThread::threadExecute:

  1. 4 с после старта молчит (START_DELAY);
  2. пока связи нет — раз в 5 с шлёт ровно два байта FF FF (sendHandshake);
  3. связь включает приём телеметрии — TM_BOARD_STATUS (0x08000000) или
     TM_SYNC_CHANNELS (0x0800FFFF); получив её, шлёт пачку firstMsg() из 14
     запросов GET_* версией 0x0002, каждый с префиксом FF FF;
  4. неотвеченные запросы повторяет пачкой раз в 2 с (REPEAT_DELAY);
  5. 5 с без телеметрии — связь рвётся (downConnect), очередь запросов
     чистится, и снова только FF FF раз в 5 с;
  6. ответом считается любой валидный кадр с кодом запроса; он убирает
     запрос из очереди (getReceive).

Физика: USB-UART напрямую, без RS-485 — TX пульта на RX стенда, RX пульта на
TX стенда, общий GND, 115200 8N1, без flow control.

Запуск:
    python -X utf8 tools/pult_sim.py -p COM5
    python -X utf8 tools/pult_sim.py -p COM5 -v          # каждый кадр
    python -X utf8 tools/pult_sim.py --hex              # пачка кадрами, без порта
    python -X utf8 tools/pult_sim.py -p COM5 --send 0x02000017 --send 0x02000018

Остановка — Ctrl+C. Код возврата 0 при штатном выходе.
"""
import argparse
import struct
import sys
import time
import zlib

START_WORD = 0xA55A
DEFAULT_VERSION = 0x0002       # DataExchangeProtocol::version = 2, buildPacket -> V1
MAX_DATA = 185                 # UART_BUFFER_SIZE 200 - шапка 10 - CRC 4
PREAMBLE = b"\xff\xff"         # DataExchangeThread::SendExt / sendHandshake

TM_BOARD_STATUS = 0x08000000
TM_SYNC_CHANNELS = 0x0800FFFF
TELEMETRY = (TM_BOARD_STATUS, TM_SYNC_CHANNELS)

# firstMsg(): два запроса, девять защит, три запроса о плате — ровно в этом
# порядке эталон кладёт их в очередь повторов.
FIRST_MSG = [
    (0x0100008B, b"", "GET_CONST_DISP_SET_SPEED"),
    (0x02200002, b"\x00\x00\x00\x07", "GET_GLOBAL_VARIABLE"),
    (0x01000025, b"", "GET_PROTECTION_DISPLACEMENT_UPPER_LIMIT"),
    (0x01000026, b"", "GET_PROTECTION_DISPLACEMENT_LOWER_LIMIT"),
    (0x01000027, b"", "GET_PROTECTION_DISPLACEMENT_MODE"),
    (0x01000029, b"", "GET_PROTECTION_STRAIN_UPPER_LIMIT"),
    (0x0100002A, b"", "GET_PROTECTION_STRAIN_LOWER_LIMIT"),
    (0x0100002B, b"", "GET_PROTECTION_STRAIN_MODE"),
    (0x0100008F, b"", "GET_PROTECTION_DEFORMATION_UPPER_LIMIT"),
    (0x01000090, b"", "GET_PROTECTION_DEFORMATION_LOWER_LIMIT"),
    (0x01000091, b"", "GET_PROTECTION_DEFORMATION_MODE"),
    (0x04010000, b"", "GET_FIRMWARE_NAME"),
    (0x04010001, b"", "GET_FIRMWARE_VERSION"),
    (0x04010002, b"", "GET_CONTROLLER_BOARD_TYPE"),
]

NAMES = {cmd: name for cmd, _, name in FIRST_MSG}
NAMES.update({
    TM_BOARD_STATUS: "TM_BOARD_STATUS",
    TM_SYNC_CHANNELS: "TM_SYNC_CHANNELS",
})


def frame(cmd, data=b"", version=DEFAULT_VERSION):
    """Кадр эталона: A5 5A | ver | cmd | len | data | CRC32 (старший байт первым)."""
    body = struct.pack(">HHIH", START_WORD, version, cmd, len(data)) + data
    return body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def parse(buf):
    """Первый полный валидный кадр в буфере -> (cmd, data, end) или None.

    Версия 0 и data_len > 185 отбрасываются, как в findStartWord()/readData():
    у таких кадров в эталоне формат шапки другой, разбирать их нечем.
    """
    i = buf.find(b"\xA5\x5A")
    while i >= 0:
        if len(buf) - i < 10:
            return None
        ver, cmd, ln = struct.unpack(">HIH", buf[i + 2:i + 10])
        if ver == 0 or ln > MAX_DATA:
            i = buf.find(b"\xA5\x5A", i + 1)
            continue
        total = 14 + ln
        if len(buf) - i < total:
            return None
        body = buf[i:i + 10 + ln]
        crc = struct.unpack(">I", buf[i + 10 + ln:i + total])[0]
        if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
            i = buf.find(b"\xA5\x5A", i + 1)
            continue
        return cmd, buf[i + 10:i + 10 + ln], i + total
    return None


def describe(cmd, data):
    """Читаемый вид принятого кадра."""
    name = NAMES.get(cmd, "0x%08X" % cmd)
    if not data:
        return name
    if len(data) == 4:
        return "%s = %.4f" % (name, struct.unpack(">f", data)[0])
    if len(data) == 2:
        return "%s = %d" % (name, struct.unpack(">h", data)[0])
    return "%s: %s" % (name, data.hex(" ").upper())


class PultSim:
    """Автомат эталонного пульта: tick() — что передать, feed() — что принято.

    Время передаётся снаружи (time.monotonic в работе, счётчик в тестах),
    поэтому поведение проверяется без порта.
    """

    def __init__(self, version=DEFAULT_VERSION, start_delay=4.0,
                 handshake_period=5.0, repeat_delay=2.0, disconnect_time=5.0,
                 scripted=(), on_event=None):
        self.version = version
        self.start_delay = start_delay
        self.handshake_period = handshake_period
        self.repeat_delay = repeat_delay
        self.disconnect_time = disconnect_time
        self.scripted = list(scripted)
        self.on_event = on_event

        self.buf = b""
        self.started_at = None
        self.linked = False
        self.pending = []            # [(cmd, data, name)]
        self.scripted_left = []
        self.next_handshake = None
        self.next_batch = None
        self.last_telemetry = None

    # -- события --------------------------------------------------------
    def _event(self, kind, **fields):
        if self.on_event is not None:
            self.on_event(kind, **fields)

    # -- передача -------------------------------------------------------
    def tick(self, now):
        """Вернуть список кадров к отправке на этот момент (с префиксом FF FF)."""
        if self.started_at is None:
            self.started_at = now
            # Таймер рукопожатия в эталоне стартует после START_DELAY,
            # поэтому первое FF FF уходит через start_delay + 5 с.
            self.next_handshake = now + self.start_delay + self.handshake_period
            self._event("start")
            return []

        if now - self.started_at < self.start_delay:
            return []

        if not self.linked:
            if now >= self.next_handshake:
                self.next_handshake = now + self.handshake_period
                self._event("handshake")
                return [PREAMBLE]
            return []

        if now - self.last_telemetry > self.disconnect_time:
            self._event("disconnect")
            self.linked = False
            self.pending = []
            self.next_batch = None
            # В эталоне таймер рукопожатия не сбрасывается на связи, поэтому
            # после разрыва FF FF уходит сразу, а дальше снова раз в 5 с.
            self.next_handshake = now
            return []

        out = []

        if self.scripted_left:
            for cmd, data in self.scripted_left:
                out.append(PREAMBLE + frame(cmd, data, self.version))
                self._event("tx", cmd=cmd, name=NAMES.get(cmd, "0x%08X" % cmd),
                            batch=False)
            self.scripted_left = []

        if self.pending and (self.next_batch is None or now >= self.next_batch):
            self.next_batch = now + self.repeat_delay
            for cmd, data, name in self.pending:
                out.append(PREAMBLE + frame(cmd, data, self.version))
                self._event("tx", cmd=cmd, name=name, batch=True)

        return out

    # -- приём ----------------------------------------------------------
    def feed(self, chunk, now):
        """Принять байты; вернуть список кадров (cmd, data, name)."""
        self.buf += chunk
        got = []
        while True:
            parsed = parse(self.buf)
            if parsed is None:
                # Мусор без стартового слова не должен расти бесконечно.
                if len(self.buf) > 4096:
                    self.buf = self.buf[-2:]
                break
            cmd, data, end = parsed
            self.buf = self.buf[end:]
            name = NAMES.get(cmd, "0x%08X" % cmd)
            got.append((cmd, data, name))
            self._event("rx", cmd=cmd, name=name, data=data)
            if cmd in TELEMETRY:
                self._on_telemetry(now)
            else:
                self._ack(cmd)
        return got

    def _on_telemetry(self, now):
        self.last_telemetry = now
        if not self.linked:
            self.linked = True
            self.pending = list(FIRST_MSG)
            self.scripted_left = list(self.scripted)
            # Пачка уходит сразу: в эталоне send_time этих запросов уже старше
            # REPEAT_DELAY к моменту установления связи.
            self.next_batch = None
            self._event("connect")

    def _ack(self, cmd):
        for i, (pending_cmd, _data, name) in enumerate(self.pending):
            if pending_cmd == cmd:
                del self.pending[i]
                self._event("ack", cmd=cmd, name=name)
                return


def parse_send(text):
    """'0x02000017' или '0x00000049:41480000' -> (cmd, data)."""
    cmd_text, _, hex_text = text.partition(":")
    try:
        cmd = int(cmd_text, 0)
    except ValueError:
        sys.exit("--send: не разобрать код команды %r" % text)
    try:
        data = bytes.fromhex(hex_text.replace(" ", ""))
    except ValueError:
        sys.exit("--send: не разобрать payload %r" % hex_text)
    if len(data) > MAX_DATA:
        sys.exit("--send: payload больше %d байт" % MAX_DATA)
    return cmd, data


def main():
    ap = argparse.ArgumentParser(
        description="Имитатор пульта по эталону pultwithgit (UART, 115200 8N1)")
    ap.add_argument("-p", "--port", help="COM-порт, например COM5")
    ap.add_argument("-b", "--baud", type=int, default=115200)
    ap.add_argument("--version", type=lambda s: int(s, 0), default=DEFAULT_VERSION,
                    help="версия протокола в кадрах (по умолчанию 0x0002)")
    ap.add_argument("--start-delay", type=float, default=4.0,
                    help="молчание после старта, с (START_DELAY = 4)")
    ap.add_argument("--handshake", type=float, default=5.0,
                    help="период FF FF без связи, с (по умолчанию 5)")
    ap.add_argument("--repeat", type=float, default=2.0,
                    help="повтор неотвеченных, с (REPEAT_DELAY = 2)")
    ap.add_argument("--disconnect", type=float, default=5.0,
                    help="разрыв связи без телеметрии, с (DISCONNECT_TIME = 5)")
    ap.add_argument("--send", action="append", default=[], metavar="CMD[:HEX]",
                    help="команда, которую пульт шлёт сразу после установления "
                         "связи (можно несколько раз)")
    ap.add_argument("--hex", action="store_true",
                    help="напечатать кадры пачки firstMsg() и выйти (порт не нужен)")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="печатать каждый отправленный кадр")
    ap.add_argument("-q", "--quiet", action="store_true",
                    help="только ответы стенда")
    args = ap.parse_args()

    version = args.version & 0xFFFF
    if version == 0:
        sys.exit("версия 0 в эталоне не отправляется: buildPacket всегда V1")

    if args.hex:
        for cmd, data, name in FIRST_MSG:
            packet = PREAMBLE + frame(cmd, data, version)
            print("%-44s %s" % (name, packet.hex(" ").upper()))
        return 0

    if not args.port:
        sys.exit("нужен --port (или --hex, чтобы только напечатать кадры)")
    try:
        import serial
    except ImportError:
        sys.exit("нет pyserial: python -m pip install pyserial")

    start = time.monotonic()

    def stamp():
        return "%7.2f " % (time.monotonic() - start)

    def on_event(kind, **fields):
        if kind == "handshake":
            if not args.quiet:
                print(stamp() + "нет связи — FF FF (рукопожатие)")
        elif kind == "connect":
            print(stamp() + "связь установлена телеметрией — шлю firstMsg()")
        elif kind == "disconnect":
            print(stamp() + "5 с без телеметрии — связь потеряна")
        elif kind == "ack":
            print(stamp() + "ответ на %s, из очереди снят" % fields["name"])
        elif kind == "tx" and args.verbose:
            print(stamp() + "tx %s%s"
                  % (fields["name"], "" if fields["batch"] else " (по --send)"))

    sim = PultSim(version=version, start_delay=args.start_delay,
                  handshake_period=args.handshake, repeat_delay=args.repeat,
                  disconnect_time=args.disconnect,
                  scripted=[parse_send(s) for s in args.send],
                  on_event=on_event)

    try:
        port = serial.Serial(args.port, args.baud, timeout=0,
                             rtscts=False, dsrdtr=False)
    except Exception as exc:
        sys.exit("не открыть %s: %s" % (args.port, exc))

    print(stamp() + "имитатор пульта на %s, %d 8N1; остановка — Ctrl+C"
          % (args.port, args.baud))
    try:
        while True:
            now = time.monotonic()
            waiting = port.in_waiting
            if waiting:
                for cmd, data, _name in sim.feed(port.read(waiting), now):
                    if cmd not in TELEMETRY:
                        print(stamp() + "rx " + describe(cmd, data))
            for payload in sim.tick(now):
                port.write(payload)
            port.flush()
            time.sleep(0.01)
    except KeyboardInterrupt:
        print("\n" + stamp() + "остановлено")
    finally:
        port.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
