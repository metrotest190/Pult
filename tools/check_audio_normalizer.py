"""Проверка AudioNormalizer: порт алгоритма на Python + синтетические сигналы.

Запуск: python tools/check_audio_normalizer.py
Сверяет инварианты, которые важны для Vosk: усиление в границах, фоновый
шум не усиливается, тихая речь поднимается, клиппинга нет.

Речь моделируется пакетами с паузами — как реальная команда, а не
непрерывным тоном: квантильный пол по определению не поднимает сигнал,
который занимает всё окно.
"""
import math
import random

TARGET_PEAK = 0.70
MAX_GAIN = 16.0
SNR_FACTOR = 2.5
FLOOR_PERCENTILE = 15
RELEASE_MS = 800.0
BLOCK_MS = 20.0
BLOCK_SAMPLES = 320
WINDOW_SECONDS = 8.0
PERCENTILE_EVERY = 5
WARMUP_FRACTION = 0.25
MIN_FLOOR = 0.0005
SR = 16000


class Normalizer:
    def __init__(self):
        self.window_blocks = int(WINDOW_SECONDS * 1000 / BLOCK_MS)
        self.window = [0.0] * self.window_blocks
        self.pos = 0
        self.filled = 0
        self.since = 0
        self.speech_peak = 0.0
        self.floor = 0.0
        self.gain = 1.0
        self.primed = False

    def _recalc_floor(self):
        if self.filled <= 0:
            return
        s = sorted(self.window[:self.filled])
        idx = min(max(int(self.filled * FLOOR_PERCENTILE / 100), 0), self.filled - 1)
        self.floor = s[idx]

    def process(self, buf):
        """buf: список int16. Возвращает (выход, усиление)."""
        if not buf:
            return buf, self.gain

        cur = max(abs(s) for s in buf) / 32768.0

        if not self.primed:
            self.primed = True
            self.speech_peak = cur
            return buf, self.gain

        self.window[self.pos] = cur
        self.pos = (self.pos + 1) % self.window_blocks
        if self.filled < self.window_blocks:
            self.filled += 1
        self.since += 1
        if self.since >= PERCENTILE_EVERY:
            self.since = 0
            self._recalc_floor()

        release_alpha = min(1.0, BLOCK_MS / RELEASE_MS)
        self.speech_peak = (cur if cur > self.speech_peak
                            else self.speech_peak + (cur - self.speech_peak) * release_alpha)

        if self.filled < self.window_blocks * WARMUP_FRACTION:
            want = 1.0
        else:
            floor_now = max(self.floor, MIN_FLOOR)
            threshold = floor_now * SNR_FACTOR
            raw = min(max(TARGET_PEAK / self.speech_peak, 1.0), MAX_GAIN)
            boost = min(max((self.speech_peak / threshold - 1.0) / 2.0, 0.0), 1.0)
            want = 1.0 + (raw - 1.0) * boost
        self.gain = max(1.0, self.gain + (want - self.gain) * 0.2)

        g = self.gain
        out = []
        for s in buf:
            v = s * g
            v = 32767.0 if v > 32767.0 else (-32768.0 if v < -32768.0 else v)
            out.append(int(v))
        return out, self.gain


def peak_of(samples):
    return max((abs(s) for s in samples), default=0) / 32768.0


def tone(seconds, amp, freq=220.0):
    total = int(seconds * SR)
    return [max(-32768, min(32767, int(amp * math.sin(2 * math.pi * freq * i / SR))))
            for i in range(total)]


def noisy(seconds, amp, sigma):
    total = int(seconds * SR)
    return [max(-32768, min(32767, int(amp * math.sin(2 * math.pi * 220 * i / SR)
                                     + random.gauss(0, sigma))))
            for i in range(total)]


def speech(seconds, amp, sigma, on_s=0.5, off_s=0.4):
    """Команда: пакеты речи через паузы — как реальная команда голосом."""
    out = []
    t = 0.0
    on = True
    while t < seconds:
        dur = on_s if on else off_s
        seg = noisy(dur, amp if on else 0.0, sigma)
        out.extend(seg)
        t += dur
        on = not on
    return out


