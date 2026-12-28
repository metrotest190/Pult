#!/system/bin/sh
# Лог всех кадров телеметрии ESP по WebSocket в CSV.
#
# Запуск на телефоне (adb shell или терминал с доступом к /data/local/tmp):
#   sh /data/local/tmp/ws_telemetry.sh [IP] [СЕКУНД] [CSV]
# По умолчанию: IP 192.168.18.13, 30 с, /sdcard/ws_telemetry.csv
#
# ESP держит только одного WS-клиента: новый вытесняет старого, а приложение
# «Пульт: голос» переподключается само и через 1–2 с вытеснит лог обратно.
# Поэтому на время записи скрипт останавливает приложение (am force-stop;
# работает из adb shell). После записи откройте приложение заново.
#
# CSV: seq,t_s,L_mm,F_N,D_pct,mode,raw
#   seq   — номер кадра телеметрии (ws seq, растёт на 1; разрыв = пропуск)
#   t_s   — время телефона в момент прихода кадра (/proc/uptime), с
#   raw   — исходная строка live L F D mode seq=N
# Итог (кадров, диапазон seq, пропуски) печатается в stderr.
#
# ESP закрывает WS после 30 с без входящих данных, поэтому клиент шлёт
# пустой ping (opcode 0x9) каждые 8 с.
#
# Кадры читаются из сокета поштучно (dd), без od/awk: они буферизуют вывод
# и ставят пачкам кадров одно и то же время.

HOST="${1:-192.168.18.13}"
DUR="${2:-30}"
OUT="${3:-/sdcard/ws_telemetry.csv}"
PORT=81
PING_EVERY=8

am force-stop ru.pult.voice >/dev/null 2>&1

DIR=$(mktemp -d /data/local/tmp/wslog.XXXXXX 2>/dev/null) || DIR="/data/local/tmp/wslog.$$"
mkdir -p "$DIR" 2>/dev/null || { echo "нет доступа к $DIR" >&2; exit 1; }

# Писатель в nc: рукопожатие, потом пустой ping каждые PING_EVERY с.
{
  printf 'GET /ws HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n' "$HOST"
  i=0
  while [ $((i + PING_EVERY)) -lt "$DUR" ]; do
    sleep "$PING_EVERY"
    printf '\211\200\000\000\000\000'
    i=$((i + PING_EVERY))
  done
  rem=$((DUR - i))
  [ "$rem" -gt 0 ] && sleep "$rem"
} | nc "$HOST" "$PORT" | {
  printf 'seq,t_s,L_mm,F_N,D_pct,mode,raw\n' > "$OUT"
  count=0; first=0; last=0; lost=0

  # 1. Пропустить HTTP-ответ на рукопожатие. Ключ в запросе постоянный,
  #    поэтому ответ ESP всегда 129 байт (оканчивается на \r\n\r\n).
  dd bs=1 count=129 of="$DIR/b" 2>/dev/null
  tailhex=$(tail -c 4 "$DIR/b" 2>/dev/null | od -An -tx1 | tr -d ' \n')
  if [ "$tailhex" != "0d0a0d0a" ]; then
    echo "ответ на рукопожатие не 129 байт (хвост $tailhex) — разбор может сбиться" >&2
  fi

  # 2. Читать кадры WebSocket, пока сокет не закрыт.
  while :; do
    dd bs=1 count=2 of="$DIR/h" 2>/dev/null
    set -- $(od -An -tu1 "$DIR/h" 2>/dev/null)
    [ -n "$1" ] && [ -n "$2" ] || break
    op=$(( $1 % 16 ))
    masked=$(( $2 / 128 ))
    len=$(( $2 % 128 ))

    if [ "$len" -eq 126 ]; then
      dd bs=1 count=2 of="$DIR/e" 2>/dev/null
      set -- $(od -An -tu1 "$DIR/e" 2>/dev/null)
      [ -n "$1" ] && [ -n "$2" ] || break
      len=$(( $1 * 256 + $2 ))
    elif [ "$len" -eq 127 ]; then
      echo "кадр длиннее 65535 байт — не поддерживается" >&2
      break
    fi

    total=$len
    [ "$masked" -ne 0 ] && total=$((len + 4))
    if [ "$total" -gt 0 ]; then
      dd bs=1 count="$total" of="$DIR/p" 2>/dev/null
    fi

    [ "$op" -eq 8 ] && break

    if [ "$op" -eq 1 ] && [ "$masked" -eq 0 ] && [ "$len" -gt 0 ]; then
      read up rest < /proc/uptime
      tag=""; L=""; F=""; D=""; mode=""; seqw=""
      read tag L F D mode seqw < "$DIR/p"
      if [ "$tag" = "live" ] && [ -n "$seqw" ]; then
        seq=${seqw#seq=}
        case "$seq" in
          ''|*[!0-9]*) seq="" ;;
        esac
        if [ -n "$seq" ]; then
          printf '%s,%s,%s,%s,%s,%s,live %s %s %s %s %s\n' \
            "$seq" "$up" "$L" "$F" "$D" "$mode" "$L" "$F" "$D" "$mode" "$seqw" >> "$OUT"
          if [ "$count" -eq 0 ]; then
            first=$seq
          elif [ "$seq" -ne $((last + 1)) ]; then
            gap=$((seq - last - 1))
            lost=$((lost + gap))
            printf 'пропуск: seq %d -> %d (%d кадр.)\n' "$last" "$seq" "$gap" >&2
          fi
          last=$seq
          count=$((count + 1))
        fi
      fi
    fi
  done

  printf 'итог: кадров %d, seq %d..%d, пропусков %d\n' "$count" "$first" "$last" "$lost" >&2
}

rm -rf "$DIR"
