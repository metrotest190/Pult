/**
 * @file test_ne_app.c
 * @brief Юнит-тесты прикладного слоя NeModbus (ne_app.c) без HAL.
 *
 * Проверяется и роль ведомого (SET/GET от ПК: валидация длины payload,
 * NaN/Inf, эхо версии), и роль ведущего — то, что перенесено из
 * DataExchangeThread эталона: стартовое молчание, рукопожатие 0xFF 0xFF,
 * пачка firstMsg(), повторы, разрыв по телеметрии, команды кнопок и ход
 * штока с удержанием каждые 90 мс.
 *
 * Запуск: bash tests/run_tests.sh
 */
#include <float.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "ne_app.h"
#include "ne_protocol.h"

static int failures;
static int checks;

#define CHECK(cond)                                                       \
    do {                                                                  \
        checks++;                                                         \
        if (!(cond)) {                                                    \
            failures++;                                                   \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);        \
        }                                                                 \
    } while (0)

#define CHECK_EQ(a, b)                                                    \
    do {                                                                  \
        checks++;                                                         \
        if ((a) != (b)) {                                                 \
            failures++;                                                   \
            printf("FAIL %s:%d: %s == %s (%ld != %ld)\n", __FILE__,       \
                   __LINE__, #a, #b, (long)(a), (long)(b));               \
        }                                                                 \
    } while (0)

/* ---------- записывающий транспорт вместо ne_port_send ---------- */

#define SENT_MAX 48

typedef struct {
    uint16_t version;
    ne_cmd_t cmd;
    uint16_t data_len;
    uint8_t  data[24];
} sent_t;

static sent_t sent[SENT_MAX];
static int sent_count;

static int raw_count;
static uint8_t raw_last[4];
static uint16_t raw_last_len;

static int record_send(uint16_t version, ne_cmd_t cmd, const uint8_t *data,
                       uint16_t data_len)
{
    if (sent_count >= SENT_MAX) {
        return NE_ERR_NO_SPACE;
    }
    sent[sent_count].version = version;
    sent[sent_count].cmd = cmd;
    sent[sent_count].data_len = data_len;
    memset(sent[sent_count].data, 0, sizeof(sent[sent_count].data));
    if ((data != NULL) && (data_len <= sizeof(sent[sent_count].data))) {
        memcpy(sent[sent_count].data, data, data_len);
    }
    sent_count++;
    return (int)data_len;
}

static int record_raw(const uint8_t *data, uint16_t len)
{
    raw_count++;
    raw_last_len = (len <= sizeof(raw_last)) ? len : (uint16_t)sizeof(raw_last);
    memcpy(raw_last, data, raw_last_len);
    return (int)len;
}

static ne_app_state_t st;

static void reset_at(uint32_t now_ms)
{
    sent_count = 0;
    memset(sent, 0, sizeof(sent));
    raw_count = 0;
    raw_last_len = 0;
    memset(raw_last, 0, sizeof(raw_last));
    ne_app_init(&st, record_send, record_raw, now_ms);
}

static void reset(void)
{
    reset_at(0u);
}

/* Подать пакет так, как его отдаёт ne_parse_packet(). */
static void feed(uint16_t version, ne_cmd_t cmd, const uint8_t *data,
                 uint16_t data_len)
{
    ne_packet_t pkt;

    pkt.version = version;
    pkt.cmd = cmd;
    pkt.data_len = data_len;
    pkt.data = data;
    ne_app_on_packet(&st, &pkt);
}

static void feed_f32(uint16_t version, ne_cmd_t cmd, float value)
{
    uint8_t buf[4];

    ne_put_f32(buf, value);
    feed(version, cmd, buf, 4u);
}

static void feed_i16(uint16_t version, ne_cmd_t cmd, int16_t value)
{
    uint8_t buf[2];

    ne_put_u16(buf, (uint16_t)value);
    feed(version, cmd, buf, 2u);
}

/* float из битового шаблона: NaN/Inf без деления на ноль в тесте. */
static float f32_bits(uint32_t bits)
{
    uint8_t buf[4];

    ne_put_u32(buf, bits);
    return ne_get_f32(buf);
}

static float sent_float(int index)
{
    return ne_get_f32(sent[index].data);
}

/* ---------- телеметрия ---------- */

/* TM_SYNC_CHANNELS: 4 канала (L, F, D float32 и T uint64). */
static void feed_channels(float pos, float strain, float deform, double time_s)
{
    uint8_t buf[64];
    uint16_t off = 0u;
    const uint8_t channels = 4u;

    buf[off++] = channels;
    ne_put_u16(buf + off, 1u);
    off = (uint16_t)(off + 2u);

    buf[off++] = 0x01u; buf[off++] = 0x00u;
    ne_put_f32(buf + off, pos);  off = (uint16_t)(off + 4u);

    buf[off++] = 0x02u; buf[off++] = 0x00u;
    ne_put_f32(buf + off, strain); off = (uint16_t)(off + 4u);

    buf[off++] = 0x03u; buf[off++] = 0x00u;
    ne_put_f32(buf + off, deform); off = (uint16_t)(off + 4u);

    buf[off++] = 0xF0u; buf[off++] = 0x02u;
    ne_put_u64(buf + off, (uint64_t)time_s); off = (uint16_t)(off + 8u);

    feed(NE_PROTO_VERSION_CURRENT, (ne_cmd_t)0x0800FFFFu, buf, off);
}

/* TM_BOARD_STATUS: serial u64, id u64, mode u32, test_status u8, work_mode u32. */
static void feed_board(uint32_t board_id, uint32_t mode, uint8_t test_status,
                       uint32_t work_mode)
{
    uint8_t buf[25];

    ne_put_u64(buf + 0u, 0x1122334455667788ull);
    ne_put_u64(buf + 8u, board_id);
    ne_put_u32(buf + 16u, mode);
    buf[20] = test_status;
    ne_put_u32(buf + 21u, work_mode);

    feed(NE_PROTO_VERSION_CURRENT, (ne_cmd_t)0x08000000u, buf, (uint16_t)sizeof(buf));
}

/* Связь установлена: 4 с стартового молчания, затем телеметрия и пачка
   firstMsg(). После вызова в sent[] лежит эта пачка из 14 запросов. */
static void connect_at(uint32_t now_ms, float pos)
{
    sent_count = 0;
    raw_count = 0;
    ne_app_tick(&st, now_ms - NE_APP_START_DELAY_MS);   /* старт */
    ne_app_tick(&st, now_ms);                           /* молчание отсчитано */
    feed_channels(pos, 0.0f, 0.0f, 0.0);
    ne_app_tick(&st, now_ms);                           /* пачка ушла */
}

/* ---------- тесты ведомого (SET/GET) ---------- */

/* После init каналы нулевые, ответов нет. */
static void test_init(void)
{
    reset();
    CHECK(st.pos == 0.0f);
    CHECK(st.strain == 0.0f);
    CHECK(st.deform == 0.0f);
    CHECK_EQ(st.hw_cmd, 0);
    CHECK_EQ(st.linked, 0);
    CHECK_EQ(st.jog_dir, 0);
    CHECK_EQ(sent_count, 0);
    CHECK_EQ(raw_count, 0);
}

/* SET меняет только свой канал, остальные не трогает. */
static void test_set_channels(void)
{
    reset();
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, 12.5f);
    CHECK(st.pos == 12.5f);
    CHECK(st.strain == 0.0f);
    CHECK(st.deform == 0.0f);

    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_STRAIN_VALUE, -3.25f);
    CHECK(st.strain == -3.25f);

    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_DEFORMATION_VALUE, 0.75f);
    CHECK(st.deform == 0.75f);
    CHECK(st.pos == 12.5f);

    CHECK_EQ(sent_count, 0);          /* SET не отвечает */
}

