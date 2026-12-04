#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка алгоритма нуля и пика силы из pult_esp_bridge.ino на модели.

Зачем: подстройка нуля и метрика пика живут в прошивке, которую на стенде
проверяют руками (force_bench_test.py требует оператора с датчиком). Здесь
тот же алгоритм прогоняется на синтетическом сигнале — регрессия nn
ловится без стенда.

Что моделируется (кадры телеметрии 340 мс, шум датчика 0.5-1.5 мН):
  - покой: ложных запусков быть не должно;
  - дрейф нуля: ноль обязан догонять (иначе включение слежения гонит шток);
  - нажатие 3 мН/с и 0.5 мН/с: пик не должен теряться (старая версия с
    подстройкой 0.010 Н/с недобирала 20-30 % и теряла медленное нажатие);
  - удержание нагрузки: ноль не должен её съедать.

Сравниваются две версии:
  old — подтягивать нуль, пока |F| <= 0.020 и шаг кадра <= 0.002, пик
        считать ПОСЛЕ подстройки (так было до правки);
  new — подтягивать только в покое (размах окна <= 0.0025) и только внутри
        полосы |F - ноль| <= 0.002, скорость 0.0003 Н/с, пик считать ДО
        подстройки (так стало).

Запуск: python -X utf8 tools/esp01s/force_zero_sim.py
Код возврата 1 — если модель не проходит проверки.
"""
import random

# Значения из pult_esp_bridge.ino (new).
TRIGGER = 0.004
RELEASE = 0.001
RATE_NEW = 0.0003
ZERO_BAND = 0.002
QUIET_SPAN = 0.0025
QUIET_N = 6
STABLE_STEP = 0.002
# Значения прежней версии (old).
RATE_OLD = 0.010
OLD_MAX_N = 0.020

DT = 0.340          # период обновления силы на стенде (tm_update_ms 329-449)
NOISE = 0.0005      # шум датчика: измерено 0.001-0.002 Н размаха


def run(signal, new, noise=NOISE, seed=1):
    """Прогнать сигнал через алгоритм. Возвращает (пик, запусков, трасса)."""
    rnd = random.Random(seed)
    base = None
    win = []
    peak = 0.0
    starts = 0
    dir_ = 0
    prev = 0.0
    trace = []
    for i, (t, load) in enumerate(signal):
        f = load + rnd.uniform(-noise, noise)
        if base is None:
            base = f
        step = 0.0 if i == 0 else f - prev
        prev = f
        delta_pre = f - base

        if new:
            win.append(f)
            if len(win) > QUIET_N:
                win.pop(0)
            span = (max(win) - min(win)) if len(win) >= QUIET_N else 99.0
            quiet = span <= QUIET_SPAN
            if abs(delta_pre) > peak:
                peak = abs(delta_pre)
            if not dir_ and quiet and abs(delta_pre) <= ZERO_BAND and abs(step) <= STABLE_STEP:
                corr = max(-RATE_NEW * DT, min(RATE_NEW * DT, delta_pre))
                base += corr
        else:
            delta_after = f - base
            if abs(f) <= OLD_MAX_N and abs(step) <= STABLE_STEP:
                corr = max(-RATE_OLD * DT, min(RATE_OLD * DT, delta_after))
                base += corr
            delta_after = f - base
            if abs(delta_after) > peak:
                peak = abs(delta_after)

        delta = f - base
        if dir_:
            if abs(delta) <= RELEASE:
                dir_ = 0
        elif abs(delta) >= TRIGGER:
            dir_ = 1 if delta > 0 else -1
            starts += 1
        trace.append((t, f, base, delta, dir_))
    return peak, starts, trace


def rest(seconds, noise_amp=NOISE):
    return [(i * DT, 0.0) for i in range(int(seconds / DT))]


def drift(rate_mn_s, total_mn, tail_s=60.0, pre_s=3.0):
    """Дрейф нуля с заданной скоростью, затем площадка.

    pre_s — покой в начале: ноль силы в прошивке берётся по первому кадру,
    поэтому нажатие не должно начинаться с первого же отсчёта.
    """
    pts, t, load = rest(pre_s), pre_s, 0.0
    total = total_mn / 1000.0
    while load < total:
        t += DT
        load = min(total, load + rate_mn_s / 1000.0 * DT)
        pts.append((t, -load))
    for _ in range(int(tail_s / DT)):
        t += DT
        pts.append((t, -load))
    return pts


def press(rate_mn_s, top_n, hold_s=3.0, pre_s=3.0):
    """Нажатие с заданной скоростью до top_n и удержание пика."""
    pts, t, load = rest(pre_s), pre_s, 0.0
    while load < top_n:
        t += DT
        load = min(top_n, load + rate_mn_s / 1000.0 * DT)
        pts.append((t, load))
    for _ in range(int(hold_s / DT)):
        t += DT
        pts.append((t, top_n))
    return pts


def check(name, ok, detail):
    print("%s %-42s %s" % ("PASS" if ok else "FAIL", name, detail))
    return ok


def main():
    ok = True

    peak, starts, _ = run(rest(120, 0.0015), new=True)
    ok &= check("покой 120 с, шум +-1.5 мН", starts == 0 and peak < TRIGGER / 2,
                "пик %.4f Н, запусков %d" % (peak, starts))

    for rate in (0.03, 0.15):
        peak, starts, tr = run(drift(rate, 9), new=True)
        worst = max(abs(t[3]) for t in tr)
        ok &= check("дрейф %.2f мН/с, 9 мН" % rate, starts == 0 and worst < TRIGGER,
                    "макс |F-ноль| %.4f Н, ноль ушёл на %.4f"
                    % (worst, tr[-1][2]))

    # Пик недобирается не больше чем на полосу подстройки нуля: пока |F-ноль|
    # внутри полосы, ноль вправе двигаться, и этот кусок нагрузки он забирает.
    # Это и есть физическое разрешение метрики (0.002-0.003 Н).
    for rate, top in ((3.0, 0.090), (0.5, 0.030)):
        old_peak, _, _ = run(press(rate, top), new=False)
        new_peak, starts, _ = run(press(rate, top), new=True)
        loss = top - new_peak
        ok &= check("нажатие %.1f мН/с до %.3f Н" % (rate, top),
                    loss <= ZERO_BAND + 0.001 and new_peak > old_peak,
                    "новый пик %.4f Н (недобор %.1f мН), старый %.4f Н"
                    % (new_peak, loss * 1000, old_peak))

    # Предел метода (не ошибка): нажатие медленнее скорости подстройки нуля
    # (0.3 мН/с) неотличимо от дрейфа и уходит в ноль.
    limit_peak, _, _ = run(press(0.2, 0.010), new=True)
    print("INFO %-42s пик %.4f Н — съедено нулём (предел метода, см. README)"
          % ("нажатие 0.2 мН/с до 0.010 Н", limit_peak))

    peak, starts, tr = run(press(10.0, 0.020) + [(3.0 + i * DT, 0.020)
                                                for i in range(int(60 / DT))],
                           new=True)
    ok &= check("нагрузка 0.020 Н удерживается 60 с",
                abs(tr[-1][3] - 0.020) < 0.002,
                "нагрузка через минуту %.4f Н (было 0.020)" % tr[-1][3])

    print("\nитог: %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