def blocks(samples):
    for i in range(0, len(samples) - BLOCK_SAMPLES + 1, BLOCK_SAMPLES):
        yield samples[i:i + BLOCK_SAMPLES]


def run(name, samples, expect=None, quiet=False):
    n = Normalizer()
    outs, gains = [], []
    for b in blocks(samples):
        o, g = n.process(list(b))
        outs.extend(o)
        gains.append(g)
    tail = gains[-100:]
    avg = sum(tail) / len(tail)
    line = (f"{name:32s} вход пик {peak_of(samples):.4f}  "
            f"усиление {avg:5.2f}  выход пик {peak_of(outs):.4f}  пол {n.floor:.4f}")
    if expect is not None:
        ok = expect(avg)
        line += "  OK" if ok else "  FAIL"
        print(line)
        return 0 if ok else 1, avg, outs, n
    print(line)
    return 0, avg, outs, n


def main():
    random.seed(7)
    fails = 0
    print("=== инварианты ===")

    # 1. Фоновый шум: усиления быть не должно.
    f, _, _, _ = run("шум -44 дБFS (12 с)", noisy(12.0, 0.0, 60), lambda a: a < 1.05)
    fails += f

    # 2. Очень громкий сигнал: не ослабляем, клиппинга нет.
    f, _, outs, _ = run("громкий (пик 0.92)", tone(5.0, 30000), lambda a: a < 1.05)
    fails += f
    clip_ok = max(abs(s) for s in outs) <= 32767
    print(f"{'  клиппинг':32s} макс {max(abs(s) for s in outs)}  {'OK' if clip_ok else 'FAIL'}")
    fails += 0 if clip_ok else 1

    # 3. Тихая команда на фоне шума: должна подняться.
    f, avg, outs, _ = run("тихая команда 0.027 + шум",
                          speech(10.0, 900, 60), lambda a: a > 2.0)
    fails += f
    out_peak = peak_of(outs)
    print(f"{'  цель -3 дБFS':32s} выход пик {out_peak:.4f} (цель 0.70)  "
          f"{'OK' if out_peak > 0.3 else 'FAIL'}")
    fails += 0 if out_peak > 0.3 else 1

    # 4. Речь в целевом диапазоне: не выше MAX_GAIN.
    f, _, _, _ = run("команда 0.20 + шум", speech(8.0, 6500, 60),
                     lambda a: a <= MAX_GAIN + 1e-6)
    fails += f

    print("\n=== сценарии ===")
    run("команда 0.012 + шум", speech(10.0, 400, 60))
    run("команда 0.05 + шум", speech(10.0, 1600, 60))
    run("команда 0.20 + шум", speech(8.0, 6500, 60))
    run("громко 0.80", tone(5.0, 26000))
    run("команда без шума", speech(10.0, 400, 0), lambda a: a > 2.0)
    run("шум только", noisy(12.0, 0.0, 60))

    print("\n=== пауза после команды: усиление должно вернуться к 1 ===")
    n = Normalizer()
    for b in blocks(speech(6.0, 900, 60)):
        n.process(list(b))
    g_speech = n.gain
    for b in blocks(noisy(12.0, 0.0, 60)):
        n.process(list(b))
    print(f"во время команды {g_speech:.2f}, через 12 с тишины {n.gain:.2f} "
          f"(пол {n.floor:.5f})")

    print("\n=== переход тихое -> громкое ===")
    n = Normalizer()
    for b in blocks(speech(6.0, 400, 60)):
        n.process(list(b))
    before = n.gain
    for b in blocks(tone(0.3, 30000)):
        n.process(list(b))
    on_click = n.gain
    for b in blocks(speech(3.0, 400, 60)):
        n.process(list(b))
    print(f"до щелчка {before:.2f}, на щелчке {on_click:.2f}, потом {n.gain:.2f}")

    print(f"\n{'ВСЁ OK' if fails == 0 else f'ПРОВАЛОВ: {fails}'}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())