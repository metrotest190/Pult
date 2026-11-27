/**
 * @file test_ne_app.c
 * @brief Юнит-тесты прикладного слоя NeModbus (ne_app.c) без HAL.
 *
 * Проверяется контракт команд: SET пишет состояние только при верной длине
 * payload, NaN/Inf превращаются в 0.0, GET отвечает тем же кодом и версией
 * запроса, незнакомые коды молчат.
 *
 * Запуск: python tests/run_tests.sh (или ./tests/run_tests.sh)
 */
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

typedef struct {
    uint16_t version;
    ne_cmd_t cmd;
    uint16_t data_len;
    uint8_t  data[8];
} sent_t;

static sent_t sent[8];
static int sent_count;

static int record_send(uint16_t version, ne_cmd_t cmd, const uint8_t *data,
                       uint16_t data_len)
{
    if (sent_count >= (int)(sizeof(sent) / sizeof(sent[0]))) {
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

static ne_app_state_t st;

static void reset(void)
{
    sent_count = 0;
    memset(sent, 0, sizeof(sent));
    ne_app_init(&st, record_send);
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

/* ---------- тесты ---------- */

/* После init каналы нулевые, ответов нет. */
static void test_init(void)
{
    reset();
    CHECK(st.pos == 0.0f);
    CHECK(st.strain == 0.0f);
    CHECK(st.deform == 0.0f);
    CHECK_EQ(st.hw_cmd, 0);
    CHECK_EQ(sent_count, 0);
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
    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE,
         (const uint8_t *)"\x7F\xC0\x00\x00", 4u);   /* NaN */
    CHECK(st.pos == 0.0f);

    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_STRAIN_VALUE,
         (const uint8_t *)"\x7F\x80\x00\x00", 4u);   /* +Inf */
    CHECK(st.strain == 0.0f);

    feed(NE_PROTO_VERSION_1, NE_CMD_SET_TEST_SIGNAL_DEFORMATION_VALUE,
         (const uint8_t *)"\xFF\x80\x00\x00", 4u);   /* -Inf */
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
    ne_app_init(NULL, record_send);
    CHECK_EQ(sent_count, 0);

    st.send = NULL;
    ne_app_on_packet(&st, &pkt);        /* ответить некуда — просто молчание */
    CHECK_EQ(sent_count, 0);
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
    test_null_safety();

    if (failures != 0) {
        printf("\n%d из %d проверок провалено\n", failures, checks);
        return 1;
    }
    printf("OK: %d проверок\n", checks);
    return 0;
}
