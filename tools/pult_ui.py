#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Окно имитатора пульта: экран с каналами и кнопки, как на пульте.

Запускается из tools/pult_sim.py с флагом --ui. Экран повторяет главную
страницу TJC-пульта: четыре поля каналов (перемещение L, сила F, деформация D,
время T), график выбранного канала и значение энкодера; вторая страница —
«Защиты», значения приходят ответами на запросы GET_PROTECTION_*.

Кнопки шлют те же команды, что и пульт в эталоне (DataExchangeThread):

    ПУСК           REMOTE_CONTROLLER_START_TEST  0x00100000
    СТОП           REMOTE_CONTROLLER_STOP_TEST   0x00100001
    F1             режим теста (как f1_key в StateControl)
    F2             режим предтеста (как f2_key)
    ВОЗВРАТ К 0    SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT 0x000000D6
                   (payload — 0.0, float32)
    УСТАНОВКА 0    POSITION_CALIBRATION 0x02000017
    ОБНУЛИТЬ       F, L, D: RESET и сразу CALIBRATION по каждой оси
                   (ADC 0x0200000B→02, POSITION 0x02000018→17,
                   DEFORMATION 0x0200002D→2C) — как в прошивке, без паузы
    ЗАХВАТЫ        аппаратные кнопки пульта: «сжать»/«разжать», в обмен не идут
    ВВЕРХ          up_key:   медленный ход штока вверх (Traverse::moveUpSlow)
    ВНИЗ           down_key: медленный ход штока вниз (Traverse::moveDownSlow)
                   нажатие — SET_CONST_DISPLACEMENT_MODE (±DBL_MAX, скорость),
                   каждые 90 мс — удержание 0x000000D6 (REPEAT_MOVE),
                   отпускание — STOP_PISTON (как StateControl::moveBtnPress)
