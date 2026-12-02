#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка имитатора пульта (tools/pult_sim.py) без порта и без стенда.

Стенд подменяется вызовами feed()/tick() с ручным временем, поэтому проверяется
ровно поведение эталона: START_DELAY, рукопожатие FF FF раз в 5 с, пачка
firstMsg() после телеметрии, повтор раз в 2 с, снятие ответа из очереди и
разрыв связи через 5 с без телеметрии.
"""
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                os.pardir, "tools"))

import pult_sim as sim  # noqa: E402

checks = 0
failed = 0


def check(ok, text):
    global checks, failed
    checks += 1
    if not ok:
        failed += 1
    print("  [%s] %s" % ("OK" if ok else "FAIL", text))


def tm(version=sim.DEFAULT_VERSION, cmd=sim.TM_BOARD_STATUS, work_mode=1):
    payload = struct.pack(">QQIBI", 0x1122334455667788, 0x99AABBCCDDEEFF00,
                          1, 0, work_mode)
    return sim.PREAMBLE + sim.frame(cmd, payload, version)


def decoded(frames):
    """[(cmd, data)] из отправленных имитатором кадров (с префиксом FF FF)."""
    out = []
    for packet in frames:
        if packet[:2] != sim.PREAMBLE:
            out.append((None, b""))
            continue
        parsed = sim.parse(packet[2:])
        cmd, data, end = parsed if parsed else (None, b"", 0)
        out.append((cmd, data) if end == len(packet) - 2 else (None, b""))
    return out


def make(**kwargs):
    params = dict(start_delay=4.0, handshake_period=5.0, repeat_delay=2.0,
                  disconnect_time=5.0)
    params.update(kwargs)
    return sim.PultSim(**params)


print("== 1. старт: молчание 4 с, затем FF FF раз в 5 с ==")
s = make()
check(s.tick(0.0) == [], "на старте кадров нет")
check(s.tick(3.9) == [], "до START_DELAY молчит")
check(s.tick(5.0) == [], "на 5-й секунде ещё молчит (таймер пошёл после 4 с)")
check(s.tick(9.0) == [sim.PREAMBLE], "на 9-й секунде — ровно FF FF")
check(s.tick(10.0) == [], "между рукопожатиями тишина")
check(s.tick(14.0) == [sim.PREAMBLE], "следующее FF FF через 5 с")
check(len(tm()) == 2 + 10 + 25 + 4, "кадр телеметрии: префикс, шапка, 25 байт, CRC")

print("\n== 2. телеметрия включает связь и пачку firstMsg() ==")
s = make()
s.tick(0.0)
s.tick(9.0)
got = s.feed(tm(), 9.5)
check(len(got) == 1 and got[0][0] == sim.TM_BOARD_STATUS, "телеметрия принята")
check(s.linked, "связь установлена")
frames = s.tick(9.6)
check(len(frames) == 14, "пачка из 14 запросов")
codes = [cmd for cmd, _ in decoded(frames)]
check(codes == [cmd for cmd, _, _ in sim.FIRST_MSG], "коды и порядок как в firstMsg()")
check(all(packet[:2] == sim.PREAMBLE for packet in frames), "у всех кадров префикс FF FF")
check(all(struct.unpack(">H", packet[4:6])[0] == sim.DEFAULT_VERSION
          for packet in frames), "версия во всех кадрах 0x0002")
check(all(sim.parse(packet[2:]) is not None for packet in frames),
      "у всех кадров верный CRC32")
glob_var = [data for cmd, data in decoded(frames) if cmd == 0x02200002]
check(glob_var == [b"\x00\x00\x00\x07"], "GET_GLOBAL_VARIABLE шлётся с данными 00 00 00 07")

print("\n== 3. повторы раз в 2 с ==")
check(s.tick(10.0) == [], "через 0.4 с после пачки повтора нет")
repeat = s.tick(11.7)
check(len(repeat) == 14, "через 2 с пачка повторяется целиком")
check(len(s.tick(13.8)) == 14, "повтор идёт каждые 2 с")
s.feed(tm(), 13.9)
check(s.linked, "телеметрия связь не рвёт")

print("\n== 4. ответ снимает запрос из очереди ==")
s.feed(sim.PREAMBLE + sim.frame(0x0100008B, struct.pack(">f", 1.5)), 14.0)
codes = [cmd for cmd, _ in decoded(s.tick(16.0))]
check(0x0100008B not in codes and len(codes) == 13,
      "ответ на GET_CONST_DISP_SET_SPEED убрал этот запрос")

print("\n== 5. 5 с без телеметрии — разрыв и снова рукопожатие ==")
s = make()
s.tick(0.0)
s.tick(9.0)
s.feed(tm(), 9.5)
check(s.linked, "связь установлена")
s.tick(9.6)
check(s.tick(20.5) == [], "через 11 с без телеметрии кадров нет")
check(not s.linked, "связь сброшена")
check(s.tick(20.6) == [sim.PREAMBLE], "после разрыва сразу FF FF")
check(s.tick(26.5) == [sim.PREAMBLE], "дальше рукопожатие снова раз в 5 с")
s.feed(tm(), 27.0)
check(len(s.tick(27.1)) == 14, "после новой телеметрии пачка уходит заново")

print("\n== 6. приёмник отбрасывает мусор ==")
s = make()
s.tick(0.0)
s.tick(9.0)
bad = bytearray(sim.PREAMBLE + sim.frame(0x0100008B, b""))
bad[-1] ^= 0xFF
check(s.feed(bytes(bad), 9.5) == [], "битый CRC не принимается")
check(s.feed(b"\x00\x11\x22\x33" * 4, 9.6) == [], "мусор без стартового слова пропускается")
v0 = sim.PREAMBLE + sim.frame(0x0100008B, b"", version=0)
check(s.feed(v0, 9.7) == [], "версия 0 в эталоне не разбирается и отбрасывается")

print("\n== 7. TM_SYNC_CHANNELS тоже включает связь ==")
s = make()
s.tick(0.0)
s.feed(tm(cmd=sim.TM_SYNC_CHANNELS), 9.5)
check(s.linked, "связь по TM_SYNC_CHANNELS")
check(len(s.tick(9.6)) == 14, "и пачка firstMsg() тоже уходит")

print("\n== 8. --send уходит сразу после связи ==")
s = make(scripted=[(0x02000017, b"")])
s.tick(0.0)
s.feed(tm(), 9.5)
frames = s.tick(9.6)
codes = [cmd for cmd, _ in decoded(frames)]
check(codes[:2] == [0x02000017, 0x0100008B],
      "сначала заданная команда, затем пачка")
check(len(codes) == 15, "всего 15 кадров")

print("\n== 9. кнопки пульта (команды с экрана) ==")
s = make()
s.tick(0.0)
check(s.command(0x00100000) is False, "без связи команда не уходит (как SendExt)")
s.feed(tm(), 9.5)
check(s.command(0x00100000) is True, "со связью команда ставится в отправку")
codes = [cmd for cmd, _ in decoded(s.tick(9.6))]
check(codes and codes[0] == 0x00100000, "команда кнопки ушла раньше пачки запросов")
s.feed(tm(), 9.7)
check(s.tick(10.0) == [], "команда кнопки не повторяется в очереди")

print("\n== 9b. «Обнулить»: F, L, D — RESET и сразу CALIBRATION ==")
s = make()
s.tick(0.0)
s.feed(tm(), 9.5)
s.tick(9.6)
check(s.zero_readings() is True, "со связью «обнулить» принято")
codes = [cmd for cmd, _ in decoded(s.tick(9.8))]
check(codes == [sim.CMD_ADC_CALIBRATION_RESET,
                sim.CMD_POSITION_CALIBRATION_RESET,
                sim.CMD_DEFORMATION_CALIBRATION_RESET,
                sim.CMD_ADC_CALIBRATION,
                sim.CMD_POSITION_CALIBRATION,
                sim.CMD_DEFORMATION_CALIBRATION],
      "RESET и CALIBRATION для F, L и D ушли подряд, без паузы")
check(s.tick(10.0) == [], "повторов обнуления нет")
check(not ({cmd for cmd, _ in decoded(s.tick(12.9))} & {sim.CMD_ADC_CALIBRATION, sim.CMD_POSITION_CALIBRATION, sim.CMD_DEFORMATION_CALIBRATION}), "калибровки не повторяются")

s = make()
s.tick(0.0)
check(s.zero_readings() is False, "без связи «обнулить» ничего не шлёт")
check(s.tick(1.1) == [] and s.tick(2.2) == [],
      "и калибровка не уходит")

print("\n== 9c. журнал сессии ==")
import tempfile
log_path = os.path.join(tempfile.gettempdir(), "pult_sim_log_test.txt")
journal = sim.SessionLog(log_path)
journal.note("тест")
journal.action("→ ОБНУЛИТЬ")
journal.tx(sim.PREAMBLE + sim.frame(sim.CMD_POSITION_CALIBRATION))
journal.rx(sim.TM_SYNC_CHANNELS, sim.demo_channels(1.5, 2.5, 0.5, 7),
           "TM_SYNC_CHANNELS")
board_same = struct.pack(">QQIBI", 0x1122334455667788, 0x99AABBCCDDEEFF00,
                         7, 0, 1)
journal.rx(sim.TM_BOARD_STATUS, board_same, "TM_BOARD_STATUS")
journal.rx(sim.TM_BOARD_STATUS, board_same, "TM_BOARD_STATUS")
journal.rx(sim.TM_BOARD_STATUS, board_same, "TM_BOARD_STATUS")
journal.rx(sim.TM_BOARD_STATUS,
           struct.pack(">QQIBI", 0x1122334455667788, 0x99AABBCCDDEEFF00,
                       0, 0, 1), "TM_BOARD_STATUS")
journal.close()
with open(log_path, "r", encoding="utf-8") as handle:
    lines = handle.read().splitlines()
os.remove(log_path)
check(any(" UI " in line and "ОБНУЛИТЬ" in line for line in lines),
      "нажатие записано в журнал")
check(any(" TX " in line and "POSITION_CALIBRATION" in line for line in lines),
      "отправленный кадр записан")
check(any(" RX " in line and "L=1.500" in line for line in lines),
      "телеметрия расшифрована в журнале")
check("итого" in lines[-1] and "нажатий 1" in lines[-1],
      "в конце журнала итог")
board_lines = [line for line in lines
               if " RX " in line and "TM_BOARD_STATUS" in line]
check(len(board_lines) == 2,
      "повторный TM_BOARD_STATUS без изменений не пишется, смена режима — пишется")
check(any("скрыто" in line and "2" in line for line in lines),
      "в журнале видно, сколько повторов статуса скрыто")

print("\n== 10. разбор телеметрии для экрана ==")
channels = bytes([2]) + struct.pack(">H", 1) \
    + bytes([0x01, 0x00]) + struct.pack(">f", 12.5) \
    + bytes([0x02, 0x00]) + struct.pack(">f", -3.0)
parsed = sim.decode_channels(channels)
check(parsed == {"position": 12.5, "strain": -3.0}, "каналы TM_SYNC_CHANNELS")
check(sim.decode_channels(b"") == {}, "короткий payload не роняет разбор")
board = sim.decode_board_status(struct.pack(">QQIBI", 1, 2, 3, 4, 5))
check(board.get("test_status") == 4 and board.get("work_mode") == 5,
      "статус платы TM_BOARD_STATUS")
check("work_mode" not in sim.decode_board_status(struct.pack(">QQIB", 1, 2, 3, 4)),
      "для 21-байтного статуса work_mode нет")

print("\n== 11. окно с экраном и кнопками ==")
try:
    import tkinter as tk
    import pult_ui

except Exception as exc:  # нет tkinter — не провал
    print("  SKIP: окно не проверить (%s)" % exc)
else:
    s = make()
    s.tick(0.0)
    s.feed(tm(), 9.5)
    s.tick(9.6)
    root = tk.Tk()
    root.withdraw()
    try:
        ui = pult_ui.PultWindow(root, s)
        s.on_event = ui.on_event
        ui.on_event("connect")
        ui.handle_frame(sim.TM_SYNC_CHANNELS, channels)
        ui.handle_frame(sim.TM_BOARD_STATUS, struct.pack(">QQIBI", 1, 2, 3, 4, 5))
        ui.handle_frame(0x01000025, struct.pack(">f", 100.0))
        ui._refresh()
        root.update()
        check(ui.value_labels["position"]["text"] == "12.500",
              "на экране появилось перемещение L")
        check(ui.protection_labels[0x01000025]["text"] == "100.000",
              "на странице защит верхний предел перемещения")
        check(ui.link_label["text"] == "СВЯЗЬ", "индикатор связи включён")
        ui._grip_top_close()
        check(ui.grip_top and ui.grip_top_close_button["bg"] == pult_ui.ACCENT,
              "кнопка «захват верх сжать» подсвечивается")
        ui._grip_top_open()
        check(not ui.grip_top and ui.grip_top_open_button["bg"] == pult_ui.ACCENT,
              "кнопка «захват верх разжать» подсвечивается")
        ui._grip_bottom_close()
        ui._grip_bottom_open()
        check(not ui.grip_bottom, "захват низ разжимается")
        ui._return_to_zero()
        frames = decoded(s.tick(9.7))
        codes = [cmd for cmd, _ in frames]
        payloads = {cmd: data for cmd, data in frames}
        check(0x0000100E in codes,
              "«возврат к 0» отправил ход к координате 0")
        target = payloads.get(0x0000100E, b"")
        check(len(target) == 16
              and struct.unpack(">d", target[:8])[0] == 0.0
              and struct.unpack(">d", target[8:])[0] > 0.0,
              "цель возврата — 0.000 мм с ненулевой скоростью")
        ui._reset_null()
        codes = [cmd for cmd, _ in decoded(s.tick(9.8))]
        check(0x02000018 in codes, "сброс нуля отправлен")
        ui._encoder_step()
        check(ui.encoder == 1, "энкодер считает шаги")
        ui._piston_start(1)
        frames = decoded(s.tick(9.9))
        codes = [cmd for cmd, _ in frames]
        check(0x0000100E in codes, "ВВЕРХ начал ход штока")
        start = [data for cmd, data in frames if cmd == 0x0000100E][0]
        check(struct.unpack(">d", start[:8])[0] < 0,
              "вверх — отрицательное направление на этом стенде (−DBL_MAX)")
        check(struct.unpack(">d", start[8:])[0]
              == pult_ui.SPEED / pult_ui.SPEED_DIVISOR,
              "скорость медленного хода = speed / speed_divisor")
        check(0x000000D6 in codes, "сразу после старта — удержание координаты")
        ui._piston_stop()
        codes = [cmd for cmd, _ in decoded(s.tick(10.0))]
        check(0x02000013 in codes, "отпускание кнопки — STOP_PISTON")
        check(ui.piston_dir == 0 and ui.piston_timer is None,
              "после стопа тикер движения снят")
        ui._show("protections")
        check(ui.page_frames["protections"].winfo_manager() == "pack",
              "страница защит открывается")
    finally:
        root.destroy()

print("\n== 12. демо-стенд без оборудования ==")
s = make()
bench = sim.DemoBench()
channels = {}
for step in range(400):                     # 20 с виртуального времени
    now = step * 0.05
    outgoing = s.tick(now)
    replies = bench.step(now, outgoing)
    for packet in replies:
        parsed = sim.parse(packet)
        if parsed and parsed[0] == sim.TM_SYNC_CHANNELS:
            channels = sim.decode_channels(parsed[1])
    if replies:
        s.feed(b"".join(replies), now)
check(s.linked, "демо-стенд поднял связь")
check(len(s.pending) == 0, "на все запросы firstMsg() пришли ответы")
check(channels.get("position") is not None and 0.0 <= channels["position"] <= 50.0,
      "в телеметрии живое перемещение (треугольник 0..50)")
check(set(channels) >= {"position", "strain", "deformation", "time"},
      "в каналах есть L, F, D и время")

print("\n== 13. демо-стенд: «обнулить» обнуляет F, L и D ==")
bench = sim.DemoBench()
shown = {}


def bench_step(now, cmds=()):
    """Шаг стенда: команды в кадрах, телеметрия -> shown (L, F, D)."""
    packets = [sim.PREAMBLE + sim.frame(cmd) for cmd in cmds]
    for packet in bench.step(now, packets):
        parsed = sim.parse(packet)
        if parsed and parsed[0] == sim.TM_SYNC_CHANNELS:
            shown.update(sim.decode_channels(parsed[1]))


bench_step(0.0)
bench_step(1.0)
check(shown["position"] > 0 and shown["strain"] > 0,
      "до обнуления L и F не нулевые")
bench_step(1.1, [sim.CMD_ADC_CALIBRATION_RESET,
                 sim.CMD_POSITION_CALIBRATION_RESET,
                 sim.CMD_DEFORMATION_CALIBRATION_RESET])
bench_step(1.2, [sim.CMD_ADC_CALIBRATION,
                 sim.CMD_POSITION_CALIBRATION,
                 sim.CMD_DEFORMATION_CALIBRATION])
check(abs(shown["position"]) < 1e-6 and abs(shown["strain"]) < 1e-6
      and abs(shown["deformation"]) < 1e-6,
      "после калибровки L, F и D на экране = 0")
bench_step(1.3, [sim.CMD_ADC_CALIBRATION_RESET])
bench_step(1.35, [])
check(shown["strain"] > 0, "RESET возвращает сырое F (смещение снято)")

print("\nИтог: %d проверок, провалов %d" % (checks, failed))
sys.exit(1 if failed else 0)
