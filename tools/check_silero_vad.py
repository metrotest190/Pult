"""Проверка Silero VAD из assets на синтетических сигналах.

Запуск: python tools/check_silero_vad.py (нужен onnxruntime).
Повторяет логику SileroVad.kt: окно 512 отсчётов + контекст 64, состояние
2x1x128, sr=16000. Проверяет, что модель и порог SpeechGate (0.25) дают:
шум и тишина не проходят, тихая команда после усиления проходит, после
речи вероятность возвращается вниз и хвост 512 мс закрывает фразу.
"""
import math
import os
import random
import sys

try:
    import numpy as np
    import onnxruntime as ort
except ImportError as e:
    print(f"нужен onnxruntime и numpy: {e}")
    raise SystemExit(2)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = os.path.join(ROOT, "android", "PultVoice", "app", "src", "main", "assets", "silero_vad.onnx")
SR = 16000
FRAME = 512
CONTEXT = 64
STATE = 128
THRESHOLD = 0.25
HANGOVER_FRAMES = 16


class Vad:
    def __init__(self):
        self.sess = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
        self.state = np.zeros((2, 1, STATE), dtype=np.float32)
        self.context = np.zeros(CONTEXT, dtype=np.float32)
        self.sr = np.array([SR], dtype=np.int64)

    def probability(self, frame):
        inp = np.concatenate([self.context, np.asarray(frame, dtype=np.float32) / 32768.0])
        out, self.state = self.sess.run(
            None, {"input": inp.reshape(1, CONTEXT + FRAME).astype(np.float32),
                   "state": self.state, "sr": self.sr})
        self.context = inp[FRAME:].copy()
        return float(out[0][0])


def gate(samples):
    """Порт SpeechGate: возвращает (число кадров в Vosk, конец речи был)."""
    vad = Vad()
    speaking = False
    hangover = 0
    fed = 0
    ended = False
    for i in range(0, len(samples) - FRAME + 1, FRAME):
        p = vad.probability(samples[i:i + FRAME])
        if not speaking:
            if p >= THRESHOLD:
                speaking = True
                hangover = HANGOVER_FRAMES
                fed += 1
        else:
            fed += 1
            if p >= THRESHOLD:
                hangover = HANGOVER_FRAMES
            else:
                hangover -= 1
            if hangover <= 0:
                speaking = False
                ended = True
    return fed, ended


def tone(seconds, amp, freq=220.0):
    return np.array([
        int(max(-32768, min(32767, round(32768 * amp * math.sin(2 * math.pi * freq * i / SR)))))
        for i in range(int(seconds * SR))], dtype=np.int16)


def noise(seconds, sigma=0.008):
    random.seed(7)
    return np.array([
        int(max(-32768, min(32767, round(32768 * random.gauss(0, sigma)))))
        for _ in range(int(seconds * SR))], dtype=np.int16)


def boosted(x, gain):
    return np.clip(x.astype(np.float32) * gain, -32768, 32767).astype(np.int16)


def check(name, ok, detail):
    print(f"{name:38s} {detail}  {'OK' if ok else 'FAIL'}")
    return 0 if ok else 1


def main():
    fails = 0
    silence = noise(3.0)
    quiet = boosted(tone(0.4, 0.03), 8.0)          # тихая команда после нормализации
    speech_like = np.concatenate([          # «команда»: слоги 200 мс через паузы 120 мс
        (boosted(tone(0.2, 0.10 + 0.05 * (k % 2)), 3.0) if k % 2 == 0 else boosted(noise(0.12), 1.0))
        for k in range(1)])

    vad = Vad()
    ps = [vad.probability(silence[i:i + FRAME]) for i in range(0, len(silence) - FRAME + 1, FRAME)]
    fails += check("тишина/шум: максимум вероятности", max(ps) < THRESHOLD,
                   f"max {max(ps):.3f} < {THRESHOLD}")

    vad = Vad()
    pq = [vad.probability(quiet[i:i + FRAME]) for i in range(0, len(quiet) - FRAME + 1, FRAME)]
    fails += check("тихая команда x8: есть речь", max(pq) >= THRESHOLD,
                   f"max {max(pq):.3f} >= {THRESHOLD}")

    vad = Vad()
    pl = [vad.probability(speech_like[i:i + FRAME]) for i in range(0, len(speech_like) - FRAME + 1, FRAME)]
    fails += check("громкая речь: есть речь", max(pl) >= THRESHOLD,
                   f"max {max(pl):.3f} >= {THRESHOLD}")

    fed, ended = gate(silence)
    fails += check("ворота: шум не проходит", fed == 0 and not ended, f"кадров {fed}")

    fed, ended = gate(boosted(tone(0.4, 0.03), 8.0))
    fails += check("ворота: тихая команда проходит", fed > 0, f"кадров {fed}")

    # Команда, потом 1,5 с тишины: в Vosk уходит речь + хвост, затем конец.
    mix = np.concatenate([boosted(tone(0.4, 0.06), 5.0), silence])
    fed, ended = gate(mix)
    fails += check("ворота: конец речи и сброс", ended and fed < len(mix) // FRAME,
                   f"кадров {fed} из {len(mix) // FRAME}, сброс {ended}")

    print(f"\n{'ВСЁ OK' if fails == 0 else f'ПРОВАЛОВ: {fails}'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
