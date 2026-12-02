/**
 * @file ne_app.c
 * @brief Прикладной слой NeModbus: пульт — ведущий обмена, без HAL.
 *
 * Реализует поведение DataExchangeThread эталона: стартовое молчание,
 * рукопожатие 0xFF 0xFF, пачку firstMsg(), повторы и разрыв связи по
 * телеметрии. Телеметрия разбирается здесь же, поэтому экран получает
 * живые каналы без участия main.c.
 *
 * Коды команд — только эталонные (ne_commands.h). Пакеты с незнакомым
 * кодом и неверной длиной payload игнорируются молча: ACK/NACK в
 * протоколе нет.
 */

#include "ne_app.h"

#include <float.h>
#include <math.h>
#include <string.h>

#define NE_APP_FLOAT_LEN   4u
#define NE_APP_I16_LEN     2u
#define NE_APP_DOUBLE_LEN  8u

/* ---------------------------------------------------------------- */
/*  firstMsg(): 14 запросов эталона — ровно в этом порядке.         */
/* ---------------------------------------------------------------- */
typedef struct {
    uint32_t cmd;
    uint8_t  len;
    uint8_t  data[4];
} ne_app_request_t;

static const ne_app_request_t first_msg[NE_APP_PENDING_COUNT] = {
    { 0x0100008Bu, 0u, {0} },                          /* GET_CONST_DISP_SET_SPEED */
    { 0x02200002u, 4u, {0x00, 0x00, 0x00, 0x07} },     /* GET_GLOBAL_VARIABLE(7) */
    { 0x01000025u, 0u, {0} },                          /* PROT_DISP_UPPER */
    { 0x01000026u, 0u, {0} },                          /* PROT_DISP_LOWER */
    { 0x01000027u, 0u, {0} },                          /* PROT_DISP_MODE */
    { 0x01000029u, 0u, {0} },                          /* PROT_STRAIN_UPPER */
    { 0x0100002Au, 0u, {0} },                          /* PROT_STRAIN_LOWER */
    { 0x0100002Bu, 0u, {0} },                          /* PROT_STRAIN_MODE */
    { 0x0100008Fu, 0u, {0} },                          /* PROT_DEFORM_UPPER */
    { 0x01000090u, 0u, {0} },                          /* PROT_DEFORM_LOWER */
    { 0x01000091u, 0u, {0} },                          /* PROT_DEFORM_MODE */
    { 0x04010000u, 0u, {0} },                          /* GET_FIRMWARE_NAME */
    { 0x04010001u, 0u, {0} },                          /* GET_FIRMWARE_VERSION */
    { 0x04010002u, 0u, {0} },                          /* GET_CONTROLLER_BOARD_TYPE */
};

#define NE_APP_PENDING_ALL  ((uint16_t)((1u << NE_APP_PENDING_COUNT) - 1u))

/* ---------------------------------------------------------------- */
/*  Вспомогательное                                                  */
/* ---------------------------------------------------------------- */

/* Дедлайн достигнут: разность беззнаковая, переполнение тика не мешает. */
static int time_reached(uint32_t now, uint32_t deadline)
{
    return (int32_t)(now - deadline) >= 0;
}

float ne_app_sanitise_float(float value)
{
    return isfinite(value) ? value : 0.0f;
}

static void raw_handshake(ne_app_state_t *st)
{
    static const uint8_t preamble[2] = { 0xFFu, 0xFFu };

    if (st->raw != NULL) {
        (void)st->raw(preamble, (uint16_t)sizeof(preamble));
    }
}

static int send_command(ne_app_state_t *st, uint32_t cmd,
                        const uint8_t *data, uint16_t len)
{
    if (st->send == NULL) {
        return NE_ERR_NO_SPACE;
    }
    return st->send(NE_PROTO_VERSION_CURRENT, (ne_cmd_t)cmd, data, len);
}

