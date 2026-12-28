"""Измерить, как часто пульт шлёт TM_SYNC_CHANNELS и как меняется F.

Подключается к TCP-мосту ESP (порт 5000), N секунд разбирает кадры
ne_protocol и печатает интервалы между телеметрией и значения F.
Запуск: python -X utf8 -u measure_tm.py [секунды]
"""

import socket
import struct
import sys
import time
import zlib

HOST = "192.168.18.13"
PORT = 5000
TM_SYNC_CHANNELS = 0x0800FFFF
SIZES = {0x00: 4, 0x01: 8, 0x02: 8, 0x03: 4, 0x04: 2,
         0x06: 8, 0x07: 4, 0x08: 2}


def split_frames(buf):
    """Разделить буфер на кадры: [(cmd, data)], сколько байт израсходовано."""
    out = []
    i = 0
    while True:
        start = buf.find(b"\xa5\x5a", i)
        if start < 0 or len(buf) - start < 14:
            # остаток, начинающийся с неполного кадра, надо сохранить
            keep = start if (start >= 0 and len(buf) - start < 14) else len(buf)
            return out, keep
        ver = struct.unpack(">H", buf[start + 2:start + 4])[0]
        cmd = struct.unpack(">I", buf[start + 4:start + 8])[0]
        ln = struct.unpack(">H", buf[start + 8:start + 10])[0]
        if ver == 0 or ln > 185:
            i = start + 1
            continue
        total = 14 + ln
        if len(buf) - start < total:
            return out, start
        body = buf[start + 10:start + 10 + ln]
        crc = struct.unpack(">I", buf[start + 10 + ln:start + total])[0]
        if zlib.crc32(buf[start:start + 10 + ln]) & 0xFFFFFFFF == crc:
            out.append((cmd, body))
            i = start + total
        else:
            i = start + 1


def channels(data):
    """Разобрать payload TM_SYNC_CHANNELS -> {тип: float}."""
    out = {}
    if len(data) < 3:
        return out
    count = data[0]
    chan_len = struct.unpack(">H", data[1:3])[0]
    off = 3
    for _ in range(count):
        if off + 2 > len(data):
            break
        kind, fmt = data[off], data[off + 1]
        off += 2
        size = SIZES.get(fmt, 1)
        if off + size > len(data):
            break
        if fmt == 0x00:
            out[kind] = struct.unpack(">f", data[off:off + 4])[0]
        off += size * chan_len
    return out


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 5.0
    s = socket.create_connection((HOST, PORT), timeout=3)
    s.settimeout(0.2)
    buf = b""
    stamps = []
    values = []
    hist = {}
    end = time.time() + secs
    while time.time() < end:
        try:
            chunk = s.recv(8192)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
        got, used = split_frames(buf)
        buf = buf[used:]
        for cmd, data in got:
            hist[cmd] = hist.get(cmd, 0) + 1
            if cmd == TM_SYNC_CHANNELS:
                stamps.append(time.time())
                values.append(channels(data).get(0x02, float("nan")))
    s.close()

    span = (stamps[-1] - stamps[0]) if len(stamps) > 1 else 0
    print(f"телеметрия: {len(stamps)} кадров за {span:.2f} с -> "
          f"{len(stamps) / span if span else 0:.1f} Гц")
    if len(stamps) > 1:
        inter = sorted((b - a) * 1000 for a, b in zip(stamps, stamps[1:]))
        print(f"период: медиана {inter[len(inter) // 2]:.0f} мс, "
              f"мин {inter[0]:.0f}, макс {inter[-1]:.0f}")
    if values:
        print("F:", " ".join(f"{v:.3f}" for v in values[:50]))
    print("все команды:", {hex(k): v for k, v in sorted(hist.items(),
                                                      key=lambda kv: -kv[1])})


if __name__ == "__main__":
    main()
