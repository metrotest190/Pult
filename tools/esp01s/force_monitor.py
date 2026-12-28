#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Живой монитор всех каналов ESP (L, F, D) — куда приходит нажатие.

Печатает L/F/D раз в секунду и максимум по каждому каналу. Нужен, чтобы
понять, реагирует ли датчик силы и не уходит ли усилие в другой канал.

Запуск:
    python -X utf8 tools/esp01s/force_monitor.py --seconds 25 --all
"""
import argparse
import sys
import time
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def get(url, timeout=3.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="192.168.18.13")
    ap.add_argument("--seconds", type=float, default=25.0)
    ap.add_argument("--every", type=float, default=0.2)
    ap.add_argument("--all", action="store_true", help="печатать L, F и D")
    args = ap.parse_args()

    base = "http://%s" % args.host
    get(base + "/force?c=0")
    get(base + "/force?reset=1")
    time.sleep(0.3)

    print("монитор L/F/D, %.0f с. Нажимайте на датчик силы." % args.seconds)
    lo = [1e9, 1e9, 1e9]
    hi = [-1e9, -1e9, -1e9]
    names = ("L", "F", "D")
    t0 = time.time()
    last = 0.0
    while time.time() - t0 < args.seconds:
        try:
            parts = get(base + "/data").split()
            if parts[0] != "live":
                time.sleep(args.every)
                continue
            vals = [float(parts[1]), float(parts[2]), float(parts[3])]
        except Exception:
            time.sleep(args.every)
            continue
        for i, v in enumerate(vals):
            lo[i] = min(lo[i], v)
            hi[i] = max(hi[i], v)
        now = time.time() - t0
        if now - last >= 1.0:
            print("  t=%5.1f  L=%+10.4f  F=%+9.5f  D=%+9.5f" % (now, *vals))
            last = now
        time.sleep(args.every)

    print("\nразмах за сессию:")
    for i, n in enumerate(names):
        print("  %s: min %+.5f  max %+.5f  размах %.5f"
              % (n, lo[i], hi[i], hi[i] - lo[i]))
    fspan = hi[1] - lo[1]
    if fspan < 0.002:
        print("\nF не менялась: нажатие не доходит до канала силы.")
        print("Проверьте: датчик силы подключён? нажимаете на сам датчик?")
    else:
        print("\nF реагирует: размах %.5f Н." % fspan)


if __name__ == "__main__":
    main()