static int enqueue(ne_app_state_t *st, uint32_t cmd,
                   const uint8_t *data, uint16_t len)
{
    uint8_t slot;

    if (len > NE_APP_QUEUE_DATA) {
        return 0;
    }
    if (st->q_count >= NE_APP_QUEUE_LEN) {
        return 0;
    }
    slot = (uint8_t)((st->q_head + st->q_count) % NE_APP_QUEUE_LEN);
    st->q[slot].cmd = cmd;
    st->q[slot].len = (uint8_t)len;
    if ((data != NULL) && (len > 0u)) {
        memcpy(st->q[slot].data, data, len);
    }
    st->q_count++;
    return 1;
}

/* Отправить всё, что накопилось в очереди. */
static void flush_queue(ne_app_state_t *st)
{
    while (st->q_count > 0u) {
        const uint8_t slot = st->q_head;
        const uint8_t *data = st->q[slot].data;

        if (send_command(st, st->q[slot].cmd, data, st->q[slot].len) < 0) {
            /* Передатчик занят: запись остаётся в очереди до следующего шага. */
            return;
        }
        st->q_head = (uint8_t)((st->q_head + 1u) % NE_APP_QUEUE_LEN);
        st->q_count--;
    }
}

/* Ответ на запрос снимает его с повторов. */
static void ack_pending(ne_app_state_t *st, uint32_t cmd)
{
    for (uint8_t i = 0u; i < NE_APP_PENDING_COUNT; i++) {
        if (first_msg[i].cmd == cmd) {
            st->pending_mask &= (uint16_t)~(1u << i);
            return;
        }
    }
}

static void disconnect(ne_app_state_t *st)
{
    st->linked = 0u;
    st->pending_mask = 0u;
    st->q_count = 0u;
    st->q_head = 0u;
    st->jog_dir = 0;
    /* В эталоне таймер рукопожатия не сбрасывается на связи: после
       разрыва FF FF уходит сразу, дальше снова раз в 5 с. */
    st->next_handshake = st->now_ms;
}

/* ---------------------------------------------------------------- */
/*  Телеметрия                                                       */
/* ---------------------------------------------------------------- */

static uint16_t data_type_size(uint8_t type)
{
    switch (type) {
    case 0x00: return 4u;   /* float */
    case 0x01: return 8u;   /* double */
    case 0x02: return 8u;   /* uint64 */
    case 0x03: return 4u;   /* uint32 */
    case 0x04: return 2u;   /* uint16 */
    case 0x05: return 1u;   /* uint8 */
    case 0x06: return 8u;   /* int64 */
    case 0x07: return 4u;   /* int32 */
    case 0x08: return 2u;   /* int16 */
    case 0x09: return 1u;   /* int8 */
    default:   return 0u;
    }
}

static double read_channel_value(const uint8_t *p, uint8_t type)
{
    switch (type) {
    case 0x00: return (double)ne_get_f32(p);
    case 0x01: return ne_get_f64(p);
    case 0x02: return (double)ne_get_u64(p);
    case 0x03: return (double)ne_get_u32(p);
    case 0x04: return (double)ne_get_u16(p);
    case 0x05: return (double)p[0];
    case 0x06: return (double)(int64_t)ne_get_u64(p);
    case 0x07: return (double)(int32_t)ne_get_u32(p);
    case 0x08: return (double)(int16_t)ne_get_u16(p);
    case 0x09: return (double)(int8_t)p[0];
    default:   return 0.0;
    }
}

/* TM_SYNC_CHANNELS: u8 число каналов, u16 длина канала, затем на каждый
   канал u8 тип, u8 тип данных и значения. Пульт берёт первое значение. */
