/**
 * @file ne_app.h
 * @brief Прикладной слой NeModbus: пульт — ведущий обмена, без HAL.
 *
 * Пульт повторяет DataExchangeThread эталона (pultwithgit):
 *   - 4 с после старта молчит (NE_APP_START_DELAY_MS);
 *   - пока связи нет — раз в 5 с отправляет ровно два байта 0xFF 0xFF;
 *   - связь включает телеметрия (TM_BOARD_STATUS / TM_SYNC_CHANNELS):
 *     сразу уходит пачка firstMsg() из 14 запросов, неотвеченные
 *     повторяются раз в 2 с;
 *   - 5 с без телеметрии — связь потеряна, очередь запросов чистится,
 *     рукопожатие уходит сразу и дальше снова раз в 5 с.
 *
 * Команды кнопок (движение, пуск/стоп, калибровка) ставятся в очередь и
 * отправляются только при связи: без неё ne_app_command() отказывает.
 *
 * Модуль не зависит от HAL (время передаётся снаружи в миллисекундах),
 * поэтому всё поведение покрыто нативными тестами в tests/test_ne_app.c.
 *
 * Кроме роли ведущего сохранён приём SET_* каналов L/F/D и ответы на
 * GET_*: так пульт остаётся совместим с ПК-стендом, который пишет каналы
 * напрямую (tools/ne_send.py, старый обмен).
 */

#ifndef NE_APP_H
#define NE_APP_H

#include <stdint.h>

#include "ne_protocol.h"