/* GET отвечает тем же кодом, версией запроса и текущим значением. */
static void test_get_echo(void)
{
    reset();
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, 12.45f);
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_STRAIN_VALUE, -1.5f);
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_DEFORMATION_VALUE, 0.125f);

    sent_count = 0;
    feed(NE_PROTO_VERSION_1, NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE, NULL, 0u);
    CHECK_EQ(sent_count, 1);
    CHECK_EQ(sent[0].cmd, NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE);
    CHECK_EQ(sent[0].version, NE_PROTO_VERSION_1);
    CHECK_EQ(sent[0].data_len, 4u);
    CHECK(sent_float(0) == 12.45f);

    feed(NE_PROTO_VERSION_1, NE_CMD_GET_TEST_SIGNAL_STRAIN_VALUE, NULL, 0u);
    CHECK_EQ(sent[1].cmd, NE_CMD_GET_TEST_SIGNAL_STRAIN_VALUE);
    CHECK(sent_float(1) == -1.5f);

    feed(NE_PROTO_VERSION_1, NE_CMD_GET_TEST_SIGNAL_DEFORMATION_VALUE, NULL, 0u);
    CHECK_EQ(sent[2].cmd, NE_CMD_GET_TEST_SIGNAL_DEFORMATION_VALUE);
    CHECK(sent_float(2) == 0.125f);

    CHECK_EQ(sent_count, 3);
}

