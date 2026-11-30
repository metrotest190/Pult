/**
 * @file ne_port.h
 * @brief Транспортный слой NeModbus для USART1 (связь с платой стенда).
 *
 * Слой отвечает за:
 *  - приём байт USART1 по прерываниям в ring buffer;
 *  - сборку пакетов и вызов обработчика команд;
 *  - отправку пакетов через очередь кадров (передатчик один);
 *  - восстановление после «залипшего» передатчика по таймауту;
 *  - глобальные HAL-колбэки для USART1 (NeModbus) и USART3 (TJC).
 */

#ifndef NE_PORT_H
#define NE_PORT_H

#include <stdint.h>
#include "stm32f1xx_hal.h"
#include "ne_protocol.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Обработчик принятого пакета. Вызывается из ne_port_poll(). */
typedef void (*ne_packet_handler_t)(const ne_packet_t *pkt);

/* Размер кольцевого буфера приёма USART1. */
#ifndef NE_PORT_RX_RING_SIZE
#define NE_PORT_RX_RING_SIZE   512u
#endif

/* Размер буфера отправки одного кадра (максимальный пакет + префикс). */
#ifndef NE_PORT_TX_BUF_SIZE
#define NE_PORT_TX_BUF_SIZE    (NE_MAX_DATA_LEN + NE_MIN_PACKET_SIZE + 2u)
#endif

/* Очередь передачи в байтах: пачка firstMsg() из 14 коротких запросов
   должна помещаться целиком, иначе часть запросов теряется. */
#ifndef NE_PORT_TX_QUEUE_SIZE
#define NE_PORT_TX_QUEUE_SIZE  768u
#endif

/* Если HAL_UART_TxCpltCallback не пришёл за это время, передатчик
   считается залипшим и перезапускается (кадр 199 байт — около 17 мс). */
#ifndef NE_PORT_TX_TIMEOUT_MS
#define NE_PORT_TX_TIMEOUT_MS  100u
#endif

/* Пауза внутри кадра дольше этого числа миллисекунд означает, что кадр
   недособран: накопительный буфер сбрасывается, запрос повторяют. */
#ifndef NE_PORT_RX_IDLE_TIMEOUT_MS
#define NE_PORT_RX_IDLE_TIMEOUT_MS    100u
#endif

/**
 * @brief Инициализировать транспорт.
 *
 * UART должен быть уже сконфигурирован CubeMX (USART1, 115200 8N1).
 * Включает приём по прерываниям.
 *
 * @param uart     указатель на huart1
 * @param handler  обработчик пакетов (может быть NULL)
 */
void ne_port_init(UART_HandleTypeDef *uart, ne_packet_handler_t handler);

/**
 * @brief Обработать принятые байты и разобрать пакеты.
 * Вызывать в главном цикле как можно чаще.
 */
void ne_port_poll(void);

/**
 * @brief Поставить пакет в очередь передачи.
 *
 * Перед кадром пишется префикс 0xFF 0xFF, как в эталоне.
 *
 * @param version   версия протокола в кадре; для ответа на запрос —
 *                  pkt->version (эталон отвечает версией запроса)
 * @return длина отправленного пакета (с префиксом) или отрицательный
 *         ne_status_t; NE_ERR_NO_SPACE — очередь полна.
 */
int ne_port_send(uint16_t version, ne_cmd_t cmd, const uint8_t *data,
                 uint16_t data_len);

/**
 * @brief Поставить в очередь сырые байты без кадра.
 *
 * Нужно для рукопожатия эталона: ровно два байта 0xFF 0xFF.
 */
int ne_port_send_raw(const uint8_t *data, uint16_t len);

/* ------------------------------------------------------------------ */
/*  Диагностика                                                        */
/* ------------------------------------------------------------------ */
uint32_t ne_port_rx_overflow_count(void);
uint32_t ne_port_crc_error_count(void);
uint32_t ne_port_rx_timeout_count(void);
uint32_t ne_port_frame_error_count(void);
uint32_t ne_port_tx_error_count(void);
uint32_t ne_port_tx_timeout_count(void);
uint32_t ne_port_tx_dropped_count(void);

/* Сколько кадров ещё ждёт в очереди передачи (без текущего). */
uint16_t ne_port_tx_pending(void);

/* ------------------------------------------------------------------ */
/*  ISR-хуки TJC (реализованы в Core/Src/tjc_usart_hmi.c)              */
/*  Объявлены здесь, чтобы HAL-колбэки жили в одном месте.            */
/* ------------------------------------------------------------------ */
void tjc_uart_rx_isr(uint8_t byte);
void tjc_uart_tx_complete_isr(void);
void tjc_uart_error_isr(void);

#ifdef __cplusplus
}
#endif

#endif /* NE_PORT_H */
