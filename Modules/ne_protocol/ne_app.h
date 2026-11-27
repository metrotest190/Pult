/**
 * @file ne_app.h
 * @brief Прикладной слой NeModbus: обработка команд пульта, без HAL.
 *
 * Здесь живёт то, что делается с пакетом после разбора: запись каналов
 * L/F/D, быстрая команда и ответы на GET-команды. Модуль не зависит от HAL
 * и работает на ПК, поэтому контракт команд (валидация длины payload,
 * замена NaN/Inf на 0.0, эхо кода и версии) покрыт юнит-тестами.
 *
 * Отправку ответа даёт транспорт через колбэк: в прошивке — ne_port_send(),
 * в тестах — записывающий колбэк.
 */

#ifndef NE_APP_H
#define NE_APP_H

#include <stdint.h>

#include "ne_protocol.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief Отправить ответ.
 *
 * @param version   версия протокола из кадра запроса (ответ — эхом)
 * @param cmd       код команды (GET_* отвечает тем же кодом)
 * @param data      payload ответа
 * @param data_len  длина payload
 * @return длина отправленного пакета или отрицательный ne_status_t
 */
typedef int (*ne_app_send_fn)(uint16_t version, ne_cmd_t cmd,
                              const uint8_t *data, uint16_t data_len);

/** Состояние каналов пульта (обновляется из главного цикла). */
typedef struct {
    float   pos;        /* SET/GET_TEST_SIGNAL_POSITION_VALUE   -> канал x0 */
    float   strain;     /* SET/GET_TEST_SIGNAL_STRAIN_VALUE     -> канал x1 */
    float   deform;     /* SET/GET_TEST_SIGNAL_DEFORMATION_VALUE -> канал x2 */
    int16_t hw_cmd;     /* SET/GET_HW_CMD: 0 — отпущено, иначе код кнопки */
    ne_app_send_fn send; /* транспорт ответов; NULL — только приём */
} ne_app_state_t;

/** NaN и ±Inf заменяются на 0.0: экран и ответы не получают «не число». */
float ne_app_sanitise_float(float value);

/** Сбросить состояние в нули и назначить транспорт ответов. */
void ne_app_init(ne_app_state_t *st, ne_app_send_fn send);

/**
 * @brief Обработать принятый пакет.
 *
 * SET_* с неверной длиной payload игнорируются целиком, GET_* отвечают
 * текущим значением тем же кодом и версией запроса; незнакомые коды
 * молчат.
 */
void ne_app_on_packet(ne_app_state_t *st, const ne_packet_t *pkt);

#ifdef __cplusplus
}
#endif

#endif /* NE_APP_H */
