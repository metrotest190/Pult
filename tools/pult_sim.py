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
    python -X utf8 tools/pult_sim.py -p COM5 --ui       # окно: экран и кнопки
    python -X utf8 tools/pult_sim.py -p COM5
    python -X utf8 tools/pult_sim.py -p COM5 -v          # каждый кадр
    python -X utf8 tools/pult_sim.py --hex              # пачка кадрами, без порта
    python -X utf8 tools/pult_sim.py -p COM5 --send 0x02000017 --send 0x02000018

С --ui открывается окно (tools/pult_ui.py) с экраном пульта: четыре канала
(L, F, D, T) из телеметрии TM_SYNC_CHANNELS, график выбранного канала,
страница защит и кнопки, которые шлют те же команды, что и пульт эталона.

Остановка — Ctrl+C (без --ui) или закрытие окна. Код возврата 0 при штатном
выходе.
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

# tmHandler(): каналы телеметрии и их типы (DataChannel.h).
CHANNEL_TYPES = {
    0x01: "position", 0x02: "strain", 0x03: "deformation",
    0x04: "deformation2", 0x05: "deformation3",
    0xF0: "time", 0xF1: "cycle", 0xF2: "diagnostics",
}
DATA_FORMATS = {
    0x00: ">f", 0x01: ">d", 0x02: ">Q", 0x03: ">I", 0x04: ">H", 0x05: ">B",
    0x06: ">q", 0x07: ">i", 0x08: ">h", 0x09: ">b",
}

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

# Кнопка «Обнулить»: по каждой оси сначала RESET (сброс прежнего смещения
# нуля), через ZERO_CALIBRATION_DELAY — CALIBRATION (замер нового нуля по
# текущему показанию). Стенд для силы делает это в Task::ADC_CALIBRATION:
# ADC_CALIBRATION_RESET обнуляет ADCNullOffset, ADC_CALIBRATION ставит задачу.
CMD_ADC_CALIBRATION = 0x02000002
CMD_ADC_CALIBRATION_RESET = 0x0200000B
CMD_POSITION_CALIBRATION = 0x02000017
CMD_POSITION_CALIBRATION_RESET = 0x02000018
CMD_DEFORMATION_CALIBRATION = 0x0200002C
CMD_DEFORMATION_CALIBRATION_RESET = 0x0200002D

# (RESET, CALIBRATION) по каналам F, L, D — ровно как в прошивке пульта.
ZERO_CHANNELS = (
    (CMD_ADC_CALIBRATION_RESET, CMD_ADC_CALIBRATION),
    (CMD_POSITION_CALIBRATION_RESET, CMD_POSITION_CALIBRATION),
    (CMD_DEFORMATION_CALIBRATION_RESET, CMD_DEFORMATION_CALIBRATION),
)
ZERO_CALIBRATION_DELAY = 1.0

# Какой канал обнуляет команда: подсказка для демо-стенда.
ZERO_CHANNEL_OF = {
    CMD_ADC_CALIBRATION: "strain",
    CMD_ADC_CALIBRATION_RESET: "strain",
    CMD_POSITION_CALIBRATION: "position",
    CMD_POSITION_CALIBRATION_RESET: "position",
    CMD_DEFORMATION_CALIBRATION: "deformation",
    CMD_DEFORMATION_CALIBRATION_RESET: "deformation",
}
ZERO_RESET_CMDS = frozenset(reset_cmd for reset_cmd, _cal_cmd in ZERO_CHANNELS)

