/**
 * @file ne_port.c
 * @brief Транспортный слой NeModbus для USART1.
 *
 * Приём — по байту в ring buffer, сборка кадров — в ne_port_poll().
 * Передача — через очередь кадров: главный цикл может заказать пачку
 * запросов (firstMsg) и несколько команд кнопок подряд, а передатчик
 * один. Если HAL не прислал TxCplt за NE_PORT_TX_TIMEOUT_MS, передатчик
 * считается залипшим: передача прерывается и очередь продолжается,
 * иначе один сбой UART навсегда лишал пульт ответов.
 *
 * HAL-колбэки для USART1 (NeModbus) и USART3 (TJC) живут здесь,
 * чтобы избежать дублирования.
 */

#include "main.h"
#include "stm32f1xx_hal.h"
#include "tjc_usart_hmi.h"
#include "ne_port.h"
#include <string.h>

/* ================================================================== */
/*  Ring buffer приёма USART1                                          */
/* ================================================================== */
typedef struct {
    uint16_t Head;
    uint16_t Tail;
    uint16_t Length;
    uint8_t  Data[NE_PORT_RX_RING_SIZE];
} NeRing_t;

static NeRing_t rx_ring;
static uint8_t rx_buf_1;

static volatile uint32_t rx_overflow_count;
static volatile uint32_t tx_error_count;
static volatile uint32_t tx_timeout_count;
static volatile uint32_t tx_dropped_count;
static volatile uint32_t crc_error_count;
static volatile uint32_t frame_error_count;
static volatile uint32_t rx_timeout_count;
static uint32_t last_rx_tick;

/* Критическая секция: вложенная, по PRIMASK */
static volatile uint32_t lock_cnt;
static uint32_t saved_primask;

static uint32_t ne_irq_save(void)
{
    const uint32_t p = __get_PRIMASK();
    __disable_irq();
    return p;
}

static void ne_irq_restore(uint32_t p)
{
    __set_PRIMASK(p);
}

void EnterCriticalSection(void)
{
    const uint32_t p = __get_PRIMASK();
    __disable_irq();
    if (lock_cnt++ == 0U) {
        saved_primask = p;
    }
}

void ExitCriticalSection(void)
{
    if (lock_cnt == 0U) {
        Error_Handler();
    }
    lock_cnt--;
    if (lock_cnt == 0U) {
        __set_PRIMASK(saved_primask);
    }
}

static void ring_reset(void)
{
    const uint32_t p = ne_irq_save();
    rx_ring.Head = 0U;
    rx_ring.Tail = 0U;
    rx_ring.Length = 0U;
    ne_irq_restore(p);
}

static void ring_push(uint8_t b)
{
    const uint32_t p = ne_irq_save();
    if (rx_ring.Length < NE_PORT_RX_RING_SIZE) {
        rx_ring.Data[rx_ring.Tail] = b;
        rx_ring.Tail = (uint16_t)((rx_ring.Tail + 1U) % NE_PORT_RX_RING_SIZE);
        rx_ring.Length++;
    } else {
        rx_overflow_count++;
    }
    ne_irq_restore(p);
}

static uint16_t ring_len(void)
{
    const uint32_t p = ne_irq_save();
    uint16_t l = rx_ring.Length;
    ne_irq_restore(p);
    return l;
}

static uint8_t ring_pop(void)
{
    const uint32_t p = ne_irq_save();
    uint8_t b = 0U;
    if (rx_ring.Length > 0U) {
        b = rx_ring.Data[rx_ring.Head];
        rx_ring.Head = (uint16_t)((rx_ring.Head + 1U) % NE_PORT_RX_RING_SIZE);
        rx_ring.Length--;
    }
    ne_irq_restore(p);
    return b;
}

/* ================================================================== */
/*  Очередь передачи                                                   */
/* ================================================================== */
static UART_HandleTypeDef *ne_uart;
static ne_packet_handler_t pkt_handler;

/* Кадр лежит в очереди записью [len_lo][len_hi][data...]; в работающий
   передатчик он копируется в tx_scratch, поэтому запись может
   разворачиваться через конец кольца. */
static uint8_t  tx_queue[NE_PORT_TX_QUEUE_SIZE];
static uint16_t tx_head;
static uint16_t tx_used;