static void parse_sync_channels(ne_app_state_t *st, const uint8_t *d, uint16_t len)
{
    uint8_t count;
    uint16_t chan_len;
    uint16_t off = 3u;

    if ((d == NULL) || (len < 3u)) {
        return;
    }
    count = d[0];
    chan_len = ne_get_u16(d + 1u);
    if (chan_len == 0u) {
        chan_len = 1u;
    }

    for (uint8_t i = 0u; i < count; i++) {
        uint8_t chan_type;
        uint8_t data_type;
        uint16_t size;

        if ((uint16_t)(off + 2u) > len) {
            break;
        }
        chan_type = d[off];
        data_type = d[off + 1u];
        off = (uint16_t)(off + 2u);

        size = data_type_size(data_type);
        if (size == 0u) {
            break;
        }
        if ((uint16_t)(off + size) <= len) {
            const double value = read_channel_value(d + off, data_type);
            switch (chan_type) {
            case 0x01: st->pos = ne_app_sanitise_float((float)value); break;
            case 0x02: st->strain = ne_app_sanitise_float((float)value); break;
            case 0x03: st->deform = ne_app_sanitise_float((float)value); break;
            case 0xF0: st->time_s = isfinite(value) ? value : 0.0; break;
            default: break;
            }
        }
        off = (uint16_t)(off + (uint16_t)(size * chan_len));
    }
}

/* TM_BOARD_STATUS: serial u64, id u64, current_mode u32, test_status u8,
   затем work_mode u32 (кадр версии 0x0002 — 25 байт). */
static void parse_board_status(ne_app_state_t *st, const uint8_t *d, uint16_t len)
{
    if ((d == NULL) || (len < 21u)) {
        return;
    }
    st->board_id = (uint32_t)(ne_get_u64(d + 8u) & 0xFFFFFFFFu);
    st->current_mode = ne_get_u32(d + 16u);
    st->test_status = d[20];
    if (len >= 25u) {
        st->work_mode = ne_get_u32(d + 21u);
    }
}

static void on_telemetry(ne_app_state_t *st)
{
    st->last_telemetry = st->now_ms;
    if (!st->linked) {
        st->linked = 1u;
        st->pending_mask = NE_APP_PENDING_ALL;
        /* Пачка уходит сразу: к моменту связи send_time запросов эталона
           уже старше REPEAT_DELAY. */
        st->next_batch = st->now_ms;
    }
}

/* ---------------------------------------------------------------- */
/*  Публичный API                                                    */
/* ---------------------------------------------------------------- */

void ne_app_init(ne_app_state_t *st, ne_app_send_fn send, ne_app_raw_fn raw,
                 uint32_t now_ms)
{
    if (st == NULL) {
        return;
    }
    memset(st, 0, sizeof(*st));
    st->send = send;
    st->raw = raw;
    st->now_ms = now_ms;
}

void ne_app_tick(ne_app_state_t *st, uint32_t now_ms)
{
    if (st == NULL) {
        return;
    }
    st->now_ms = now_ms;

    if (!st->started) {
        st->started = 1u;
        st->started_at = now_ms;
        st->next_handshake = now_ms + NE_APP_START_DELAY_MS + NE_APP_HANDSHAKE_MS;
        return;
    }

    if ((uint32_t)(now_ms - st->started_at) < NE_APP_START_DELAY_MS) {
        return;
    }

    if (!st->linked) {
        if (time_reached(now_ms, st->next_handshake)) {
            st->next_handshake = now_ms + NE_APP_HANDSHAKE_MS;
            raw_handshake(st);
        }
        return;
    }

    /* Сторожевой таймаут связи: без телеметрии пульт не управляет стендом. */
    if ((uint32_t)(now_ms - st->last_telemetry) > NE_APP_DISCONNECT_MS) {
        disconnect(st);
        return;
    }

    flush_queue(st);

    if ((st->jog_dir != 0) && time_reached(now_ms, st->next_jog_hold)) {
        st->next_jog_hold = now_ms + NE_APP_JOG_TICK_MS;
        (void)send_command(st, NE_CMD_SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT,
                           NULL, 0u);
    }

    if ((st->pending_mask != 0u) && time_reached(now_ms, st->next_batch)) {
        st->next_batch = now_ms + NE_APP_REPEAT_MS;
        for (uint8_t i = 0u; i < NE_APP_PENDING_COUNT; i++) {
            if ((st->pending_mask & (uint16_t)(1u << i)) != 0u) {
                (void)send_command(st, first_msg[i].cmd, first_msg[i].data,
                                   first_msg[i].len);
            }
        }
    }
}