NAMES = {cmd: name for cmd, _, name in FIRST_MSG}
NAMES.update({
    TM_BOARD_STATUS: "TM_BOARD_STATUS",
    TM_SYNC_CHANNELS: "TM_SYNC_CHANNELS",
    0x0000100E: "SET_CONST_DISPLACEMENT_MODE",
    0x000000D6: "SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT",
    0x02000013: "STOP_PISTON",
    0x00100000: "REMOTE_CONTROLLER_START_TEST",
    0x00100001: "REMOTE_CONTROLLER_STOP_TEST",
    0x02000001: "EMERGENCY_STOP",
    0x02000017: "POSITION_CALIBRATION",
    0x02000018: "POSITION_CALIBRATION_RESET",
    CMD_ADC_CALIBRATION: "ADC_CALIBRATION",
    CMD_ADC_CALIBRATION_RESET: "ADC_CALIBRATION_RESET",
    CMD_DEFORMATION_CALIBRATION: "DEFORMATION_CALIBRATION",
    CMD_DEFORMATION_CALIBRATION_RESET: "DEFORMATION_CALIBRATION_RESET",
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


def decode_channels(data):
    """Payload TM_SYNC_CHANNELS -> {имя канала: первое значение}.

    Формат Parser::tmHandler: u8 число каналов, u16 длина канала, затем на
    каждый канал u8 тип канала, u8 тип данных и значения данных. Пульт берёт
    только первое значение канала.
    """
    if len(data) < 3:
        return {}
    count = data[0]
    chan_len = struct.unpack(">H", data[1:3])[0]
    offset = 3
    out = {}
    for _ in range(count):
        if offset + 2 > len(data):
            break
        chan_type = data[offset]
        data_type = data[offset + 1]
        offset += 2
        fmt = DATA_FORMATS.get(data_type)
        if fmt is None:
            break
        size = struct.calcsize(fmt)
        if offset + size <= len(data):
            out[CHANNEL_TYPES.get(chan_type, "channel_%02X" % chan_type)] = \
                struct.unpack(fmt, data[offset:offset + size])[0]
        offset += size * chan_len
    return out


def decode_board_status(data):
    """Payload TM_BOARD_STATUS -> поля TMBoardStatus_t (25 байт для 0x0002)."""
    if len(data) < 21:
        return {}
    serial, ident, mode, test_status = struct.unpack(">QQIB", data[:21])
    out = {"serial": serial, "id": ident, "current_mode": mode,
           "test_status": test_status}
    if len(data) >= 25:
        out["work_mode"] = struct.unpack(">I", data[21:25])[0]
    return out


def demo_channels(position, strain, deformation, seconds):
    """Каналы для TM_SYNC_CHANNELS в формате Parser::tmHandler."""
    parts = [
        (0x01, struct.pack(">f", position)),
        (0x02, struct.pack(">f", strain)),
        (0x03, struct.pack(">f", deformation)),
        (0xF0, struct.pack(">Q", int(seconds))),
    ]
    body = b"".join(bytes([chan, 0x00]) + data for chan, data in parts)
    return bytes([len(parts)]) + struct.pack(">H", 1) + body


# Ответы демо-стенда на запросы firstMsg(): значение float или готовые байты.
DEMO_ANSWERS = {
    0x0100008B: 1.0,
    0x02200002: b"\x00\x00\x00\x07\x00\x00\x00\x01",
    0x01000025: 100.0, 0x01000026: -100.0, 0x01000027: 1.0,
    0x01000029: 200.0, 0x0100002A: -200.0, 0x0100002B: 0.0,
    0x0100008F: 50.0, 0x01000090: -50.0, 0x01000091: 1.0,
    0x04010000: b"pult-sim",
    0x04010001: struct.pack(">d", 0.2),
    0x04010002: b"stm32f103",
}


class DemoBench:
    """Стенд за заглушкой для --demo: телеметрия и ответы без оборудования."""

    def __init__(self, telemetry_period=0.05, board_period=0.5):
        self.telemetry_period = telemetry_period
        self.board_period = board_period
        self.started = None
        self.next_telemetry = 0.0
        self.next_board = 0.0
        # Нуль каналов: на экран идёт raw - offset. RESET обнуляет offset,
        # CALIBRATION запоминает текущее raw как новый нуль (ADCNullOffset).
        self.offsets = {"position": 0.0, "strain": 0.0, "deformation": 0.0}

    def step(self, now, outgoing):
        """Принять отправленные имитатором кадры, вернуть кадры стенда."""
        if self.started is None:
            self.started = now
        elapsed = now - self.started
        frames = []

        # Треугольник 0..50 мм: имитатор показывает живой график.
        phase = elapsed % 10.0
        raw = {
            "position": phase * 5.0 if phase < 5.0 else (10.0 - phase) * 5.0,
        }
        raw["strain"] = raw["position"] * 2.0
        raw["deformation"] = raw["position"] * 0.1

        for packet in outgoing:
            parsed = parse(packet[2:]) if packet[:2] == PREAMBLE else None
            if parsed is None:
                continue
            cmd, _data, _end = parsed
            if cmd in ZERO_CHANNEL_OF:
                name = ZERO_CHANNEL_OF[cmd]
                # RESET снимает смещение (показание возвращается к сырому),
                # CALIBRATION замеряет текущее сырое значение как нуль.
                self.offsets[name] = 0.0 if cmd in ZERO_RESET_CMDS else raw[name]
                continue
            if cmd not in DEMO_ANSWERS:
                continue
            value = DEMO_ANSWERS[cmd]
            payload = value if isinstance(value, bytes) else struct.pack(">f", value)
            frames.append(frame(cmd, payload))

        if now >= self.next_telemetry:
            self.next_telemetry = now + self.telemetry_period
            shown = {name: raw[name] - self.offsets[name] for name in raw}
            frames.append(frame(TM_SYNC_CHANNELS, demo_channels(
                shown["position"], shown["strain"], shown["deformation"],
                elapsed)))

        if now >= self.next_board:
            self.next_board = now + self.board_period
            frames.append(frame(TM_BOARD_STATUS, struct.pack(
                ">QQIBI", 0x1122334455667788, 0x99AABBCCDDEEFF00, 1, 0, 1)))

        return frames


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
        self.outbox = []             # команды кнопок, ещё не отправленные
        self.scripted_left = []
        self.next_handshake = None
        self.next_batch = None
        self.last_telemetry = None
        self.zero_cal_at = None      # когда слать CALIBRATION после «Обнулить»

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
            self.zero_cal_at = None
            # В эталоне таймер рукопожатия не сбрасывается на связи, поэтому
            # после разрыва FF FF уходит сразу, а дальше снова раз в 5 с.
            self.next_handshake = now
            return []

        out = []

        if self.zero_cal_at is not None and now >= self.zero_cal_at:
            self.zero_cal_at = None
            for _reset_cmd, cal_cmd in ZERO_CHANNELS:
                self.command(cal_cmd)

        if self.scripted_left:
            for cmd, data in self.scripted_left:
                out.append(PREAMBLE + frame(cmd, data, self.version))
                self._event("tx", cmd=cmd, name=NAMES.get(cmd, "0x%08X" % cmd),
                            batch=False)
            self.scripted_left = []

        if self.outbox:
            for cmd, data in self.outbox:
                out.append(PREAMBLE + frame(cmd, data, self.version))
                self._event("tx", cmd=cmd, name=NAMES.get(cmd, "0x%08X" % cmd),
                            batch=False)
            self.outbox = []

        if self.pending and (self.next_batch is None or now >= self.next_batch):
            self.next_batch = now + self.repeat_delay
            for cmd, data, name in self.pending:
                out.append(PREAMBLE + frame(cmd, data, self.version))
                self._event("tx", cmd=cmd, name=name, batch=True)

        return out

    # -- команды с кнопок -----------------------------------------------
    def command(self, cmd, data=b""):
        """Поставить команду кнопки в отправку. Без связи — как SendExt: 0."""
        if not self.linked:
            return False
        self.outbox.append((cmd, data))
        return True

    def zero_readings(self, now=None):
        """«Обнулить»: F, L, D — три RESET сразу, CALIBRATION через 1 с.

        Повторяет прошивку (PA12): по каждой оси RESET сбрасывает прежнее
        смещение нуля, CALIBRATION замеряет новое по текущему показанию.
        Без связи команды не уходят — возвращается False (как SendExt).
        """
        if now is None:
            now = time.monotonic()
        sent = False
        for reset_cmd, _cal_cmd in ZERO_CHANNELS:
            sent = self.command(reset_cmd) or sent
        if sent:
            self.zero_cal_at = now + ZERO_CALIBRATION_DELAY
        return sent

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


def run_ui(sim, port, demo=False):
    """Окно с экраном и кнопками (tools/pult_ui.py); обмен — в цикле tkinter.

    port=None с demo=True — встроенный стенд вместо оборудования.
    """
    import tkinter as tk
    try:
        from pult_ui import PultWindow
    except ImportError as exc:
        sys.exit("нет tkinter для --ui: %s" % exc)

    root = tk.Tk()
    ui = PultWindow(root, sim)
    sim.on_event = ui.on_event
    bench = DemoBench() if demo else None

    def pump():
        now = time.monotonic()
        if port is not None:
            waiting = port.in_waiting
            if waiting:
                for cmd, data, _name in sim.feed(port.read(waiting), now):
                    ui.handle_frame(cmd, data)
        outgoing = sim.tick(now)
        if port is not None:
            for payload in outgoing:
                port.write(payload)
            port.flush()
        else:
            replies = bench.step(now, outgoing)
            if replies:
                for cmd, data, _name in sim.feed(b"".join(replies), now):
                    ui.handle_frame(cmd, data)
        root.after(10, pump)

    root.after(10, pump)
    try:
        root.mainloop()
    finally:
        if port is not None:
            port.close()
    return 0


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
    ap.add_argument("--ui", action="store_true",
                    help="окно с экраном пульта и кнопками")
    ap.add_argument("--demo", action="store_true",
                    help="окно с экраном и встроенным стендом вместо оборудования")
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

    if args.demo:
        print("демо-стенд: оборудование не нужно, закрыть окно — конец работы")
        sim = PultSim(version=version, start_delay=args.start_delay,
                      handshake_period=args.handshake, repeat_delay=args.repeat,
                      disconnect_time=args.disconnect, on_event=None)
        return run_ui(sim, None, demo=True)

    if not args.port:
        sys.exit("нужен --port (или --hex — напечатать кадры, "
                 "--demo — окно без оборудования)")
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
                  on_event=None if args.ui else on_event)

    try:
        port = serial.Serial(args.port, args.baud, timeout=0,
                             rtscts=False, dsrdtr=False)
    except Exception as exc:
        sys.exit("не открыть %s: %s" % (args.port, exc))

    if args.ui:
        return run_ui(sim, port)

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