/* Версия ответа — версия запроса, обе поддерживаемые равноправны. */
static void test_get_version_echo(void)
{
    reset();
    feed_f32(NE_PROTO_VERSION_1_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, 5.0f);

    feed(NE_PROTO_VERSION_1_1, NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE, NULL, 0u);
    CHECK_EQ(sent[0].version, NE_PROTO_VERSION_1_1);

    feed(NE_PROTO_VERSION_1, NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE, NULL, 0u);
    CHECK_EQ(sent[1].version, NE_PROTO_VERSION_1);
    CHECK(sent_float(1) == 5.0f);
}

/* Неверная длина payload: SET отбрасывается целиком, старое значение цело. */
static void test_bad_payload_length(void)
{
    const uint8_t three[4] = {0x40, 0x48, 0x00, 0x00};  /* 3.125 в 3 байтах */
    const uint8_t five[5] = {0x40, 0x48, 0x00, 0x00, 0x00};
    const uint8_t one[2] = {0x00, 0x00};

    reset();
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, 7.0f);

    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, three, 3u);
    CHECK(st.pos == 7.0f);
    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, five, 5u);
    CHECK(st.pos == 7.0f);
    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, NULL, 4u);
    CHECK(st.pos == 7.0f);
    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, three, 0u);
    CHECK(st.pos == 7.0f);

    /* int16-команда: 1 и 4 байта — мимо. */
    feed_i16(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, -5);
    CHECK_EQ(st.hw_cmd, -5);
    feed(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, one, 1u);
    CHECK_EQ(st.hw_cmd, -5);
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, 3.0f);
    CHECK_EQ(st.hw_cmd, -5);

    CHECK_EQ(sent_count, 0);
}

/* NaN и ±Inf превращаются в 0.0 ещё на входе. */
static void test_sanitise(void)
{
    reset();

    CHECK(ne_app_sanitise_float(f32_bits(0x7FC00000u)) == 0.0f);   /* NaN */
    CHECK(ne_app_sanitise_float(f32_bits(0x7F800000u)) == 0.0f);   /* +Inf */
    CHECK(ne_app_sanitise_float(f32_bits(0xFF800000u)) == 0.0f);   /* -Inf */
    CHECK(ne_app_sanitise_float(2.5f) == 2.5f);

    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, 4.0f);
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE,
             f32_bits(0x7FC00000u));
    CHECK(st.pos == 0.0f);

    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_STRAIN_VALUE,
             f32_bits(0x7F800000u));
    CHECK(st.strain == 0.0f);

    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_DEFORMATION_VALUE,
             f32_bits(0xFF800000u));
    CHECK(st.deform == 0.0f);

    /* И в ответе GET тоже 0.0, а не «не число». */
    feed(NE_PROTO_VERSION_1, NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE, NULL, 0u);
    CHECK_EQ(sent_count, 1);
    CHECK(sent_float(0) == 0.0f);
}