#ifdef __cplusplus
extern "C" {
#endif

/** Отправить кадр. @return длина отправленного пакета или ne_status_t. */
typedef int (*ne_app_send_fn)(uint16_t version, ne_cmd_t cmd,
                              const uint8_t *data, uint16_t data_len);

/** Отправить сырые байты без кадра: рукопожатие 0xFF 0xFF. */
typedef int (*ne_app_raw_fn)(const uint8_t *data, uint16_t len);

/* Тайминги эталона (DataExchangeThread). */
#ifndef NE_APP_START_DELAY_MS
#define NE_APP_START_DELAY_MS     4000u
#endif
#ifndef NE_APP_HANDSHAKE_MS
#define NE_APP_HANDSHAKE_MS       5000u
#endif
#ifndef NE_APP_REPEAT_MS
#define NE_APP_REPEAT_MS          2000u
#endif
#ifndef NE_APP_DISCONNECT_MS
#define NE_APP_DISCONNECT_MS      5000u
#endif
/* Traverse::REPEAT_MOVE: удержание координаты при ходе кнопкой. */
#ifndef NE_APP_JOG_TICK_MS
#define NE_APP_JOG_TICK_MS        90u
#endif

/* Очередь команд кнопок и повторов firstMsg(). */
#ifndef NE_APP_QUEUE_LEN
#define NE_APP_QUEUE_LEN          8u
#endif
#ifndef NE_APP_QUEUE_DATA
#define NE_APP_QUEUE_DATA         16u
#endif
#ifndef NE_APP_PENDING_COUNT
#define NE_APP_PENDING_COUNT      14u
#endif

/** Состояние пульта. */
typedef struct {
    /* Каналы экрана: из телеметрии TM_SYNC_CHANNELS (или SET_* от ПК). */
    float   pos;        /* L, перемещение  -> x0 */
    float   strain;     /* F, сила         -> x1 */
    float   deform;     /* D, деформация   -> x2 */
    double  time_s;     /* T, время        -> x3 */
    int16_t hw_cmd;     /* SET/GET_HW_CMD: быстрая команда ПК */

    /* Состояние платы из TM_BOARD_STATUS. */
    uint8_t  test_status;
    uint32_t work_mode;
    uint32_t current_mode;
    uint32_t board_id;

    uint8_t  linked;        /* 1 — телеметрия была не позже 5 с назад */
    uint8_t  started;       /* 1 — стартовое молчание уже отсчитано */
    int8_t   jog_dir;       /* -1/0/+1 — удержание хода штока */

    uint16_t pending_mask;  /* какие запросы firstMsg() ещё не отвечены */
    uint32_t now_ms;
    uint32_t started_at;
    uint32_t last_telemetry;
    uint32_t next_handshake;
    uint32_t next_batch;
    uint32_t next_jog_hold;

    uint8_t  q_head;
    uint8_t  q_count;
    struct {
        uint32_t cmd;
        uint8_t  len;
        uint8_t  data[NE_APP_QUEUE_DATA];
    } q[NE_APP_QUEUE_LEN];

    ne_app_send_fn send;    /* транспорт кадров; NULL — только приём */
    ne_app_raw_fn  raw;     /* транспорт сырых байт (0xFF 0xFF) */
} ne_app_state_t;

/** NaN и ±Inf заменяются на 0.0: экран и ответы не получают «не число». */
float ne_app_sanitise_float(float value);

/**
 * @brief Инициализировать состояние.
 *
 * @param send  отправка кадра (может быть NULL)
 * @param raw   отправка сырых байт для рукопожатия (может быть NULL)
 * @param now_ms текущее время, мс (HAL_GetTick в прошивке)
 */
void ne_app_init(ne_app_state_t *st, ne_app_send_fn send, ne_app_raw_fn raw,
                 uint32_t now_ms);

/**
 * @brief Шаг таймеров: рукопожатие, повторы firstMsg(), удержание хода.
 * Вызывать из главного цикла.
 */
void ne_app_tick(ne_app_state_t *st, uint32_t now_ms);

/** Обработать принятый кадр (телеметрия, ответы, SET/GET от ПК). */
void ne_app_on_packet(ne_app_state_t *st, const ne_packet_t *pkt);

/**
 * @brief Поставить команду в очередь.
 * @return 1 — принята, 0 — нет связи или очередь полна.
 */
int ne_app_command(ne_app_state_t *st, uint32_t cmd,
                   const uint8_t *data, uint16_t len);

/* --- команды кнопок (в обмен уходят только при связи) --------------- */

/** REMOTE_CONTROLLER_START_TEST. */
int ne_app_start_test(ne_app_state_t *st);
/** REMOTE_CONTROLLER_STOP_TEST. */
int ne_app_stop_test(ne_app_state_t *st);
/** STOP_PISTON. */
int ne_app_stop_piston(ne_app_state_t *st);
/** SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT, payload float. */
int ne_app_hold_position(ne_app_state_t *st, float pos);
/**
 * @brief Ход к координате: SET_CONST_DISPLACEMENT_MODE (координата, скорость).
 *
 * Отличие от ne_app_jog_start: вместо ±DBL_MAX уходит конечная координата,
 * как в Screen::sendConstDispPositionToHold эталона, — стенд едет к ней и
 * удерживает.
 *
 * @param pos    целевая координата, мм
 * @param speed  скорость, мм/с (> 0)
 * @return 1 — команда ушла, 0 — нет связи или неверная скорость
 */
int ne_app_move_to(ne_app_state_t *st, double pos, double speed);
/** Возврат к нулю: ход к координате 0.0 со скоростью speed. */
int ne_app_return_to_zero(ne_app_state_t *st, double speed);
/** POSITION_CALIBRATION. */
int ne_app_position_calibration(ne_app_state_t *st);
/** POSITION_CALIBRATION_RESET (вызывать с ne_app_position_calibration). */
int ne_app_position_calibration_reset(ne_app_state_t *st);
/** ADC_CALIBRATION. Обнуление силы F: замер нуля АЦП (Task::ADC_CALIBRATION). */
int ne_app_adc_calibration(ne_app_state_t *st);
/** ADC_CALIBRATION_RESET (вызывать с ne_app_adc_calibration). */
int ne_app_adc_calibration_reset(ne_app_state_t *st);
/** DEFORMATION_CALIBRATION. Обнуление деформации D. */
int ne_app_deformation_calibration(ne_app_state_t *st);
/** DEFORMATION_CALIBRATION_RESET (вызывать с ne_app_deformation_calibration). */
int ne_app_deformation_calibration_reset(ne_app_state_t *st);

/**
 * Знак хода штока — единое место на всю прошивку (аналог piston_direction
 * в эталоне; в окне имитатора — PISTON_DIRECTION в tools/pult_ui.py).
 *
 * +1 — ВВЕРХ уходит с +DBL_MAX, −1 — с −DBL_MAX. На стенде шток едет
 * обратно знаку координаты, поэтому здесь −1. Менять только этот флаг
 * (например, -DNE_APP_PISTON_DIRECTION=1 при сборке): кнопки передают лишь
 * логическое направление, +1 — вверх, −1 — вниз.
 */
#ifndef NE_APP_PISTON_DIRECTION
#define NE_APP_PISTON_DIRECTION (-1)
#endif

/**
 * @brief Начать ход штока кнопкой (как Traverse::moveUpSlow/moveDownSlow).
 *
 * Отправляет SET_CONST_DISPLACEMENT_MODE (±DBL_MAX с учётом
 * NE_APP_PISTON_DIRECTION, speed) и сразу удержание; дальше ne_app_tick()
 * повторяет удержание каждые 90 мс.
 *
 * @param dir    +1 — вверх, -1 — вниз (логическое направление)
 * @param speed  скорость, мм/с (уже делённая на speed_divisor)
 * @return 1 — команда ушла, 0 — нет связи
 */
int ne_app_jog_start(ne_app_state_t *st, int dir, double speed);

/** Отпускание кнопки хода: STOP_PISTON (если ход был). */
void ne_app_jog_stop(ne_app_state_t *st);

/** 1 — связь есть (телеметрия была не позже NE_APP_DISCONNECT_MS). */
int ne_app_is_linked(const ne_app_state_t *st);

#ifdef __cplusplus
}
#endif

#endif /* NE_APP_H */
