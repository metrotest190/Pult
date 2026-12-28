#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Стендовый тест удара и удержания силой F (ESP-01S, HTTP :80).

Проверяет два сценария новой логики «одиночного удара»:

  удар    — короткое нажатие на датчик в сторону «−» (F < 0). Ход должен
            стартовать с минимальной скорости, разогнаться до максимальной
            за FORCE_IMPACT_RAMP_MS и НЕ останавливаться при возврате F к
            нулю; следующий удар в любом направлении даёт стоп.
  удерж.  — сила держится дольше FORCE_IMPACT_HOLD_MS (1.5 с): это уже
            длительное нажатие, дальше работает обычное слежение —
            скорость по силе, стоп при возврате F к нулю.

Скрипт включает слежение (/force?c=1), снимает /stats и /data с частотой
~10 Гц, пишет лог и печатает события: удар (runs), стоп (stops), разгон
(sent_speed), переход impact -> следящий режим, возврат в покой.

ВНИМАНИЕ: при ударе шток реально поедет. Перед включением проверяется,
что стенд в покое (quiet=1, |delta| мал) — иначе режим не включается.

Запуск:
    python -X utf8 tools/esp01s/force_impact_test.py --host 192.168.4.1 --seconds 40
    python -X utf8 tools/esp01s/force_impact_test.py --host 192.168.4.1 --seconds 60 --live
"""
import argparse
import sys
import time
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

EVENT_KEYS = ("runs", "stops", "dir", "impact", "impact_armed", "wait_rest",
              "mode")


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


def fmt_stats(st):
    return ("F=%+.4f delta=%+.4f span=%.4f quiet=%d dir=%d impact=%d arm=%d "
            "rest=%d speed=%.1f runs=%d stops=%d hits=%d"
            % (st.get("F", 0), st.get("delta", 0), st.get("span_N", 0),
               st.get("quiet", 0), st.get("dir", 0), st.get("impact", 0),
               st.get("impact_armed", 0), st.get("wait_rest", 0),
               st.get("sent_speed", 0), st.get("runs", 0),
               st.get("stops", 0), st.get("speed_max_hits", 0)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="192.168.18.13")
    ap.add_argument("--seconds", type=float, default=40.0)
    ap.add_argument("--every", type=float, default=0.12)
    ap.add_argument("--live", action="store_true",
                    help="включить слежение /force?c=1 (шток поедет при ударе)")
    ap.add_argument("--keep-on", action="store_true",
                    help="не выключать слежение в конце")
    ap.add_argument("--log", default="force_impact.log")
    args = ap.parse_args()

    base = "http://%s" % args.host
    try:
        st = get_stats(args.host)
    except Exception as e:
        print("НЕТ СВЯЗИ %s: %s" % (args.host, e))
        return 1
    print("состояние до теста: %s" % fmt_stats(st))

    if args.live:
        # Включать слежение безопасно только в покое: иначе шток поедет
        # сразу после включения, ещё до удара.
        if not st.get("quiet", 0) or abs(st.get("delta", 0.0)) > 0.004:
            print("ОТКАЗ: стенд не в покое (quiet=%s, delta=%+.4f) — "
                  "шток поедет сам" % (st.get("quiet"), st.get("delta", 0.0)))
            return 2
        http_get(args.host, "/force?reset=1")
        http_get(args.host, "/force?c=1")
        time.sleep(0.3)
        st = get_stats(args.host)
        print("слежение включено: %s" % fmt_stats(st))
        if st.get("dir", 0) != 0:
            print("ОТКАЗ: после включения шток уже поехал (dir=%s) — выключаю"
                  % st.get("dir"))
            http_get(args.host, "/force?c=0")
            return 3

    print("\nЗапись %.0f с. ДЕЙСТВИЯ:" % args.seconds)
    print("  1) короткий удар по датчику в «−» (F < 0), отпустить;")
    print("     ожидание: ход вниз, разгон 3->20 мм/с, возврат F к нулю не стоп.")
    print("  2) затем короткий удар (любой) — должен быть стоп;")
    print("  3) затем длительное нажатие в «−» > 1.5 с — обычное слежение,")
    print("     отпустить — стоп при возврате F к нулю.\n")

    prev = dict(st)
    log = open(args.log, "w", encoding="utf-8")
    log.write("# force_impact_test %s  host=%s\n"
              % (time.strftime("%Y-%m-%d %H:%M:%S"), args.host))
    log.write("# t F delta span quiet dir impact arm rest speed runs stops L D\n")

    t0 = time.time()
    events = []
    while time.time() - t0 < args.seconds:
        try:
            st = get_stats(args.host)
            d = get_data(args.host)
        except Exception as e:
            print("  t=%5.1f связь пропала: %s" % (time.time() - t0, e))
            time.sleep(0.3)
            continue
        now = time.time() - t0
        L = d["L"] if d else float("nan")
        log.write("%6.2f %+8.4f %+8.4f %7.4f %d %d %d %d %d %5.1f %d %d "
                  "%+9.3f %+8.4f\n"
                  % (now, st.get("F", 0), st.get("delta", 0),
                     st.get("span_N", 0), st.get("quiet", 0), st.get("dir", 0),
                     st.get("impact", 0), st.get("impact_armed", 0),
                     st.get("wait_rest", 0), st.get("sent_speed", 0),
                     st.get("runs", 0), st.get("stops", 0), L,
                     d["D"] if d else 0.0))
        log.flush()

        # События: изменение счётчиков/флагов.
        for key in EVENT_KEYS:
            if st.get(key) != prev.get(key):
                msg = ("t=%5.1f  %s: %s -> %s   | %s"
                       % (now, key, prev.get(key), st.get(key), fmt_stats(st)))
                print("  " + msg)
                events.append(msg)
        # Заметное изменение скорости в ходе.
        if abs(st.get("sent_speed", 0.0) - prev.get("sent_speed", 0.0)) >= 1.0:
            msg = ("t=%5.1f  скорость %.1f -> %.1f мм/с (F=%+.4f delta=%+.4f)"
                   % (now, prev.get("sent_speed", 0.0), st.get("sent_speed", 0.0),
                      st.get("F", 0), st.get("delta", 0)))
            print("  " + msg)
            events.append(msg)
        prev = dict(st)
        time.sleep(args.every)

    log.close()

    st = get_stats(args.host)
    print("\n== Итог ==")
    print("  " + fmt_stats(st))
    print("  L = %+.3f  D = %+.4f" % (get_data(args.host)["L"],
                                      get_data(args.host)["D"]))
    print("  событий: %d" % len(events))
    print("  лог: %s" % args.log)

    if args.live and not args.keep_on:
        http_get(args.host, "/force?c=0")
        print("  слежение выключено (/force?c=0)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