static uint8_t  tx_scratch[NE_PORT_TX_BUF_SIZE];
static volatile uint8_t  tx_busy;
static uint32_t tx_started_tick;

/* Префикс кадра: эталон (DataExchangeThread::SendExt) пишет 0xFF 0xFF
   перед каждым пакетом — повторяем, чтобы линия вела себя так же. */
#define NE_PORT_TX_PREAMBLE_LEN  2u

/* Сборка кадра перед постановкой в очередь (не пересекается с TX). */
static uint8_t  tx_frame[NE_PORT_TX_BUF_SIZE];

/* Накопительный буфер приёма (не пересекается с TX).
   Пакет приходит по одному байту и может не собраться за один вызов
   ne_port_poll(); неразобранный остаток живёт здесь до следующего вызова. */
static uint8_t  rx_acc[NE_PORT_RX_RING_SIZE];
static uint16_t rx_acc_len;

/* Запустить передачу следующего кадра. Вызывать с запрещёнными IRQ. */
static void tx_kick_locked(void)
{
    uint16_t len;
    uint16_t i;

    if (tx_busy || (tx_used < 2U) || (ne_uart == NULL)) {
        return;
    }

    len = (uint16_t)tx_queue[tx_head];
    tx_head = (uint16_t)((tx_head + 1U) % NE_PORT_TX_QUEUE_SIZE);
    len |= (uint16_t)((uint16_t)tx_queue[tx_head] << 8);
    tx_head = (uint16_t)((tx_head + 1U) % NE_PORT_TX_QUEUE_SIZE);
    tx_used = (uint16_t)(tx_used - 2U);

    if ((len == 0U) || (len > NE_PORT_TX_BUF_SIZE) || (len > tx_used)) {
        /* Битая запись: очередь восстановить нельзя, чистим её. */
        tx_head = 0U;
        tx_used = 0U;
        tx_error_count++;
        return;
    }

    for (i = 0U; i < len; i++) {
        tx_scratch[i] = tx_queue[tx_head];
        tx_head = (uint16_t)((tx_head + 1U) % NE_PORT_TX_QUEUE_SIZE);
    }
    tx_used = (uint16_t)(tx_used - len);

    tx_busy = 1U;
    tx_started_tick = HAL_GetTick();
    if (HAL_UART_Transmit_IT(ne_uart, tx_scratch, len) != HAL_OK) {
        tx_busy = 0U;
        tx_error_count++;
    }
}

static int tx_push(const uint8_t *data, uint16_t len)
{
    uint32_t p;
    uint16_t tail;
    uint16_t i;

    if ((data == NULL) || (len == 0U) || (len > NE_PORT_TX_BUF_SIZE)) {
        return NE_ERR_TOO_BIG;
    }

    p = ne_irq_save();
    if ((uint32_t)tx_used + 2U + len > NE_PORT_TX_QUEUE_SIZE) {
        tx_dropped_count++;
        ne_irq_restore(p);
        return NE_ERR_NO_SPACE;
    }

    tail = (uint16_t)((tx_head + tx_used) % NE_PORT_TX_QUEUE_SIZE);
    tx_queue[tail] = (uint8_t)(len & 0xFFu);
    tail = (uint16_t)((tail + 1U) % NE_PORT_TX_QUEUE_SIZE);
    tx_queue[tail] = (uint8_t)(len >> 8);
    tail = (uint16_t)((tail + 1U) % NE_PORT_TX_QUEUE_SIZE);
    for (i = 0U; i < len; i++) {
        tx_queue[tail] = data[i];
        tail = (uint16_t)((tail + 1U) % NE_PORT_TX_QUEUE_SIZE);
    }
    tx_used = (uint16_t)(tx_used + 2U + len);

    tx_kick_locked();
    ne_irq_restore(p);
    return (int)len;
}

void ne_port_init(UART_HandleTypeDef *u, ne_packet_handler_t h)
{
    ne_uart = u;
    pkt_handler = h;

    ring_reset();
    rx_acc_len = 0U;

    tx_head = 0U;
    tx_used = 0U;
    tx_busy = 0U;
    tx_started_tick = HAL_GetTick();

    rx_overflow_count = 0U;
    tx_error_count = 0U;
    tx_timeout_count = 0U;
    tx_dropped_count = 0U;
    crc_error_count = 0U;
    frame_error_count = 0U;
    rx_timeout_count = 0U;
    last_rx_tick = HAL_GetTick();

    /* Запуск приёма по 1 байту */
    if (HAL_UART_Receive_IT(ne_uart, &rx_buf_1, 1U) != HAL_OK) {
        Error_Handler();
    }
}