/* Незнакомый код: ни ответа, ни изменения состояния. */
static void test_unknown_command_silent(void)
{
    reset();
    feed_f32(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE, 1.5f);
    sent_count = 0;

    feed(NE_PROTO_VERSION_1, NE_CMD_GET_MODE, NULL, 0u);
    feed(NE_PROTO_VERSION_1, NE_CMD_SET_MACHINE_PARAMS,
         (const uint8_t *)"\x00\x00\x00\x00", 4u);

    CHECK_EQ(sent_count, 0);
    CHECK(st.pos == 1.5f);
}

/* Быстрая команда: int16 со знаком, GET отвечает тем же кодом. */
static void test_hw_cmd(void)
{
    reset();
    feed_i16(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, 5);
    CHECK_EQ(st.hw_cmd, 5);

    feed_i16(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, -5);
    CHECK_EQ(st.hw_cmd, -5);

    feed_i16(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, 0);
    CHECK_EQ(st.hw_cmd, 0);

    sent_count = 0;
    feed_i16(NE_PROTO_VERSION_1, NE_CMD_SET_HW_CMD, -5);
    feed(NE_PROTO_VERSION_1, NE_CMD_GET_HW_CMD, NULL, 0u);
    CHECK_EQ(sent_count, 1);
    CHECK_EQ(sent[0].cmd, NE_CMD_GET_HW_CMD);
    CHECK_EQ(sent[0].data_len, 2u);
    CHECK_EQ(ne_get_u16(sent[0].data), 0xFFFBu);
}

/* ---------- тесты ведущего ---------- */

/* 4 с молчания, потом FF FF раз в 5 с — ровно два байта, без кадра. */
static void test_start_delay_and_handshake(void)
{
    reset();

    ne_app_tick(&st, 1000u);            /* старт: таймер 4 с + 5 с */
    ne_app_tick(&st, 4999u);            /* 3.999 с — ещё молчим */
    CHECK_EQ(raw_count, 0);
    CHECK_EQ(sent_count, 0);

    ne_app_tick(&st, 9999u);            /* 4 с прошло, до FF FF не дошло */
    CHECK_EQ(raw_count, 0);
    ne_app_tick(&st, 10000u);           /* 4 с + 5 с — рукопожатие */
    CHECK_EQ(raw_count, 1);
    CHECK_EQ(raw_last_len, 2u);
    CHECK_EQ(raw_last[0], 0xFFu);
    CHECK_EQ(raw_last[1], 0xFFu);

    ne_app_tick(&st, 14999u);
    CHECK_EQ(raw_count, 1);
    ne_app_tick(&st, 15000u);
    CHECK_EQ(raw_count, 2);
}

/* Телеметрия включает связь и сразу отправляет пачку firstMsg(). */
static void test_first_msg_batch_on_telemetry(void)
{
    reset();

    connect_at(5000u, 1.0f);
    CHECK_EQ(st.linked, 1);
    CHECK(st.pos == 1.0f);
    CHECK_EQ(sent_count, 14);
    CHECK_EQ(sent[0].cmd, (ne_cmd_t)0x0100008Bu);
    CHECK_EQ(sent[1].cmd, (ne_cmd_t)0x02200002u);
    CHECK_EQ(sent[1].data_len, 4u);
    CHECK_EQ(sent[2].cmd, (ne_cmd_t)0x01000025u);
    CHECK_EQ(sent[13].cmd, (ne_cmd_t)0x04010002u);
    CHECK_EQ(raw_count, 0);             /* со связью рукопожатий нет */
}

/* Неотвеченные запросы повторяются раз в 2 с, ответ снимает с повторов. */
static void test_repeat_and_ack(void)
{
    reset();
    connect_at(5000u, 0.0f);
    ne_app_tick(&st, 5000u);

    sent_count = 0;
    ne_app_tick(&st, 6999u);
    CHECK_EQ(sent_count, 0);
    ne_app_tick(&st, 7000u);
    CHECK_EQ(sent_count, 14);

    /* Ответ на запрос скорости — он больше не повторяется. */
    feed_f32(NE_PROTO_VERSION_CURRENT, (ne_cmd_t)0x0100008Bu, 30.0f);
    sent_count = 0;
    ne_app_tick(&st, 9000u);
    CHECK_EQ(sent_count, 13);
    CHECK_EQ(sent[0].cmd, (ne_cmd_t)0x02200002u);
}

