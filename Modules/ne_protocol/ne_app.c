/**
 * @file ne_app.c
 * @brief Прикладной слой NeModbus: команды пульта, без HAL.
 *
 * Обслуживаются только команды, которые есть в Commands.h эталона
 * (pultwithgit):
 *
 *     SET/GET_TEST_SIGNAL_POSITION_VALUE    (L, канал x0)
 *     SET/GET_TEST_SIGNAL_STRAIN_VALUE      (F, канал x1)
 *     SET/GET_TEST_SIGNAL_DEFORMATION_VALUE (D, канал x2)
 *     SET/GET_HW_CMD                        (быстрая команда)
 *
 * Формат данных: float — 4 байта IEEE 754 big-endian, HW cmd — 2 байта
 * int16 big-endian. Незнакомые коды и payload неверной длины игнорируются
 * молча: ACK/NACK в протоколе нет.
 */

#include "ne_app.h"

#include <math.h>

#define NE_APP_FLOAT_LEN   4u
#define NE_APP_I16_LEN     2u

float ne_app_sanitise_float(float value)
{
    return isfinite(value) ? value : 0.0f;
}

static int payload_float(const ne_packet_t *pkt, float *out)
{
    if ((pkt->data == NULL) || (pkt->data_len != NE_APP_FLOAT_LEN)) {
        return 0;
    }
    *out = ne_app_sanitise_float(ne_get_f32(pkt->data));
    return 1;
}

static int payload_i16(const ne_packet_t *pkt, int16_t *out)
{
    if ((pkt->data == NULL) || (pkt->data_len != NE_APP_I16_LEN)) {
        return 0;
    }
    *out = (int16_t)ne_get_u16(pkt->data);
    return 1;
}

static void reply_float(const ne_app_state_t *st, uint16_t version,
                        ne_cmd_t cmd, float value)
{
    uint8_t payload[NE_APP_FLOAT_LEN];

    if (st->send == NULL) {
        return;
    }
    ne_put_f32(payload, ne_app_sanitise_float(value));
    (void)st->send(version, cmd, payload, (uint16_t)sizeof(payload));
}

static void reply_i16(const ne_app_state_t *st, uint16_t version,
                      ne_cmd_t cmd, int16_t value)
{
    uint8_t payload[NE_APP_I16_LEN];

    if (st->send == NULL) {
        return;
    }
    ne_put_u16(payload, (uint16_t)value);
    (void)st->send(version, cmd, payload, (uint16_t)sizeof(payload));
}

void ne_app_init(ne_app_state_t *st, ne_app_send_fn send)
{
    if (st == NULL) {
        return;
    }
    st->pos = 0.0f;
    st->strain = 0.0f;
    st->deform = 0.0f;
    st->hw_cmd = 0;
    st->send = send;
}

void ne_app_on_packet(ne_app_state_t *st, const ne_packet_t *pkt)
{
    float value;
    int16_t hw_cmd;

    if ((st == NULL) || (pkt == NULL)) {
        return;
    }

    switch (pkt->cmd) {
    case NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE:
        if (payload_float(pkt, &value)) {
            st->pos = value;
        }
        break;

    case NE_CMD_SET_TEST_SIGNAL_STRAIN_VALUE:
        if (payload_float(pkt, &value)) {
            st->strain = value;
        }
        break;

    case NE_CMD_SET_TEST_SIGNAL_DEFORMATION_VALUE:
        if (payload_float(pkt, &value)) {
            st->deform = value;
        }
        break;

    case NE_CMD_SET_HW_CMD:
        if (payload_i16(pkt, &hw_cmd)) {
            st->hw_cmd = hw_cmd;
        }
        break;

    case NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE:
        reply_float(st, pkt->version, pkt->cmd, st->pos);
        break;

    case NE_CMD_GET_TEST_SIGNAL_STRAIN_VALUE:
        reply_float(st, pkt->version, pkt->cmd, st->strain);
        break;

    case NE_CMD_GET_TEST_SIGNAL_DEFORMATION_VALUE:
        reply_float(st, pkt->version, pkt->cmd, st->deform);
        break;

    case NE_CMD_GET_HW_CMD:
        reply_i16(st, pkt->version, pkt->cmd, st->hw_cmd);
        break;

    default:
        /* Остальные команды протокола пультом не обслуживаются. */
        break;
    }
}