static void rx_acc_fill_from_ring(void)
{
    const uint16_t before = rx_acc_len;

    while (rx_acc_len < NE_PORT_RX_RING_SIZE) {
        if (ring_len() == 0U) {
            break;
        }
        rx_acc[rx_acc_len++] = ring_pop();
    }

    if (rx_acc_len != before) {
        last_rx_tick = HAL_GetTick();
    }
}

static void rx_acc_drop(uint16_t count)
{
    if (count >= rx_acc_len) {
        rx_acc_len = 0U;
        return;
    }
    memmove(rx_acc, rx_acc + count, (size_t)(rx_acc_len - count));
    rx_acc_len = (uint16_t)(rx_acc_len - count);
}

void ne_port_poll(void)
{
    /* Сторожевой таймаут передатчика: TxCplt не пришёл — перезапуск. */
    if (tx_busy &&
        ((uint32_t)(HAL_GetTick() - tx_started_tick) >= NE_PORT_TX_TIMEOUT_MS)) {
        const uint32_t p = ne_irq_save();
        (void)HAL_UART_AbortTransmit(ne_uart);
        tx_busy = 0U;
        tx_timeout_count++;
        tx_kick_locked();
        ne_irq_restore(p);
    }

    if ((rx_acc_len == 0U) && (ring_len() == 0U)) {
        return;
    }

    /* Огрызок без продолжения: кадр, у которого заголовок обещает много
       данных, а пришла только часть, иначе блокировал бы разбор всего,
       что придёт следом. Непроверенное кольцо означает не простой,
       а задержку разбора — такие байты заберут ниже. ПК повторит запрос.
       Разность беззнаковая, поэтому переполнение HAL_GetTick не мешает. */
    if ((rx_acc_len > 0U) && (ring_len() == 0U) &&
        ((uint32_t)(HAL_GetTick() - last_rx_tick) >= NE_PORT_RX_IDLE_TIMEOUT_MS)) {
        rx_acc_len = 0U;
        rx_timeout_count++;
    }

    /* Если буфер полон, а пакет ещё не разобран, лишние байты остаются
       в ring buffer и заберутся следующим вызовом после rx_acc_drop(). */
    rx_acc_fill_from_ring();

    uint16_t pos = 0U;

    while (pos < rx_acc_len) {
        ne_packet_t pkt;
        size_t consumed = 0U;
        const int status = ne_parse_packet(rx_acc + pos,
                                           (size_t)(rx_acc_len - pos),
                                           &pkt, &consumed);

        if (status == NE_OK) {
            /* Версию ответа выбирает прикладной слой: он передаёт её в
               ne_port_send() из pkt->version (эхо запроса). */
            if (pkt_handler != NULL) {
                pkt_handler(&pkt);
            }
            pos = (uint16_t)(pos + (uint16_t)consumed);
        } else if (status == NE_ERR_INCOMPLETE) {
            /* Пакет ещё не принят целиком: остаток сохраняется в rx_acc
               до следующего вызова. */
            break;
        } else {
            if (status == NE_ERR_CRC) {
                crc_error_count++;
            }
            if ((status == NE_ERR_VERSION) || (status == NE_ERR_TOO_BIG)) {
                frame_error_count++;
            }
            /* Мусор или битый пакет: искать следующее стартовое слово. */
            const int off = ne_find_start(rx_acc + pos + 1U,
                                          (size_t)(rx_acc_len - pos - 1U));
            if (off >= 0) {
                pos = (uint16_t)(pos + 1U + (uint16_t)off);
            } else {
                /* Стартового слова больше нет. Последний байт может быть
                   первой половиной 0xA55A — его оставляем. */
                const uint16_t keep =
                    (rx_acc[rx_acc_len - 1U] == 0xA5U) ? 1U : 0U;
                pos = (uint16_t)(rx_acc_len - keep);
                break;
            }
        }
    }

    if (pos > 0U) {
        rx_acc_drop(pos);
    }
}