/* 5 с без телеметрии: связь рвётся, очередь команд чистится, FF FF сразу. */
static void test_disconnect(void)
{
    reset();
    connect_at(5000u, 2.0f);
    ne_app_tick(&st, 5000u);
    CHECK_EQ(ne_app_start_test(&st), 1);

    raw_count = 0;
    sent_count = 0;
    ne_app_tick(&st, 10000u);           /* ровно 5 с — ещё связь */
    CHECK_EQ(st.linked, 1);

    ne_app_tick(&st, 10001u);           /* больше 5 с — разрыв */
    CHECK_EQ(st.linked, 0);
    CHECK_EQ(raw_count, 0);             /* сам разрыв кадров не шлёт */
    CHECK_EQ(st.pending_mask, 0);
    CHECK_EQ(st.q_count, 0);

    ne_app_tick(&st, 10020u);           /* рукопожатие уходит сразу после разрыва */
    CHECK_EQ(raw_count, 1);
    CHECK_EQ(raw_last[0], 0xFFu);

    /* Без связи команда не отправляется. */
    CHECK_EQ(ne_app_start_test(&st), 0);
}

/* Телеметрия разбирается в каналы экрана и в состояние платы. */
static void test_telemetry_parsing(void)
{
    reset();
    connect_at(5000u, 12.5f);
    feed_channels(12.5f, -3.5f, 0.25f, 42.0);
    CHECK(st.pos == 12.5f);
    CHECK(st.strain == -3.5f);
    CHECK(st.deform == 0.25f);
    CHECK(st.time_s == 42.0);

    feed_board(0xAABBCCDDu, 1u, 0x02u, 1u);
    CHECK_EQ(st.board_id, 0xAABBCCDDu);
    CHECK_EQ(st.current_mode, 1u);
    CHECK_EQ(st.test_status, 2u);
    CHECK_EQ(st.work_mode, 1u);
}

/* Без связи ни одна команда кнопки не уходит в обмен. */
static void test_command_requires_link(void)
{
    reset();
    CHECK_EQ(ne_app_start_test(&st), 0);
    CHECK_EQ(ne_app_stop_test(&st), 0);
    CHECK_EQ(ne_app_stop_piston(&st), 0);
    CHECK_EQ(ne_app_return_to_zero(&st, 15.0), 0);
    CHECK_EQ(ne_app_position_calibration(&st), 0);
    CHECK_EQ(ne_app_position_calibration_reset(&st), 0);
    CHECK_EQ(ne_app_adc_calibration(&st), 0);
    CHECK_EQ(ne_app_adc_calibration_reset(&st), 0);
    CHECK_EQ(ne_app_deformation_calibration(&st), 0);
    CHECK_EQ(ne_app_deformation_calibration_reset(&st), 0);
    CHECK_EQ(ne_app_jog_start(&st, 1, 15.0), 0);
    ne_app_jog_stop(&st);
    CHECK_EQ(sent_count, 0);
}

