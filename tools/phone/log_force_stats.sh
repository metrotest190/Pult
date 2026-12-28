#!/system/bin/sh
# Опрос /stats ESP в тесном цикле: время (uptime телефона, с) и поля силы.
# ESP иногда сбрасывает HTTP-запрос (занят WebSocket), поэтому каждый замер
# повторяется до 5 раз, пока не придёт ответ. Каждый запрос ограничен timeout.
# Использование: sh log_force_stats.sh 180
DUR=${1:-120}
END=$(( $(cut -d. -f1 /proc/uptime) + DUR ))
while [ "$(cut -d. -f1 /proc/uptime)" -lt "$END" ]; do
  T=$(cut -d' ' -f1 /proc/uptime)
  R=""
  K=0
  while [ $K -lt 5 ]; do
    K=$((K + 1))
    R=$( { printf 'GET /stats HTTP/1.0\r\nHost: x\r\nConnection: close\r\n\r\n'; sleep 0.02; } | timeout 2 nc -w 2 192.168.18.13 80 | tr -d '\r' )
    printf '%s\n' "$R" | grep -q '^runs ' && break
    R=""
  done
  echo "$T $K $(printf '%s\n' "$R" | awk '$1=="runs"{r=$2} $1=="stops"{s=$2} $1=="dir"{d=$2} $1=="impact"{i=$2} $1=="impact_armed"{a=$2} $1=="L"{l=$2} $1=="F"{f=$2} $1=="peak_N"{p=$2} END{print r, s, d, i, a, l, f, p}')"
done