int ne_port_send(uint16_t version, ne_cmd_t cmd, const uint8_t *data,
                 uint16_t data_len)
{
    int len;

    tx_frame[0] = 0xFFu;
    tx_frame[1] = 0xFFu;

    len = ne_build_packet_ver(tx_frame + NE_PORT_TX_PREAMBLE_LEN,
                              sizeof(tx_frame) - NE_PORT_TX_PREAMBLE_LEN,
                              version, cmd, data, data_len);
    if (len < 0) {
        return len;
    }

    len += (int)NE_PORT_TX_PREAMBLE_LEN;
    if (tx_push(tx_frame, (uint16_t)len) < 0) {
        return NE_ERR_NO_SPACE;
    }
    return len;
}

int ne_port_send_raw(const uint8_t *data, uint16_t len)
{
    return tx_push(data, len);
}

static uint32_t counter_get(const volatile uint32_t *counter)
{
    const uint32_t p = ne_irq_save();
    const uint32_t value = *counter;
    ne_irq_restore(p);
    return value;
}

uint32_t ne_port_rx_overflow_count(void)
{
    return counter_get(&rx_overflow_count);
}

uint32_t ne_port_crc_error_count(void)
{
    return counter_get(&crc_error_count);
}

uint32_t ne_port_rx_timeout_count(void)
{
    return counter_get(&rx_timeout_count);
}

uint32_t ne_port_frame_error_count(void)
{
    return counter_get(&frame_error_count);
}

uint32_t ne_port_tx_error_count(void)
{
    return counter_get(&tx_error_count);
}

uint32_t ne_port_tx_timeout_count(void)
{
    return counter_get(&tx_timeout_count);
}

uint32_t ne_port_tx_dropped_count(void)
{
    return counter_get(&tx_dropped_count);
}

uint16_t ne_port_tx_pending(void)
{
    const uint32_t p = ne_irq_save();
    uint16_t frames = 0U;
    uint16_t off = 0U;

    /* Считаем записи, не разбирая их: нужен только счётчик для лога. */
    while ((uint16_t)(off + 2U) <= tx_used) {
        uint16_t tail = (uint16_t)((tx_head + off) % NE_PORT_TX_QUEUE_SIZE);
        uint16_t len = tx_queue[tail];
        tail = (uint16_t)((tail + 1U) % NE_PORT_TX_QUEUE_SIZE);
        len |= (uint16_t)((uint16_t)tx_queue[tail] << 8);
        if ((uint16_t)(off + 2U + len) > tx_used) {
            break;
        }
        off = (uint16_t)(off + 2U + len);
        frames++;
    }
    ne_irq_restore(p);
    return (uint16_t)(frames + (tx_busy ? 1U : 0U));
}

/* ================================================================== */
/*  HAL-колбэки (единственный экземпляр)                               */
/* ================================================================== */
void HAL_UART_TxCpltCallback(UART_HandleTypeDef *huart)
{
    if ((ne_uart != NULL) && (huart->Instance == ne_uart->Instance)) {
        const uint32_t p = ne_irq_save();
        tx_busy = 0U;
        tx_kick_locked();
        ne_irq_restore(p);
    } else if (huart->Instance == TJC_UART_INS) {
        tjc_uart_tx_complete_isr();
    }
}

void HAL_UART_RxCpltCallback(UART_HandleTypeDef *huart)
{
    if ((ne_uart != NULL) && (huart->Instance == ne_uart->Instance)) {
        ring_push(rx_buf_1);
        if (HAL_UART_Receive_IT(ne_uart, &rx_buf_1, 1U) != HAL_OK) {
            Error_Handler();
        }
    } else if (huart->Instance == TJC_UART_INS) {
        tjc_uart_rx_isr(RxBuffer[0]);
    }
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *huart)
{
    if ((ne_uart != NULL) && (huart->Instance == ne_uart->Instance)) {
        (void)HAL_UART_AbortReceive_IT(ne_uart);
        if (HAL_UART_Receive_IT(ne_uart, &rx_buf_1, 1U) != HAL_OK) {
            Error_Handler();
        }
    } else if (huart->Instance == TJC_UART_INS) {
        tjc_uart_error_isr();
    }
}