/* Пуск, стоп и калибровка — эталонные коды без payload. */
static void test_button_commands(void)
{
    reset();
    connect_at(5000u, 0.0f);
    sent_count = 0;

    CHECK_EQ(ne_app_start_test(&st), 1);
    CHECK_EQ(sent[0].cmd, NE_CMD_REMOTE_CONTROLLER_START_TEST);
    CHECK_EQ(sent[0].data_len, 0u);

    CHECK_EQ(ne_app_stop_test(&st), 1);
    CHECK_EQ(sent[1].cmd, NE_CMD_REMOTE_CONTROLLER_STOP_TEST);

    CHECK_EQ(ne_app_stop_piston(&st), 1);
    CHECK_EQ(sent[2].cmd, NE_CMD_STOP_PISTON);

    CHECK_EQ(ne_app_position_calibration_reset(&st), 1);
    CHECK_EQ(sent[3].cmd, NE_CMD_POSITION_CALIBRATION_RESET);

    CHECK_EQ(ne_app_position_calibration(&st), 1);
    CHECK_EQ(sent[4].cmd, NE_CMD_POSITION_CALIBRATION);

    /* Обнуление F (АЦП) и D (деформация) — те же пары RESET/CALIBRATION. */
    CHECK_EQ(ne_app_adc_calibration_reset(&st), 1);
    CHECK_EQ(sent[5].cmd, NE_CMD_ADC_CALIBRATION_RESET);
    CHECK_EQ(sent[5].data_len, 0u);

    CHECK_EQ(ne_app_adc_calibration(&st), 1);
    CHECK_EQ(sent[6].cmd, NE_CMD_ADC_CALIBRATION);
    CHECK_EQ(sent[6].data_len, 0u);

    CHECK_EQ(ne_app_deformation_calibration_reset(&st), 1);
    CHECK_EQ(sent[7].cmd, NE_CMD_DEFORMATION_CALIBRATION_RESET);

    CHECK_EQ(ne_app_deformation_calibration(&st), 1);
    CHECK_EQ(sent[8].cmd, NE_CMD_DEFORMATION_CALIBRATION);

    CHECK_EQ(sent_count, 9);
}

/* Возврат к 0 — ход к координате 0.0: SET_CONST_DISPLACEMENT_MODE (цель, скорость). */
static void test_return_to_zero(void)
{
    reset();
    connect_at(5000u, 0.0f);
    sent_count = 0;

    CHECK_EQ(ne_app_return_to_zero(&st, 0.0), 0);
    CHECK_EQ(sent_count, 0);

    CHECK_EQ(ne_app_return_to_zero(&st, 15.0), 1);
    CHECK_EQ(sent[0].cmd, NE_CMD_SET_CONST_DISPLACEMENT_MODE);
    CHECK_EQ(sent[0].data_len, 16u);
    CHECK(ne_get_f64(sent[0].data) == 0.0);
    CHECK(ne_get_f64(sent[0].data + 8) == 15.0);

    CHECK_EQ(ne_app_hold_position(&st, 12.25f), 1);
    CHECK(sent_float(1) == 12.25f);
}

/* Ход кнопкой: ±DBL_MAX и скорость, затем удержание каждые 90 мс. */
static void test_jog(void)
{
    reset();
    connect_at(5000u, 0.0f);
    sent_count = 0;
    CHECK_EQ(st.jog_dir, 0);

    CHECK_EQ(ne_app_jog_start(&st, +1, 15.0), 1);
    CHECK_EQ(st.jog_dir, 1);
    CHECK_EQ(sent_count, 2);                 /* режим + удержание сразу */
    CHECK_EQ(sent[0].cmd, NE_CMD_SET_CONST_DISPLACEMENT_MODE);
    CHECK_EQ(sent[0].data_len, 16u);
    CHECK(ne_get_f64(sent[0].data) == DBL_MAX * NE_APP_PISTON_DIRECTION);
    CHECK(ne_get_f64(sent[0].data + 8) == 15.0);
    CHECK_EQ(sent[1].cmd, NE_CMD_SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT);
    CHECK_EQ(sent[1].data_len, 0u);

    /* Тикер удержания срабатывает раз в 90 мс, не чаще. */
    sent_count = 0;
    ne_app_tick(&st, 5089u);
    CHECK_EQ(sent_count, 0);
    ne_app_tick(&st, 5090u);
    CHECK_EQ(sent_count, 1);
    CHECK_EQ(sent[0].cmd, NE_CMD_SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT);
    ne_app_tick(&st, 5180u);
    CHECK_EQ(sent_count, 2);

    /* Отпускание — STOP_PISTON и снятие тикера. */
    sent_count = 0;
    ne_app_jog_stop(&st);
    CHECK_EQ(st.jog_dir, 0);
    CHECK_EQ(sent_count, 1);
    CHECK_EQ(sent[0].cmd, NE_CMD_STOP_PISTON);

    ne_app_tick(&st, 5181u);
    ne_app_tick(&st, 5300u);
    CHECK_EQ(sent_count, 1);                 /* удержаний больше нет */

    ne_app_jog_stop(&st);                    /* повторный стоп молчит */
    CHECK_EQ(sent_count, 1);
}

