#!/usr/bin/env bash
# Нативные тесты ядра NeModbus: ne_protocol.c не зависит от HAL.
#
# Компилятор: $CC, иначе gcc/cc/clang, иначе zig (python -m pip install ziglang).
#   ./tests/run_tests.sh
set -u

ROOT=$(cd "$(dirname "$0")/.." && pwd)
CC=${CC:-}

if [ -z "$CC" ]; then
  for candidate in gcc cc clang; do
    if command -v "$candidate" >/dev/null 2>&1; then
      CC=$candidate
      break
    fi
  done
fi

if [ -z "$CC" ] && python -m ziglang version >/dev/null 2>&1; then
  CC="python -m ziglang cc"
fi

if [ -z "$CC" ]; then
  echo "нет C-компилятора: поставьте gcc/clang или 'python -m pip install ziglang'" >&2
  exit 2
fi

BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT

echo "CC: $CC"

compile_and_run() {
  local name=$1
  shift
  # shellcheck disable=SC2086
  $CC -std=c99 -Wall -Wextra -O2 "$@" -o "$BUILD/$name" || exit 2
  "$BUILD/$name" || exit 1
}

# Ядро протокола: без HAL вообще.
compile_and_run test_ne_protocol \
  -I "$ROOT/Modules/ne_protocol" \
  "$ROOT/tests/test_ne_protocol.c" \
  "$ROOT/Modules/ne_protocol/ne_protocol.c"

# Прикладной слой: команды пульта без HAL (валидация payload, NaN, эхо).
compile_and_run test_ne_app \
  -I "$ROOT/Modules/ne_protocol" \
  "$ROOT/tests/test_ne_app.c" \
  "$ROOT/Modules/ne_protocol/ne_app.c" \
  "$ROOT/Modules/ne_protocol/ne_protocol.c"

# Транспорт: ne_port.c на заглушке HAL (тесты/stubs).
compile_and_run test_ne_port \
  -I "$ROOT/tests/stubs" -I "$ROOT/Modules/ne_protocol" \
  "$ROOT/tests/test_ne_port.c" \
  "$ROOT/tests/stubs/hal_stub.c" \
  "$ROOT/Modules/ne_protocol/ne_port.c" \
  "$ROOT/Modules/ne_protocol/ne_protocol.c"

# Инструмент отправки: повтор GET на поддельном COM-порте (нужен Python).
if command -v python >/dev/null 2>&1; then
  python -X utf8 "$ROOT/tests/test_ne_send.py" || exit 1
  # Имитатор пульта: поведение эталона без порта (tick/feed с ручным временем).
  python -X utf8 "$ROOT/tests/test_pult_sim.py" || exit 1
else
  echo "SKIP: test_ne_send.py, test_pult_sim.py — нет python" >&2
fi