"""
import math
import struct
import sys
import time
from collections import deque

import tkinter as tk

import pult_sim

BG = "#0f1316"
PANEL = "#161c20"
SCREEN = "#05080a"
BORDER = "#243036"
FG = "#e6edf1"
MUTED = "#8a99a3"
ACCENT = "#39d0c0"
RED = "#d9534f"

CHANNELS = [
    ("position", "L, мм", "перемещение"),
    ("strain", "F, Н", "сила"),
    ("deformation", "D, %", "деформация"),
    ("time", "T, с", "время"),
]

PROTECTIONS = [
    (0x01000025, "Перемещение, верх"),
    (0x01000026, "Перемещение, низ"),
    (0x01000027, "Перемещение, режим"),
    (0x01000029, "Сила, верх"),
    (0x0100002A, "Сила, низ"),
    (0x0100002B, "Сила, режим"),
    (0x0100008F, "Деформация, верх"),
    (0x01000090, "Деформация, низ"),
    (0x01000091, "Деформация, режим"),
]

CMD_START_TEST = 0x00100000
CMD_STOP_TEST = 0x00100001
CMD_EMERGENCY_STOP = 0x02000001
CMD_STOP_PISTON = 0x02000013
CMD_HOLD_POSITION = 0x000000D6
CMD_POSITION_CAL = 0x02000017
CMD_POSITION_CAL_RESET = 0x02000018
CMD_SET_CONST_DISPLACEMENT_MODE = 0x0000100E

# Настройки движения из src/main.cpp эталона (settings_vals).
SPEED = 30.0                # speed, мм/с
SPEED_DIVISOR = 2.0         # speed_divisor: во сколько раз медленнее ход кнопкой
PISTON_DIRECTION = 1        # piston_direction
MAIN_PISTON_DIRECTION = 1   # main_piston_direction; в эталоне по умолчанию 0 —
                            # тогда Traverse::moveTraverse не шлёт движение
PISTON_TICK_MS = 90         # REPEAT_MOVE из Traverse.cpp

HISTORY_LEN = 240


class PultWindow:
    """Экран и кнопки имитатора; обмен ведёт pult_sim.PultSim."""

    def __init__(self, root, sim):
        self.root = root
        self.sim = sim
        self.started = time.monotonic()
        # Колбэк журнала: pult_sim.SessionLog.action (может быть None).
        self.on_action = None

        self.values = {name: None for name, _unit, _title in CHANNELS}
        self.history = {name: deque(maxlen=HISTORY_LEN)
                        for name, _unit, _title in CHANNELS}
        self.protections = {}
        self.board = {}
        self.selected = "position"
        self.encoder = 0
        self.piston_dir = 0
        self.piston_timer = None
        self.telemetry_count = 0
        self.grip_top = False
        self.grip_bottom = False

        root.title("Пульт — имитатор (pultwithgit)")
        root.configure(bg=BG)
        root.geometry("760x690")
        root.minsize(680, 620)

        self._build()
        root.after(100, self._refresh)

    # ------------------------------------------------------------------
    #  Построение окна
    # ------------------------------------------------------------------
    def _build(self):
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=12, pady=(10, 6))

        tk.Label(header, text="ПУЛЬТ", bg=BG, fg=FG,
                 font=("Segoe UI", 14, "bold")).pack(side="left")
        tk.Label(header, text="  имитатор pultwithgit", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")

        self.link_label = tk.Label(header, text="НЕТ СВЯЗИ", bg=BG, fg=RED,
                                   font=("Segoe UI", 11, "bold"))
        self.link_label.pack(side="right")
        self.time_label = tk.Label(header, text="0 с", bg=BG, fg=MUTED,
                                   font=("Consolas", 9))
        self.time_label.pack(side="right", padx=(0, 12))

        tabs = tk.Frame(self.root, bg=BG)
        tabs.pack(fill="x", padx=12)
        self.page_buttons = {}
        for name, title in (("screen", "ЭКРАН"), ("protections", "ЗАЩИТЫ")):
            button = tk.Button(tabs, text=title, command=lambda n=name: self._show(n),
                               bg=PANEL, fg=FG, activebackground=BORDER,
                               activeforeground=FG, relief="flat",
                               font=("Segoe UI", 9, "bold"), padx=14, pady=3,
                               cursor="hand2")
            button.pack(side="left", padx=(0, 6))
            self.page_buttons[name] = button

        self.pages = tk.Frame(self.root, bg=BG)
        self.pages.pack(fill="both", expand=True, padx=12, pady=6)
        self.page_frames = {
            "screen": self._build_screen_page(),
            "protections": self._build_protections_page(),
        }
        self._show("screen")

        self._build_buttons()
        self._build_log()

    def _build_screen_page(self):
        page = tk.Frame(self.pages, bg=BG)

        screen = tk.Frame(page, bg=SCREEN, highlightbackground=BORDER,
                          highlightthickness=1)
        screen.pack(fill="x")

        grid = tk.Frame(screen, bg=SCREEN)
        grid.pack(fill="x", padx=10, pady=(10, 4))
        self.value_labels = {}
        for index, (name, unit, title) in enumerate(CHANNELS):
            cell = tk.Frame(grid, bg=SCREEN, highlightbackground=BORDER,
                            highlightthickness=1, cursor="hand2")
            cell.grid(row=index // 2, column=index % 2, sticky="nsew",
                      padx=4, pady=4)
            grid.grid_columnconfigure(index % 2, weight=1)

            top = tk.Frame(cell, bg=SCREEN)
            top.pack(fill="x", padx=8, pady=(4, 0))
            tk.Label(top, text=unit, bg=SCREEN, fg=MUTED,
                     font=("Segoe UI", 9)).pack(side="left")
            tk.Label(top, text=title, bg=SCREEN, fg=BORDER,
                     font=("Segoe UI", 8)).pack(side="right")

            value = tk.Label(cell, text="—", bg=SCREEN, fg=FG, anchor="e",
                             font=("Consolas", 24, "bold"))
            value.pack(fill="x", padx=8, pady=(0, 6))
            self.value_labels[name] = value

            for widget in (cell, value, top):
                widget.bind("<Button-1>", lambda _e, n=name: self._select(n))

        self.graph = tk.Canvas(screen, height=120, bg=SCREEN,
                               highlightthickness=0)
        self.graph.pack(fill="x", padx=14, pady=(0, 6))

        bottom = tk.Frame(screen, bg=SCREEN)
        bottom.pack(fill="x", padx=14, pady=(0, 8))
        self.selected_label = tk.Label(bottom, text="", bg=SCREEN, fg=ACCENT,
                                       font=("Segoe UI", 9))
        self.selected_label.pack(side="left")
        self.encoder_label = tk.Label(bottom, text="энкодер: 0", bg=SCREEN,
                                      fg=MUTED, font=("Consolas", 9))
        self.encoder_label.pack(side="right")

        return page

    def _build_protections_page(self):
        page = tk.Frame(self.pages, bg=BG)
        panel = tk.Frame(page, bg=SCREEN, highlightbackground=BORDER,
                         highlightthickness=1)
        panel.pack(fill="x", padx=4, pady=4)

        self.protection_labels = {}
        for row, (cmd, title) in enumerate(PROTECTIONS):
            tk.Label(panel, text=title, bg=SCREEN, fg=MUTED,
                     font=("Segoe UI", 9), anchor="w").grid(
                row=row, column=0, sticky="w", padx=10, pady=3)
            value = tk.Label(panel, text="—", bg=SCREEN, fg=FG, anchor="e",
                             font=("Consolas", 12, "bold"))
            value.grid(row=row, column=1, sticky="e", padx=10)
            self.protection_labels[cmd] = value
        panel.grid_columnconfigure(1, weight=1)
        return page

    def _build_buttons(self):
        frame = tk.Frame(self.root, bg=BG)
        frame.pack(fill="x", padx=12, pady=(0, 6))
        for column in range(4):
            frame.grid_columnconfigure(column, weight=1)

        self._button(frame, "ПУСК", self._start_test, row=0, column=0)
        self._button(frame, "СТОП", self._stop_test, row=0, column=1)
        self._button(frame, "ОБНУЛИТЬ", self._reset_null, row=0, column=2)
        self._button(frame, "F1", self._mode_test, row=0, column=3)
        self.move_up_button = self._hold_button(frame, "▲ ВВЕРХ", 1,
                                                row=1, column=0)
        self.move_down_button = self._hold_button(frame, "▼ ВНИЗ", -1,
                                                  row=1, column=1)
        encoder = tk.Frame(frame, bg=BG)
        encoder.grid(row=1, column=2, sticky="nsew", padx=3, pady=3)
        for column, (text, delta) in enumerate((("ЭНКОДЕР −", -1),
                                                ("ЭНКОДЕР +", 1))):
            tk.Button(encoder, text=text, command=lambda d=delta: self._encoder_step(d),
                      bg=PANEL, fg=FG, activebackground=BORDER,
                      activeforeground=FG, relief="flat",
                      font=("Segoe UI", 9, "bold"), pady=6,
                      cursor="hand2").grid(row=0, column=column, sticky="nsew")
            encoder.grid_columnconfigure(column, weight=1)
        self._button(frame, "F2", self._mode_pretest, row=1, column=3)
        self.grip_top_close_button = self._button(
            frame, "ЗАХВАТ ВЕРХ СЖАТЬ", self._grip_top_close, row=2, column=0)
        self.grip_top_open_button = self._button(
            frame, "ЗАХВАТ ВЕРХ РАЗЖАТЬ", self._grip_top_open, row=2, column=1)
        self.grip_bottom_close_button = self._button(
            frame, "ЗАХВАТ НИЗ СЖАТЬ", self._grip_bottom_close, row=2, column=2)
        self.grip_bottom_open_button = self._button(
            frame, "ЗАХВАТ НИЗ РАЗЖАТЬ", self._grip_bottom_open, row=2, column=3)
        self._button(frame, "ВОЗВРАТ К 0", self._return_to_zero, row=3, column=0)
        self._button(frame, "УСТАНОВКА ОБРАЗЦА", self._set_sample, row=3, column=1)
        self._button(frame, "УСТАНОВКА 0", self._set_zero, row=3, column=2)

    def _hold_button(self, parent, text, direction, row, column):
        """Кнопка движения штока: ход на нажатии, стоп на отпускании."""
        button = tk.Button(parent, text=text, bg=PANEL, fg=FG,
                           activebackground=BORDER, activeforeground=FG,
                           relief="flat", font=("Segoe UI", 9, "bold"),
                           pady=6, cursor="hand2")
        button.grid(row=row, column=column, sticky="nsew", padx=3, pady=3)
        button.bind("<ButtonPress-1>",
                    lambda _e, d=direction: self._piston_start(d))
        button.bind("<ButtonRelease-1>", lambda _e: self._piston_stop())
        return button

    def _button(self, parent, text, command, row, column, bg=PANEL, fg=FG):
        button = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                           activebackground=BORDER, activeforeground=fg,
                           relief="flat", font=("Segoe UI", 9, "bold"),
                           pady=6, cursor="hand2")
        button.grid(row=row, column=column, sticky="nsew", padx=3, pady=3)
        return button

    def _build_log(self):
        frame = tk.Frame(self.root, bg=BG)
        frame.pack(fill="both", expand=False, padx=12, pady=(0, 10))
        self.log = tk.Text(frame, height=7, bg=SCREEN, fg=MUTED, relief="flat",
                           font=("Consolas", 9), wrap="none")
        self.log.pack(fill="both", expand=True)
        self.log.configure(state="disabled")

    # ------------------------------------------------------------------
    #  Кнопки
    # ------------------------------------------------------------------
    def _send(self, cmd, data=b"", note=""):
        name = pult_sim.NAMES.get(cmd, "0x%08X" % cmd)
        suffix = (" (%s)" % note) if note else ""
        if self.sim.command(cmd, data):
            self._log("→ %s%s" % (name, suffix))
        else:
            self._log("→ %s%s — нет связи, команда не отправлена"
                      % (name, suffix))

    def _start_test(self):
        self._send(CMD_START_TEST)

    def _stop_test(self):
        self._send(CMD_STOP_TEST)

    def _mode_test(self):
        self._log("F1: режим теста (переключение режима пульта)")

    def _mode_pretest(self):
        self._log("F2: режим предтеста (переключение режима пульта)")

    def _return_to_zero(self):
        """Ход к координате 0.0: SET_CONST_DISPLACEMENT_MODE (0.0, скорость).

        0xD6 — удержание текущей координаты, стенд по нему не едет; в эталоне
        ход к координате задаётся этим кадром с конечной целью вместо DBL_MAX.
        """
        if self.piston_dir:
            self._piston_stop()
        speed = SPEED / SPEED_DIVISOR if SPEED_DIVISOR > 0 else SPEED
        self._send(CMD_SET_CONST_DISPLACEMENT_MODE,
                   struct.pack(">dd", 0.0, speed),
                   "возврат к 0, %.3f мм/с" % speed)

    def _set_sample(self):
        self._log("режим установки образца (переключение режима пульта)")

    def _set_zero(self):
        self._send(CMD_POSITION_CAL, note="установка 0")

    def _reset_null(self):
        """«Обнулить»: F, L, D — RESET и сразу CALIBRATION по каждой оси.

        Последовательность живёт в pult_sim.PultSim.zero_readings(), чтобы
        имитатор повторял прошивку и проверялся тестами без окна.
        """
        if not self.sim.zero_readings():
            self._log("→ обнуление F, L, D — нет связи, команды не отправлены")
            return
        for reset_cmd, cal_cmd in pult_sim.ZERO_CHANNELS:
            self._log("→ %s (сброс нуля) + %s (калибровка)"
                      % (pult_sim.NAMES.get(reset_cmd, "0x%08X" % reset_cmd),
                         pult_sim.NAMES.get(cal_cmd, "0x%08X" % cal_cmd)))

    def _grip_top_close(self):
        self.grip_top = True
        self._apply_grip()
        self._log("захват верх: сжат (аппаратная кнопка, в обмен не идёт)")

    def _grip_top_open(self):
        self.grip_top = False
        self._apply_grip()
        self._log("захват верх: разжат (аппаратная кнопка, в обмен не идёт)")

    def _grip_bottom_close(self):
        self.grip_bottom = True
        self._apply_grip()
        self._log("захват низ: сжат (аппаратная кнопка, в обмен не идёт)")

    def _grip_bottom_open(self):
        self.grip_bottom = False
        self._apply_grip()
        self._log("захват низ: разжат (аппаратная кнопка, в обмен не идёт)")

    def _apply_grip(self):
        pairs = (
            (self.grip_top_close_button, self.grip_top),
            (self.grip_top_open_button, not self.grip_top),
            (self.grip_bottom_close_button, self.grip_bottom),
            (self.grip_bottom_open_button, not self.grip_bottom),
        )
        for button, active in pairs:
            button.configure(bg=ACCENT if active else PANEL,
                             fg="#04231f" if active else FG)

    def _piston_start(self, key_dir):
        """Нажата ВВЕРХ (+1) или ВНИЗ (−1): медленный ход, как в эталоне."""
        if self.piston_dir:
            self._piston_stop()
        direction = key_dir * PISTON_DIRECTION * MAIN_PISTON_DIRECTION
        if direction == 0:
            self._log("вверх/вниз: движение запрещено "
                      "(main_piston_direction = 0)")
            return
        direction = 1 if direction > 0 else -1
        self.piston_dir = key_dir
        speed = SPEED / SPEED_DIVISOR if SPEED_DIVISOR > 0 else SPEED
        self._send(CMD_SET_CONST_DISPLACEMENT_MODE,
                   struct.pack(">dd", math.copysign(sys.float_info.max,
                                                   direction), speed),
                   "%s, %.3f мм/с" % ("вверх" if key_dir > 0 else "вниз", speed))
        self._piston_hold()

    def _piston_hold(self):
        """Traverse::forTickerAttach: удержание координаты каждые 90 мс."""
        self.piston_timer = None
        if not self.piston_dir:
            return
        self._send(CMD_HOLD_POSITION, b"", "удержание при движении")
        self.piston_timer = self.root.after(PISTON_TICK_MS, self._piston_hold)

    def _piston_stop(self):
        """Кнопка отпущена: STOP_PISTON и снятие тикера, как Traverse::Stop."""
        if self.piston_timer is not None:
            self.root.after_cancel(self.piston_timer)
            self.piston_timer = None
        if not self.piston_dir:
            return
        self.piston_dir = 0
        self._send(CMD_STOP_PISTON, b"", "кнопка вверх/вниз отпущена")

    def _encoder_step(self, delta=1):
        self.encoder += delta
        self.encoder_label.configure(text="энкодер: %d" % self.encoder)
        self._log("энкодер: %d" % self.encoder)

    # ------------------------------------------------------------------
    #  Приём
    # ------------------------------------------------------------------
    def handle_frame(self, cmd, data):
        if cmd == pult_sim.TM_SYNC_CHANNELS:
            channels = pult_sim.decode_channels(data)
            for name, value in channels.items():
                if name not in self.values:
                    continue
                self.values[name] = value
                self.history[name].append(value)
            self.telemetry_count += 1
            return

        if cmd == pult_sim.TM_BOARD_STATUS:
            board = pult_sim.decode_board_status(data)
            if board != self.board:
                self.board = board
                self._log("плата: testStatus=%s, workMode=%s"
                          % (board.get("test_status"), board.get("work_mode")))
            return

        for code, _title in PROTECTIONS:
            if cmd == code:
                self.protections[code] = struct.unpack(">f", data)[0] \
                    if len(data) == 4 else data.hex(" ").upper()
                self._protection_label(code)
                return

        name = pult_sim.NAMES.get(cmd, "0x%08X" % cmd)
        if len(data) == 4:
            self._log("rx %s = %.4f" % (name, struct.unpack(">f", data)[0]))
        elif len(data) == 8:
            self._log("rx %s = %.4f" % (name, struct.unpack(">d", data)[0]))
        else:
            self._log("rx %s: %s" % (name, data.hex(" ").upper()))

    def on_event(self, kind, **fields):
        if kind == "connect":
            self.link_label.configure(text="СВЯЗЬ", fg=ACCENT)
            self._log("связь установлена телеметрией — шлю firstMsg()")
        elif kind == "disconnect":
            self.link_label.configure(text="НЕТ СВЯЗИ", fg=RED)
            self._log("5 с без телеметрии — связь потеряна")
        elif kind == "handshake":
            self.link_label.configure(text="НЕТ СВЯЗИ · FF FF", fg=RED)
        elif kind == "tx" and not fields.get("batch"):
            # пачку запросов в журнал не пишем: она уходит каждые 2 с
            self._log("tx %s" % fields.get("name"))

    # ------------------------------------------------------------------
    #  Экран
    # ------------------------------------------------------------------
    def _show(self, name):
        for page_name, frame in self.page_frames.items():
            if page_name == name:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for page_name, button in self.page_buttons.items():
            active = page_name == name
            button.configure(bg=ACCENT if active else PANEL,
                             fg="#04231f" if active else FG)

    def _select(self, name):
        self.selected = name
        self._draw_graph()

    def _protection_label(self, cmd):
        value = self.protections.get(cmd)
        if value is None:
            text = "—"
        elif isinstance(value, str):
            text = value
        elif cmd in (0x01000027, 0x0100002B, 0x01000091):
            text = "%d" % int(value)
        else:
            text = "%.3f" % value
        self.protection_labels[cmd].configure(text=text)

    def _refresh(self):
        for name, label in self.value_labels.items():
            value = self.values[name]
            label.configure(text="—" if value is None else
                            ("%d" % value if name == "time" else "%.3f" % value))
        self.encoder_label.configure(text="энкодер: %d" % self.encoder)
        self.time_label.configure(text="%.0f с" % (time.monotonic() - self.started))
        self._draw_graph()
        self.root.after(100, self._refresh)

    def _draw_graph(self):
        canvas = self.graph
        canvas.delete("all")
        width = canvas.winfo_width() or 640
        height = int(canvas["height"])
        canvas.create_line(0, height - 1, width, height - 1, fill=BORDER)
        canvas.create_text(6, 8, anchor="w", fill=MUTED,
                           font=("Segoe UI", 8),
                           text="график: " + dict(
                               (n, u) for n, u, _t in CHANNELS)[self.selected])

        points = list(self.history[self.selected])
        if len(points) < 2:
            return
        low, high = min(points), max(points)
        if high - low < 1e-9:
            low, high = low - 1.0, high + 1.0
        span = high - low
        step = width / max(1, len(points) - 1)
        coords = []
        for index, value in enumerate(points):
            x = index * step
            y = height - 8 - (value - low) / span * (height - 24)
            coords.extend((x, y))
        canvas.create_line(*coords, fill=ACCENT, width=2)

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", "%7.2f  %s\n"
                        % (time.monotonic() - self.started, text))
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > 400:
            self.log.delete("1.0", "100.0")
        self.log.see("end")
        self.log.configure(state="disabled")
        # В файл журнала — только действия оператора; кадры rx/tx пишет
        # pult_sim.SessionLog с расшифровкой, дублировать их не нужно.
        if self.on_action is not None and not text.startswith(("rx ", "tx ")):
            self.on_action(text)