/* Вниз — обратный знак DBL_MAX, направление меняется на ходу.
   Знак станка — NE_APP_PISTON_DIRECTION, поэтому ждём DBL_MAX * флаг. */
static void test_jog_direction(void)
{
    reset();
    connect_at(5000u, 0.0f);

    sent_count = 0;
    CHECK_EQ(ne_app_jog_start(&st, -1, 15.0), 1);
    CHECK(ne_get_f64(sent[0].data) == -DBL_MAX * NE_APP_PISTON_DIRECTION);
    CHECK_EQ(st.jog_dir, -1);

    sent_count = 0;
    CHECK_EQ(ne_app_jog_start(&st, +1, 7.5), 1);
    CHECK(ne_get_f64(sent[0].data) == DBL_MAX * NE_APP_PISTON_DIRECTION);
    CHECK(ne_get_f64(sent[0].data + 8) == 7.5);
    CHECK_EQ(st.jog_dir, 1);
}

/* Порча канала: NaN/Inf из телеметрии не попадают на экран. */
static void test_telemetry_sanitise(void)
{
    reset();
    connect_at(5000u, 0.0f);

    feed_channels(f32_bits(0x7FC00000u), f32_bits(0x7F800000u), 1.0f, 0.0);
    CHECK(st.pos == 0.0f);
    CHECK(st.strain == 0.0f);
    CHECK(st.deform == 1.0f);
}

/* Короткие и пустые кадры телеметрии не роняют разбор. */
static void test_telemetry_short(void)
{
    reset();
    feed(NE_PROTO_VERSION_CURRENT, (ne_cmd_t)0x0800FFFFu, NULL, 0u);
    feed(NE_PROTO_VERSION_CURRENT, (ne_cmd_t)0x08000000u, (const uint8_t *)"\x01", 1u);
    feed_channels(5.0f, 0.0f, 0.0f, 0.0);
    CHECK(st.pos == 5.0f);
}

/* Без транспорта и без состояния обработчик не падает. */
static void test_null_safety(void)
{
    ne_packet_t pkt;

    reset();
    pkt.version = NE_PROTO_VERSION_1;
    pkt.cmd = NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE;
    pkt.data_len = 0u;
    pkt.data = NULL;

    ne_app_on_packet(NULL, &pkt);
    ne_app_on_packet(&st, NULL);
    ne_app_init(NULL, record_send, record_raw, 0u);
    ne_app_tick(NULL, 100u);
    CHECK_EQ(ne_app_start_test(NULL), 0);
    CHECK_EQ(ne_app_is_linked(NULL), 0);
    CHECK_EQ(sent_count, 0);

    st.send = NULL;
    st.raw = NULL;
    ne_app_on_packet(&st, &pkt);        /* ответить некуда — просто молчание */
    CHECK_EQ(sent_count, 0);
    ne_app_tick(&st, 20000u);           /* рукопожатие без транспорта */
}

int main(void)
{
    test_init();
    test_set_channels();
    test_get_echo();
    test_get_version_echo();
    test_bad_payload_length();
    test_sanitise();
    test_unknown_command_silent();
    test_hw_cmd();

    test_start_delay_and_handshake();
    test_first_msg_batch_on_telemetry();
    test_repeat_and_ack();
    test_disconnect();
    test_telemetry_parsing();
    test_telemetry_sanitise();
    test_telemetry_short();
    test_command_requires_link();
    test_button_commands();
    test_return_to_zero();
    test_jog();
    test_jog_direction();
    test_null_safety();

    if (failures != 0) {
        printf("\n%d из %d проверок провалено\n", failures, checks);
        return 1;
    }
    printf("OK: %d проверок\n", checks);
    return 0;
}
