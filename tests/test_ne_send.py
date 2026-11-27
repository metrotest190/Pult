#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тест повтора GET в tools/ne_send.py на поддельном COM-порте.

Проверяется именно то, ради чего сделан повтор: если ответ на первую попытку
потерялся, повторный запрос добывает ответ, и прогон не падает. Порт
подменяется модулем ``serial`` из sys.modules, поэтому железо не нужно.

Запуск: python tests/test_ne_send.py
"""
import contextlib
import io
import os
import struct
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ne_send  # noqa: E402  (путь добавлен выше)

checks = 0
failures = 0


def check(cond, what):
    global checks, failures
    checks += 1
    if not cond:
        failures += 1
        print("FAIL: %s" % what)


class FakePort:
    """COM-порт, который теряет ответы на первые ``lost`` запросов."""

    def __init__(self, answer=b"", lost=0):
        self.answer = answer
        self.lost = lost
        self.writes = []
        self.rx = b""

    # --- контекстный менеджер, как у serial.Serial ---
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, data):
        self.writes.append(bytes(data))
        if len(self.writes) > self.lost:
            self.rx += self.answer
        return len(data)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        return len(self.rx)

    def read(self, size=1):
        chunk, self.rx = self.rx[:size], self.rx[size:]
        if not chunk:
            time.sleep(0.002)      # не крутить цикл ожидания вхолостую
        return chunk


class FakeSerialModule:
    """Подмена модуля ``serial``: помнит последний созданный порт."""

    def __init__(self, answer=b"", lost=0):
        self.answer = answer
        self.lost = lost
        self.port = None

    def Serial(self, *args, **kwargs):   # noqa: N802 (имя как в pyserial)
        self.port = FakePort(self.answer, self.lost)
        return self.port


def response(command, value):
    """Ответ пульта: get-pos со значением 12.45."""
    return ne_send.build(ne_send.CMD[command], struct.pack(">f", value))


def run(argv, fake):
    """Вызвать main() с подменённым портом -> (код, вывод)."""
    sys.modules["serial"] = fake
    sys.argv = ["ne_send.py"] + argv
    out = io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out):
            ne_send.main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue()


def test_lost_first_answer_recovered():
    """Первая попытка теряется — повтор добывает ответ."""
    fake = FakeSerialModule(response("get-pos", 12.45), lost=1)
    code, out = run(["-p", "COM_TEST", "--read", "-t", "0.2",
                     "--retries", "2", "get-pos"], fake)

    check(code == 0, "потеря ответа не должна ронять прогон (код %r)" % code)
    check("повтор 2/2" in out, "должен быть напечатан повтор 2/2")
    check("rx: get-pos -> 12.4500" in out, "ответ должен быть разобран")
    writes = fake.port.writes
    check(len(writes) == 2, "должно уйти ровно два запроса")
    check(len(writes) >= 2 and writes[0] == writes[1],
          "повтор шлёт тот же кадр")


def test_default_retries_is_three():
    """По умолчанию для get-* три попытки: две потери переживаются."""
    fake = FakeSerialModule(response("get-pos", 7.5), lost=2)
    code, out = run(["-p", "COM_TEST", "--read", "-t", "0.2", "get-pos"], fake)

    check(code == 0, "третья попытка должна добыть ответ (код %r)" % code)
    check("повтор 3/3" in out, "должен быть напечатан повтор 3/3")
    check("rx: get-pos -> 7.5000" in out, "ответ должен быть разобран")
    check(len(fake.port.writes) == 3, "должно уйти три запроса")


def test_single_attempt_fails():
    """С --retries 1 потеря ответа — ошибка, как и раньше."""
    fake = FakeSerialModule(response("get-pos", 1.0), lost=1)
    code, out = run(["-p", "COM_TEST", "--read", "-t", "0.2",
                     "--retries", "1", "get-pos"], fake)

    check(code == 1, "без повтора прогон должен падать (код %r)" % code)
    check("повтор" not in out, "повтора быть не должно")
    check(len(fake.port.writes) == 1, "должен уйти один запрос")


def test_set_is_not_retried_by_default():
    """Для set-* по умолчанию одна попытка: запрос значения не повторяем молча."""
    fake = FakeSerialModule(response("set-pos", 1.0), lost=99)
    code, out = run(["-p", "COM_TEST", "--read", "-t", "0.2",
                     "set-pos", "5"], fake)

    check(code == 1, "set-* без ответа — ошибка (код %r)" % code)
    check("повтор" not in out, "set-* не должен повторяться по умолчанию")
    check(len(fake.port.writes) == 1, "должен уйти один запрос")


def main():
    test_lost_first_answer_recovered()
    test_default_retries_is_three()
    test_single_attempt_fails()
    test_set_is_not_retried_by_default()

    if failures:
        print("\n%d из %d проверок провалено" % (failures, checks))
        return 1
    print("OK: %d проверок" % checks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