void ne_app_on_packet(ne_app_state_t *st, const ne_packet_t *pkt)
{
    float value;
    int16_t hw_cmd;

    if ((st == NULL) || (pkt == NULL)) {
        return;
    }

    if (pkt->cmd == NE_CMD_TM_SYNC_CHANNELS) {
        parse_sync_channels(st, pkt->data, pkt->data_len);
        on_telemetry(st);
        return;
    }
    if (pkt->cmd == NE_CMD_TM_BOARD_STATUS) {
        parse_board_status(st, pkt->data, pkt->data_len);
        on_telemetry(st);
        return;
    }

    /* Любой валидный кадр с кодом запроса — ответ: снимаем с повторов. */
    ack_pending(st, pkt->cmd);

    switch (pkt->cmd) {
    case NE_CMD_SET_TEST_SIGNAL_POSITION_VALUE:
        if ((pkt->data != NULL) && (pkt->data_len == NE_APP_FLOAT_LEN)) {
            st->pos = ne_app_sanitise_float(ne_get_f32(pkt->data));
        }
        break;

    case NE_CMD_SET_TEST_SIGNAL_STRAIN_VALUE:
        if ((pkt->data != NULL) && (pkt->data_len == NE_APP_FLOAT_LEN)) {
            st->strain = ne_app_sanitise_float(ne_get_f32(pkt->data));
        }
        break;

    case NE_CMD_SET_TEST_SIGNAL_DEFORMATION_VALUE:
        if ((pkt->data != NULL) && (pkt->data_len == NE_APP_FLOAT_LEN)) {
            st->deform = ne_app_sanitise_float(ne_get_f32(pkt->data));
        }
        break;

    case NE_CMD_SET_HW_CMD:
        if ((pkt->data != NULL) && (pkt->data_len == NE_APP_I16_LEN)) {
            st->hw_cmd = (int16_t)ne_get_u16(pkt->data);
        }
        break;

    case NE_CMD_GET_TEST_SIGNAL_POSITION_VALUE:
        value = st->pos;
        if (st->send != NULL) {
            uint8_t buf[NE_APP_FLOAT_LEN];
            ne_put_f32(buf, ne_app_sanitise_float(value));
            (void)st->send(pkt->version, pkt->cmd, buf, (uint16_t)sizeof(buf));
        }
        break;

    case NE_CMD_GET_TEST_SIGNAL_STRAIN_VALUE:
        value = st->strain;
        if (st->send != NULL) {
            uint8_t buf[NE_APP_FLOAT_LEN];
            ne_put_f32(buf, ne_app_sanitise_float(value));
            (void)st->send(pkt->version, pkt->cmd, buf, (uint16_t)sizeof(buf));
        }
        break;

    case NE_CMD_GET_TEST_SIGNAL_DEFORMATION_VALUE:
        value = st->deform;
        if (st->send != NULL) {
            uint8_t buf[NE_APP_FLOAT_LEN];
            ne_put_f32(buf, ne_app_sanitise_float(value));
            (void)st->send(pkt->version, pkt->cmd, buf, (uint16_t)sizeof(buf));
        }
        break;

    case NE_CMD_GET_HW_CMD:
        hw_cmd = st->hw_cmd;
        if (st->send != NULL) {
            uint8_t buf[NE_APP_I16_LEN];
            ne_put_u16(buf, (uint16_t)hw_cmd);
            (void)st->send(pkt->version, pkt->cmd, buf, (uint16_t)sizeof(buf));
        }
        break;

    default:
        /* Остальные команды пульт как ведомый не обслуживает. */
        break;
    }
}

int ne_app_command(ne_app_state_t *st, uint32_t cmd,
                   const uint8_t *data, uint16_t len)
{
    if ((st == NULL) || (st->send == NULL)) {
        return 0;
    }
    if (!st->linked) {
        return 0;
    }
    if (!enqueue(st, cmd, data, len)) {
        return 0;
    }
    flush_queue(st);
    return 1;
}

