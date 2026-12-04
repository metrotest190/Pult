#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Стендовый тест режима слежения за силой (ESP-01S, HTTP :80).

Проверяет прошивку pult_esp_bridge на реальном стенде: связь, телеметрию,
шум силы, пик усилия оператора и закон «сила -> скорость».

Этапы:
  1. связь       — /stats и /data отвечают, телеметрия идёт;
  2. покой       — шум силы и период телеметрии (нижний предел реакции);
  3. нагружение  — оператор давит на датчик до рабочего максимума,
                   программа фиксирует пик (peak_N);
  4. порог       — сверка с фиксированным FORCE_FULL_N (0.050 Н);
  5. закон       — таблица «сила -> скорость» и, по желанию, живая проверка
                   в режиме слежения (шток поедет!).

Безопасность: этапы 1-4 шток не двигают — режим слежения остаётся
выключенным, движение не выдаётся. Этап 5 требует --live и явного
подтверждения: в нём включается слежение, и шток реально едет.

Запуск:
    python -X utf8 tools/esp01s/force_bench_test.py
    python -X utf8 tools/esp01s/force_bench_test.py --host 192.168.4.1
    python -X utf8 tools/esp01s/force_bench_test.py --live
"""
import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Константы из pult_esp_bridge.ino — сверяем с ними измерения.
FORCE_TRIGGER_N = 0.004
FORCE_RELEASE_N = 0.001
FORCE_FAST_TRIGGER_N = 0.010
FORCE_SPEED_MIN = 3.0
FORCE_SPEED_MAX = 20.0
FORCE_FULL_N = 0.050


def http_get(host, path, timeout=3.0):
    url = "http://%s%s" % (host, path)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def get_stats(host):
    """Разобрать /stats в словарь. Числа — float/int, остальное строками."""
    text = http_get(host, "/stats")
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, val = parts
        try:
            out[key] = float(val) if ("." in val or "e" in val.lower()) else int(val)
        except ValueError:
            out[key] = val.strip()
    return out


def get_data(host):
    text = http_get(host, "/data").split()
    if not text or text[0] != "live":
        return None
    return {"L": float(text[1]), "F": float(text[2]), "D": float(text[3]),
            "mode": int(text[4]) if len(text) > 4 else 0}


class Report:
    """Итог теста: печать в консоль и сохранение JSON рядом со скриптом."""

    def __init__(self):
        self.steps = []
        self.data = {}

    def step(self, name, ok, detail):
        self.steps.append({"step": name, "ok": ok, "detail": detail})
        print("%s %-16s %s" % ("PASS" if ok else "FAIL", name, detail))

    def info(self, key, value):
        self.data[key] = value

    def save(self, path):
        payload = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "steps": self.steps, "data": self.data}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print("\nотчёт: %s" % path)


def wait_frames(host, min_frames=5, timeout=6.0):
    """Дождаться, пока телеметрия реально пойдёт."""
    t0 = time.time()
    base = get_stats(host).get("tm_frames", 0)
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        now = get_stats(host).get("tm_frames", 0)
        if now - base >= min_frames:
            return now - base
    return 0


def stage_link(host, rep):
    print("\n== 1. Связь ==")
    try:
        st = get_stats(host)
    except (urllib.error.URLError, OSError) as e:
        rep.step("связь", False, "нет ответа %s: %s" % (host, e))
        return None
    # Незнакомый путь на ESP отдаёт HTML страницы с кодом 200, поэтому
    # наличие ключей /stats — единственный признак новой прошивки.
    if "tm_frames" not in st:
        rep.step("связь", False,
                 "ESP отвечает, но /stats нет — на модуле старая прошивка, "
                 "нужно прошить build/esp_fw/pult_esp_bridge.ino.bin")
        return None
    rep.step("связь", True, "/stats отвечает")
    got = wait_frames(host)
    rep.step("телеметрия", got > 0, "пришло %d кадров за ожидание" % got)
    if got == 0:
        return st
    d = get_data(host)
    rep.step("/data", d is not None, "live" if d else "stale")
    if st.get("bad_values", 0):
        rep.step("NaN/Inf", False,
                 "отброшено %d не-чисел (прошивка их игнорирует)"
                 % st["bad_values"])
    else:
        rep.step("NaN/Inf", True, "не-чисел не было")
    return st


def stage_idle(host, rep, seconds):
    print("\n== 2. Покой: шум силы и период телеметрии ==")
    http_get(host, "/force?reset=1")   # чистый пик
    samples = []
    t0 = time.time()
    while time.time() - t0 < seconds:
        d = get_data(host)
        if d:
            samples.append(d["F"])
        time.sleep(0.1)
    st = get_stats(host)
    if len(samples) < 5:
        rep.step("покой", False, "мало данных: %d" % len(samples))
        return st
    noise = statistics.pstdev(samples)
    span = max(samples) - min(samples)
    rep.info("noise_std", round(noise, 5))
    rep.info("noise_span", round(span, 5))
    rep.step("шум силы", span < FORCE_TRIGGER_N,
             "std %.5f Н, размах %.5f Н (порог запуска %.3f)"
             % (noise, span, FORCE_TRIGGER_N))
    # Пульт шлёт кадры пачками дублей: tm_period_ms считает все кадры, а для
    # контура важен tm_update_ms — интервал смены ЗНАЧЕНИЯ силы.
    upd = st.get("tm_update_ms", 0)
    period = upd or st.get("tm_period_ms", 0)
    rep.info("tm_update_ms", upd)
    rep.info("tm_period_ms", st.get("tm_period_ms", 0))
    rep.step("период TM", 0 < period < 1500,
             "%d мс — нижний предел реакции контура" % period)
    # Залипание нуля: в покое |F - baseline| обязана быть ниже порога,
    # иначе включение слежения даёт ход штока без нажатия.
    idle_delta = st.get("noise", 999.0)
    rep.info("idle_delta", round(idle_delta, 5))
    rep.step("ноль силы", idle_delta < FORCE_TRIGGER_N,
             "|F - baseline| = %.4f Н при пороге %.3f Н"
             % (idle_delta, FORCE_TRIGGER_N))
    # Окно покоя: ноль подстраивается только когда размах силы в окне — шум.
    # Если прошивка в покое видит не покой, ноль стоит и дрейф копится.
    if "span_N" not in st:
        rep.step("окно покоя", False,
                 "нет поля span_N — на модуле прошивка без новой метрики нуля, "
                 "нужно прошить build/esp_fw/pult_esp_bridge.ino.bin")
    else:
        span_win = st.get("span_N", 999.0)
        rep.info("span_window", round(span_win, 5))
        rep.step("окно покоя", st.get("quiet") == 1,
                 "размах %.4f Н, quiet=%s (ноль подстраивается: %s)"
                 % (span_win, st.get("quiet"),
                    "да" if st.get("quiet") == 1 else "нет"))
    rep.info("speed_min", st.get("speed_min"))
    rep.info("speed_max", st.get("speed_max"))
    rep.info("full_n", st.get("full_N"))
    return st


def stage_load(host, rep, seconds, target_n=None):
    """Оператор давит на датчик; ловим пик силы. Шток не двигается."""
    print("\n== 3. Нагружение: пик усилия ==")
    http_get(host, "/force?reset=1")
    if get_stats(host).get("mode", 0):
        rep.step("нагружение", False,
                 "режим слежения включён — сначала /force?c=0")
        return None
    print("Нажимайте на датчик силы и доведите до рабочего максимума.")
    print("Держите пик ~2 с. Жду %.0f с..." % seconds)
    peak = 0.0
    delta_max = 0.0
    t0 = time.time()
    while time.time() - t0 < seconds:
        st = get_stats(host)
        p = st.get("peak_N", 0.0)
        if p > peak:
            peak = p
            print("  пик %.4f Н (t=%.1f с)" % (peak, time.time() - t0))
        # Текущая нагрузка (F - ноль) и размах окна: по ним видно, доходит ли
        # усилие до прошивки вообще, ещё до того как пик обновится.
        d = abs(st.get("delta", 0.0))
        if d > delta_max:
            delta_max = d
            if d >= FORCE_TRIGGER_N:
                print("  нагрузка %.4f Н (размах окна %.4f Н)"
                      % (d, st.get("span_N", 0.0)))
        time.sleep(0.3)
    if peak <= 0:
        rep.step("нагружение", False, "сила не росла")
        return None
    rep.info("peak_N", round(peak, 4))
    rep.info("delta_max", round(delta_max, 4))
    # Пик ниже порога быстрого запуска означает, что усилие не прикладывали
    # (или оно не дошло до датчика F), а не что метрика его потеряла: пик
    # теперь считается по отклонению ДО подстройки нуля.
    if peak < FORCE_FAST_TRIGGER_N:
        rep.step("нажатие", False,
                 "усилие не прикладывали: пик %.4f Н < %.3f Н — датчик не "
                 "нагружали (метрика пика ни при чём)" % (peak, FORCE_FAST_TRIGGER_N))
        return None
    rep.step("пик силы", peak >= FORCE_TRIGGER_N, "%.4f Н" % peak)
    if target_n is not None and peak < target_n * 0.8:
        rep.step("достижение цели", False,
                 "пик %.3f Н меньше ожидаемых %.3f Н" % (peak, target_n))
    return peak


def stage_threshold(host, rep, peak):
    """Калибровки нет: порог полной скорости зашит в прошивке."""
    print("\n== 4. Порог полной скорости (фиксированный) ==")
    st = get_stats(host)
    got = st.get("full_N", 0.0)
    ok = abs(got - FORCE_FULL_N) < 1e-4
    rep.info("full_n", round(got, 4))
    rep.step("порог full_N", ok,
             "%.4f Н (ожидалось %.4f), при нём %.0f мм/с"
             % (got, FORCE_FULL_N, FORCE_SPEED_MAX))
    if peak >= got:
        rep.step("пик vs порог", True,
                 "пик %.4f Н >= порога — скорость выходит на %.0f мм/с"
                 % (peak, FORCE_SPEED_MAX))
    else:
        rep.step("пик vs порог", True,
                 "пик %.4f Н ниже порога — максимум %.0f мм/с не достигался"
                 % (peak, FORCE_SPEED_MAX))
    # Пропорциональность работает только если рабочее усилие соизмеримо
    # с порогом. Если пик в разы больше, закон вырождается в постоянный
    # максимум — это видно по доле точек на максимуме.
    ratio = peak / got if got > 0 else 0.0
    rep.info("peak_over_full", round(ratio, 2))
    if ratio > 3.0:
        rep.step("соразмерность", False,
                 "пик в %.0f раза выше порога %.4f Н: скорость всегда "
                 "%.0f мм/с, пропорциональность не проявляется"
                 % (ratio, got, FORCE_SPEED_MAX))
    else:
        rep.step("соразмерность", True,
                 "пик/порог = %.1f — скорость меняется по силе" % ratio)
    return got


def speed_for(force_n, full_n):
    if full_n <= 0:
        return FORCE_SPEED_MAX
    n = abs(force_n) / full_n
    if n >= 1.0:
        return FORCE_SPEED_MAX
    return FORCE_SPEED_MIN + (FORCE_SPEED_MAX - FORCE_SPEED_MIN) * n


def stage_law(host, rep, full_n, live, yes):
    print("\n== 5. Закон «сила -> скорость» ==")
    print("  сила, Н   скорость, мм/с")
    table = {}
    for frac in (0.1, 0.25, 0.5, 0.75, 1.0):
        f = full_n * frac
        s = speed_for(f, full_n)
        table["%.4f" % f] = round(s, 2)
        print("  %7.4f   %5.1f" % (f, s))
    rep.info("law", table)
    if not live:
        print("\nживая проверка не запускалась (нужен --live): шток не двигался")
        return
    print("\nВНИМАНИЕ: включается режим слежения, шток поедет по силе.")
    if not yes:
        ans = input("Продолжить? введите 'да': ").strip().lower()
        if ans not in ("да", "yes", "y"):
            rep.step("живая проверка", False, "отменено оператором")
            return
    http_get(host, "/force?c=1")
    time.sleep(0.3)
    print("Включено. Плавно нажимайте и отпускайте датчик; Ctrl+C — стоп.")
    seen = []
    t0 = time.time()
    try:
        while time.time() - t0 < 60:
            st = get_stats(host)
            f = st.get("F", 0.0)
            s = st.get("sent_speed", 0.0)
            if st.get("dir", 0) and s > 0:
                seen.append((abs(f), s))
                print("  F=%.4f Н  скорость=%.1f мм/с  (ход=%d)"
                      % (f, s, st.get("dir")))
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        http_get(host, "/force?c=0")
    if seen:
        errs = [abs(s - speed_for(f, full_n)) for f, s in seen]
        rep.step("живая проверка", max(errs) <= 1.0,
                 "точек %d, макс. расхождение %.2f мм/с"
                 % (len(seen), max(errs)))
    else:
        rep.step("живая проверка", False, "ход не запускался")


def main():
    ap = argparse.ArgumentParser(description="стендовый тест слежения за силой")
    ap.add_argument("--host", default="192.168.18.13",
                    help="адрес ESP (STA; в режиме точки доступа 192.168.4.1)")
    ap.add_argument("--idle", type=float, default=8.0,
                    help="сколько мерить покой, с (по умолчанию 8)")
    ap.add_argument("--load", type=float, default=25.0,
                    help="сколько ждать нагружения, с (по умолчанию 25)")
    ap.add_argument("--target", type=float, default=None,
                    help="ожидаемый рабочий максимум силы, Н (для проверки)")
    ap.add_argument("--live", action="store_true",
                    help="этап 5: включить слежение и проверить скорость на ходу")
    ap.add_argument("--yes", action="store_true",
                    help="не спрашивать подтверждение для --live")
    ap.add_argument("--report", default="force_bench_report.json",
                    help="куда сохранить JSON-отчёт")
    args = ap.parse_args()

    rep = Report()
    print("Стендовый тест слежения: %s" % args.host)
    st = stage_link(args.host, rep)
    if st is None:
        rep.save(args.report)
        sys.exit(1)
    stage_idle(args.host, rep, args.idle)
    peak = stage_load(args.host, rep, args.load, args.target)
    if peak is None:
        rep.save(args.report)
        sys.exit(1)
    full = stage_threshold(args.host, rep, peak)
    stage_law(args.host, rep, full, args.live, args.yes)
    rep.save(args.report)

    failed = [s for s in rep.steps if not s["ok"]]
    print("\nитог: %d/%d PASS" % (len(rep.steps) - len(failed),
                                  len(rep.steps)))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