int ne_app_start_test(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_REMOTE_CONTROLLER_START_TEST, NULL, 0u);
}

int ne_app_stop_test(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_REMOTE_CONTROLLER_STOP_TEST, NULL, 0u);
}

int ne_app_stop_piston(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_STOP_PISTON, NULL, 0u);
}

int ne_app_hold_position(ne_app_state_t *st, float pos)
{
    uint8_t buf[NE_APP_FLOAT_LEN];

    ne_put_f32(buf, ne_app_sanitise_float(pos));
    return ne_app_command(st, NE_CMD_SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT,
                          buf, (uint16_t)sizeof(buf));
}

int ne_app_move_to(ne_app_state_t *st, double pos, double speed)
{
    uint8_t buf[NE_APP_DOUBLE_LEN * 2u];

    if ((st == NULL) || (speed <= 0.0)) {
        return 0;
    }
    /* Как Screen::sendConstDispPositionToHold эталона: конечная координата
       вместо ±DBL_MAX — стенд едет к ней с заданной скоростью. */
    ne_put_f64(buf, pos);
    ne_put_f64(buf + NE_APP_DOUBLE_LEN, speed);
    return ne_app_command(st, NE_CMD_SET_CONST_DISPLACEMENT_MODE, buf,
                          (uint16_t)sizeof(buf));
}

int ne_app_return_to_zero(ne_app_state_t *st, double speed)
{
    return ne_app_move_to(st, 0.0, speed);
}

int ne_app_position_calibration(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_POSITION_CALIBRATION, NULL, 0u);
}

int ne_app_position_calibration_reset(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_POSITION_CALIBRATION_RESET, NULL, 0u);
}

int ne_app_adc_calibration(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_ADC_CALIBRATION, NULL, 0u);
}

int ne_app_adc_calibration_reset(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_ADC_CALIBRATION_RESET, NULL, 0u);
}

int ne_app_deformation_calibration(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_DEFORMATION_CALIBRATION, NULL, 0u);
}

int ne_app_deformation_calibration_reset(ne_app_state_t *st)
{
    return ne_app_command(st, NE_CMD_DEFORMATION_CALIBRATION_RESET, NULL, 0u);
}

int ne_app_jog_start(ne_app_state_t *st, int dir, double speed)
{
    uint8_t buf[NE_APP_DOUBLE_LEN * 2u];

    if ((st == NULL) || (speed <= 0.0)) {
        return 0;
    }
    if (!st->linked) {
        return 0;
    }
    /* Как Traverse::moveUpSlow/moveDownSlow: координата — ±DBL_MAX;
       знак станка (piston_direction эталона) — в NE_APP_PISTON_DIRECTION. */
    ne_put_f64(buf, ((dir > 0) ? DBL_MAX : -DBL_MAX) * NE_APP_PISTON_DIRECTION);
    ne_put_f64(buf + NE_APP_DOUBLE_LEN, speed);
    if (!ne_app_command(st, NE_CMD_SET_CONST_DISPLACEMENT_MODE, buf,
                        (uint16_t)sizeof(buf))) {
        return 0;
    }
    st->jog_dir = (int8_t)((dir > 0) ? 1 : -1);
    st->next_jog_hold = st->now_ms + NE_APP_JOG_TICK_MS;
    (void)send_command(st, NE_CMD_SET_CONST_DISP_POSITION_TO_HOLD_WITH_ACCEPT,
                       NULL, 0u);
    return 1;
}

void ne_app_jog_stop(ne_app_state_t *st)
{
    if ((st == NULL) || (st->jog_dir == 0)) {
        return;
    }
    st->jog_dir = 0;
    (void)ne_app_stop_piston(st);
}

int ne_app_is_linked(const ne_app_state_t *st)
{
    return (st != NULL) ? (int)st->linked : 0;
}
