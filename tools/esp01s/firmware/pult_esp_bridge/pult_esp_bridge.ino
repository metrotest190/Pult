/*
 * pult_esp_bridge.ino - ESP-01S как Wi-Fi шлюз к пульту/стенду.
 *
 * Два способа управления:
 *   1) HTTP-страница на порту 80 - экран L/F/D и кнопки пульта для телефона;
 *   2) прозрачный TCP-мост на порту 5000 - с ПК. Всё, что пришло в сокет,
 *      уходит байт в байт в UART шины, всё, что пришло с шины, уходит в сокет.
 *      Поверх этого tools/esp01s/pult_tcp.py шлёт кадры ne_protocol так же,
 *      как tools/ne_send.py по COM-порту.
 *
 * Кадр ne_protocol (Modules/ne_protocol/README.md, tools/ne_send.py):
 *   A5 5A | version u16 | cmd u32 | data_len u16 | data | CRC32 u32
 * Все поля big-endian. CRC32 стандартный zlib/PNG (полином 0xEDB88320,
 * init 0xFFFFFFFF, xorout 0xFFFFFFFF), считается по байтам 0..9+data_len
 * без самого поля CRC.
 *
 * Подключение к пульту. ne_protocol висит на USART1 (115200 8N1) и выведен
 * на RS-485 с автоматическим управлением направлением:
 *   ESP GPIO1 (UART0 TX) -> вход DI трансивера (MAX485/SP3485)
 *   ESP GPIO3 (UART0 RX) <- выход RO трансивера
 *   ESP GND              <-> GND пульта (обязательно общий)
 *   A/B трансивера       <-> A/B шины пульта
 * Напрямую TTL в A/B включать нельзя, нужен трансивер MAX485/SP3485 либо
 * отпайка TTL-стороны уже стоящего.
 *
 * Логи идут на UART1 TX = GPIO2 на скорости 74880 (второй USB-TTL).
 * GPIO2 при загрузке должен быть HIGH - линия UART1 в покое HIGH, так и есть.
 *
 * Пока к порту 5000 подключён клиент, HTTP-страница не обслуживается:
 * мост отдаёт весь цикл шине, чтобы не терять байты.
 *
 * Слежение за силой (включено всегда после старта; выключают только
 * /force?c=0, кнопка «СЛЕЖЕНИЕ F» и TCP-клиент): пока стенд стоит,
 * рост F от нуля запускает ход в сторону, снимающую силу, и шток едет, пока
 * F не вернётся к нулю. Ручные кнопки, /hw (включая «стоп»), /zero и /cal
 * не выключают режим, а только уступают ему на время ручной команды.
 * /force?d=1|-1 меняет сторону для F > нуля без перепрошивки.
 *
 * Programming: GPIO0 замкнуть на GND, подать питание, прошить esptool.
 * После прошивки GPIO0 от GND отсоединить.
 */

#include <ESP8266WiFi.h>
#include <Hash.h>
#include <base64.h>
#include <float.h>
#include <string.h>

// --- сеть -----------------------------------------------------------
// Точка доступа поднимается всегда (доступ с телефона), плюс модуль
// подключается к роутеру 2.4 ГГц: так его видит ПК по своей локальной сети,
// даже если на ПК нет Wi-Fi адаптера. Пустой sta_ssid = только точка доступа.
const char *ap_ssid = "PULT_ESP";
const char *ap_pass = "12345678";        // минимум 8 символов
const char *sta_ssid = "MT-18-JOB";      // Wi-Fi роутера, 2.4 ГГц
const char *sta_pass = "888855552222";

#define HTTP_PORT   80
#define WS_PORT     81                   // WebSocket: push телеметрии и команды
#define BRIDGE_PORT 5000
#define LINK_BAUD   115200               // скорость USART1 пульта
#define LOG_BAUD    74880                // GPIO2, второй USB-TTL
#define LOG_TX_HEX  0                    // 1 - печатать каждый кадр в hex (медленно)

WiFiServer httpServer(HTTP_PORT);
WiFiServer wsServer(WS_PORT);
WiFiServer bridgeServer(BRIDGE_PORT);
WiFiClient bridge;
// Принятый клиент моста. Отдельно от WiFiClient: его operator bool
// становится ложным сразу после разрыва, по нему разрыв не отличить от "клиента нет".
bool bridgeActive = false;

// HTTP обслуживается неблокирующе: главный цикл не ждёт окончания запроса.
WiFiClient httpClient;
char httpRequest[512];
uint16_t httpRequestLen = 0;
uint32_t httpRequestStarted = 0;

// WebSocket на отдельном порту: один постоянный клиент (телефон), push
// телеметрии L/F/D сразу после приёма кадра и приём тех же команд, что по HTTP.
// HTTP на порту 80 остаётся запасным каналом и для страницы пульта.
#define WS_HANDSHAKE_TIMEOUT_MS 1500UL
#define WS_PING_MS              15000UL
#define WS_CLIENT_TIMEOUT_MS    30000UL // нет входящих данных (pong/ping) — клиент мёртв
#define WS_RX_SIZE              384     // входящие кадры (команды короткие)
#define WS_MAX_PAYLOAD          200
#define WS_GUID                 "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WiFiClient wsClient;
bool wsHandshaking = false;
bool wsActive = false;
char wsHandshake[512];
uint16_t wsHandshakeLen = 0;
uint32_t wsHandshakeStarted = 0;
uint8_t wsRx[WS_RX_SIZE];
uint16_t wsRxLen = 0;
uint32_t wsLastPing = 0;
uint32_t wsLastSeen = 0;
uint32_t wsTmSeq = 0;
uint32_t wsTxFrames = 0;
uint32_t wsDropped = 0;

void wsBroadcastTelemetry();
void serviceWebSocket();

// Motion watchdog: движение разрешено только при свежем heartbeat.
#define MOTION_HEARTBEAT_MS  600UL
#define HTTP_REQUEST_TIMEOUT_MS 200UL
bool motionWatchdogActive = false;
int motionWatchdogDirection = 0;
float motionWatchdogSpeed = 0.0f;  // скорость хода, которую сейчас знает плата
uint32_t motionWatchdogDeadline = 0;

// TCP-движение: клиент на 5000 не шлёт heartbeat, поэтому движение,
// начатое TCP-кадром, снимается по обрыву соединения (см. loop()).
bool tcpMotionActive = false;

// --- слежение за силой F --------------------------------------------
// Пока стенд обездвижен, рост силы от нуля запускает ход в сторону,
// снимающую силу; ход идёт, пока F не вернётся к нулю. Ноль силы —
// значение F в покое, оно медленно подтягивается к текущему, чтобы
// медленный дрейф датчика не запускал движение.
//   FORCE_POS_DIRECTION: куда ехать при F больше нуля. 1 = вверх
//   (-DBL_MAX, как кнопка «ВВЕРХ»), -1 = вниз (+DBL_MAX).
//   При F меньше нуля направление противоположное.
#define FORCE_POS_DIRECTION   1
// Замер в покое на стенде: размах шума датчика 0.00200 Н — ровно старый
// порог, то есть запускающий выброс был возможен без нажатия. Порог поднят
// вдвое; 0.004 Н на этом стенде — всё ещё заведомо начало касания.
#define FORCE_TRIGGER_N       0.004f  // рост сглаженной силы, при котором ход, Н
#define FORCE_BASELINE_N      5       // число кадров для усреднения нуля
#define FORCE_RELEASE_N       0.001f  // возврат сглаженной силы к нулю, при котором стоп, Н
                                      // (обязан быть меньше порога запуска)
#define FORCE_FAST_TRIGGER_N  0.010f  // рост мгновенной силы, при котором ход
                                      // начинается сразу, без ожидания сглаживания
#define FORCE_ATTACK_MS       40UL    // сглаживание силы на запуск, мс (реакция)
#define FORCE_RELEASE_MS      80UL    // сглаживание силы на остановку, мс
// Подстройка нуля силы. Замер на стенде: после прогрева датчика F ушла на
// -0.009 Н при нуле 0, а прежнее условие «подстраивать только при
// |delta| < FORCE_TRIGGER_N» не давало её догнать — ноль залипал, и
// включение слежения гнало шток само. Ноль обязан догонять дрейф, но НЕ
// нагрузку: разница между ними — скорость. Дрейф датчика измерен как
// ~0.03 мН/с (9 мН за минуты), нажатие оператора — от 3 мН/с и выше.
// Скорость подстройки выбирается между ними. При прежних 0.010 Н/с ноль
// догонял даже плавное нажатие 3 мН/с: пик недобирал 20–30 %, а очень
// медленное нажатие терялось целиком (замер: пик 0.0036 Н при baseline == F).
#define FORCE_BASELINE_RATE_N_S  0.0003f // макс. скорость подстройки нуля, Н/с
#define FORCE_STABLE_STEP_N      0.002f // шаг силы между кадрами — это покой, Н
// Ноль подтягивается только внутри этой полосы от силы: всё, что выше, —
// нагрузка, и тогда ноль стоит. Полоса шире шума (0.001–0.002 Н) и вдвое
// уже порога запуска, поэтому подтянутый ноль не съедает нажатие.
#define FORCE_ZERO_BAND_N        0.002f // полоса подстройки нуля, Н
// Покой по РАЗМАХУ силы за последние кадры: дрейф нуля размах не меняет, а
// нажатие — даже плавное — поднимает его выше шума. Порог выше худшего
// измеренного шума (0.001–0.002 Н) и заметно ниже порога запуска.
#define FORCE_QUIET_SPAN_N       0.0025f // размах силы в покое, Н
#define FORCE_QUIET_SAMPLES      6       // сколько кадров смотреть размах
#define FORCE_HEARTBEAT_MS    250UL   // перевзвод сторожа без кадров на шину
#define FORCE_MAX_RUN_MS      20000UL // предохранитель от бесконечного хода
// Одиночный удар: короткий всплеск силы. Ход от удара стартует с минимальной
// скорости и за FORCE_IMPACT_RAMP_MS разгоняется до максимальной; возврат
// силы к нулю его не останавливает — только следующий удар в любом
// направлении. Если сила держится дольше FORCE_IMPACT_HOLD_MS — это
// длительное нажатие, дальше работает обычное слежение за силой (1.5 с:
// телеметрия идёт раз в ~0.3 с, короткий удар растягивается на 2–4 кадра).
#define FORCE_IMPACT_HOLD_MS  1500UL
#define FORCE_IMPACT_RAMP_MS  1000UL  // разгон от минимума до максимума
// Ход от удара без следующего удара не дольше 5 с: одиночный ложный
// импульс не должен гнать шток в упор. Длительное нажатие (> 1.5 с)
// переходит в обычное слежение и этому пределу не подчиняется.
// Упор или заклинивание: команда на ход есть, а перемещение L не меняется
// FORCE_STALL_CHECK_MS — стоп. За 0.5 с при минимальной скорости 2.5 мм/с
// шток проходит больше 1 мм, так что неизменный L — это точно упор.
#define FORCE_STALL_CHECK_MS  500UL
#define FORCE_STALL_STEP_MM   0.05f   // изменение L, которое считается движением, мм
// Одиночный импульс: удар может попасть в один кадр телеметрии и дать
// отклонение меньше обычного порога запуска (шум 1.7 мН, удар ~3.4 мН).
// Ловим его по скачку от предыдущего кадра; перед ударом сила была в покое.
#define FORCE_IMPULSE_JUMP_N  0.008f  // порог скачка/отклонения для удара (поднят от шума)
#define FORCE_IMPULSE_PREV_N  0.0015f // предыдущий кадр был у нуля
#define FORCE_IMPACT_REST_N   0.003f  // сырая |F-ноль| в покое (шум до 0.0025 Н)
#define FORCE_SETTLE_MS       150UL   // пауза после стопа перед новым запуском
// Скорость хода в слежении. Телеметрия платы приходит ~3 Гц (медиана 300 мс),
// поэтому за время между кадрами шток успевает проехать speed * задержку.
// На 15 мм/с это ~4.5 мм проскока - отсюда рывки, поэтому скорость растёт
// с силой: слабое нажатие двигает медленно и точно, сильное - быстрее
// снимает нагрузку. forceSpeed > 0 задаёт фиксированную скорость.
#define FORCE_SPEED_MIN       3.0     // мм/с при силе около порога запуска
#define FORCE_SPEED_MAX       20.0    // мм/с при силе >= FORCE_FULL_N
// Порог полной скорости: при нём скорость упирается в FORCE_SPEED_MAX.
// 0.050 Н — по требованию оператора: рабочее усилие ~0.09 Н уже за порогом,
// поэтому на рабочем нажатии скорость максимальная, а от порога запуска
// (0.004 Н) она растёт пропорционально.
#define FORCE_FULL_N          0.050f  // сила полной скорости, Н (фиксировано)
#define FORCE_SPEED_UPDATE_MS 250UL   // как часто пересчитывать скорость на ходу
#define FORCE_SPEED_STEP      0.5f    // переслать скорость, если изменилась на столько
bool forceMode = true;  // слежение включено всегда; выключают только /force?c=0, страница и TCP
int forcePosDirection = FORCE_POS_DIRECTION;  // можно поменять на ходу: /force?d=-1
float forceSpeed = 0.0f;  // 0 - скорость по силе, >0 - фиксированная (/force?s=)
float forceSentSpeed = 0.0f;      // скорость, которую сейчас знает плата
uint32_t forceSpeedStamp = 0;     // когда скорость отправлялась последний раз
bool forceHaveBaseline = false;
int forceDir = 0;
bool forceImpact = false;         // ход запущен одиночным ударом
bool forceImpactArmed = false;    // ждём следующий удар (сила вернулась в покой)
// Удар, попавший в два кадра подряд: сила ещё растёт (первый кадр — начало,
// второй — пик). Это всё ещё один удар, а не второй. Второй удар узнаём
// только после того, как сила уже пошла на спад (forceImpactFalling).
bool forceImpactFalling = false;
float forceImpactPrevAbs = 0.0f;  // |F - ноль| в прошлом кадре хода от удара
uint32_t forceLastTriggerStamp = 0;  // дебаунс: время последнего запуска хода
bool forceWaitRest = false;       // после удара-стопа сила ещё не вернулась в покой
float forceLRef = 0.0f;           // L при последнем замеченном движении
uint32_t forceLStamp = 0;         // когда L последний раз менялся на ходу
unsigned long forceLSeenStamp = 0; // кадр телеметрии, уже учтённый в проверке L
float forceBaseline = 0.0f;
float forceBaselineAcc = 0.0f;  // сумма F для усреднения базовой линии
uint8_t forceBaselineCount = 0; // сколько кадров набрали для среднего
uint32_t forceStartStamp = 0;
uint32_t forceBeatStamp = 0;
uint32_t forceResumeAt = 0;
uint32_t forceBaselineStamp = 0;
// Пик силы за сессию: по нему калибруется FORCE_FULL_N (см. тест на стенде).
// Считается по отклонению ДО подстройки нуля, поэтому подтянутый ноль пик
// не занижает (раньше метрика «съедала» медленное нажатие).
float forcePeakN = 0.0f;          // максимум |F - ноль| до подстройки, Н
uint32_t forcePeakStamp = 0;      // когда пик был зафиксирован
bool forcePeakValid = false;
// Окно последних кадров силы: размах по нему отличает покой от нагружения.
float forceWin[FORCE_QUIET_SAMPLES];
uint8_t forceWinCount = 0;        // сколько отсчётов в окне уже есть
uint8_t forceWinPos = 0;          // куда писать следующий
float forceSpanN = 0.0f;          // размах силы в окне, Н
bool forceQuiet = false;          // в окне только шум — ноль можно подстраивать
float forceDeltaN = 0.0f;         // текущая нагрузка F - ноль (для /stats)
unsigned long forceServedStamp = 0;  // кадр, уже учтённый в окне
uint32_t forceRunCount = 0;       // сколько раз режим запускал ход
uint32_t forceStopCount = 0;      // сколько раз останавливал
uint32_t forceMaxSpeedHit = 0;    // сколько раз скорость упиралась в максимум
// Сглаженная сила (EMA по времени): одиночные выбросы шума датчика
// не запускают ход, а настоящее усилие проходит за ~0.15 с.
float forceSmooth = 0.0f;
bool forceSmoothValid = false;        // есть ли уже отсчёт сглаживания
float forcePrevF = 0.0f;              // сила в прошлом кадре — для шага покоя
bool forcePrevValid = false;
uint32_t forceSmoothStamp = 0;

// STA reconnect выполняется из loop(), без блокирующего ожидания в setup().
#define STA_RECONNECT_INTERVAL_MS 10000UL
uint32_t nextStaReconnect = 0;

// --- коды команд из Modules/ne_protocol/ne_commands.h -------------
// ВНИМАНИЕ: NE_CMD_SET_HW_CMD (0x46) движением не управляет — ne_app.c только
// записывает hw_cmd в состояние (и отдаёт его на GET_HW_CMD), шток с места
// не сдвигается. Двигают шток те же кадры, что шлёт эталонный пульт:
//   ход   SET_CONST_DISPLACEMENT_MODE (0x0000100E): double цель + double скорость;
//   стоп  STOP_PISTON                 (0x02000013).
#define NE_CMD_SET_CONST_DISPLACEMENT_MODE      0x0000100Eu
#define NE_CMD_STOP_PISTON                      0x02000013u
#define NE_CMD_START_TEST                       0x00100000u
#define NE_CMD_STOP_TEST                        0x00100001u
#define NE_CMD_ADC_CALIBRATION                  0x02000002u
#define NE_CMD_ADC_CALIBRATION_RESET            0x0200000Bu
#define NE_CMD_POSITION_CALIBRATION             0x02000017u
#define NE_CMD_POSITION_CALIBRATION_RESET       0x02000018u
#define NE_CMD_DEFORMATION_CALIBRATION          0x0200002Cu
#define NE_CMD_DEFORMATION_CALIBRATION_RESET    0x0200002Du

#define TM_SYNC_CHANNELS                        0x0800FFFFu

// Скорость хода кнопкой, как в pult_sim (SPEED / SPEED_DIVISOR = 30 / 2).
#define MOVE_SPEED 15.0
// Скорость /hw?s=N, мм/с: 0 — стоп, больше предела — режется.
// Предел берётся из настроек пульта: GET_GLOBAL_VARIABLE (0x02200002)
// с ID GLOBAL_VARIABLES_CONST_DISPLACEMENT_MODE_MAX_SPEED (0x0000400D).
// Пока пульт не ответил — запасное значение MOVE_SPEED_MAX.
#define MOVE_SPEED_MAX 25.0
#define NE_CMD_GET_GLOBAL_VARIABLE 0x02200002u
#define GLOBAL_VAR_MOVE_MAX_SPEED 0x0000400Du
float hwMaxSpeed = 0.0f;      // прочитано из пульта, 0 — ещё нет
uint32_t hwMaxSpeedNext = 0;  // когда слать следующий запрос, millis
float motionSpeedLimit() {
  return (hwMaxSpeed > 0.0f) ? hwMaxSpeed : (float)MOVE_SPEED_MAX;
}

// Тип машины: та же команда GET_GLOBAL_VARIABLE (0x02200002), но с ID
// GLOBAL_VARIABLES_MACHINE_TYPE (0x00001003). 1 — гидра, 2 — механика,
// 3 — РГМ. Проверяется при каждом подключении клиента: телефон показывает
// тип на экране и сразу видит, на каком стенде работает.
#define GLOBAL_VAR_MACHINE_TYPE 0x00001003u
#define MACHINE_TYPE_REFRESH_MS 30000UL  // повтор, когда тип уже прочитан
#define MACHINE_TYPE_RETRY_MS    2000UL  // повтор, пока тип не прочитан
#define MACHINE_CONN_GAP_MS      5000UL  // не чаще раза в 5 с на подключение
uint8_t hwMachineType = 0;       // 0 — ещё не прочитан
uint32_t hwMachineTypeNext = 0;  // когда слать следующий запрос, millis
uint32_t hwMachineTypeLast = 0;  // когда запросили последний раз, millis

const char *machineTypeName(uint8_t t) {
  switch (t) {
    case 1: return "гидра";
    case 2: return "механика";
    case 3: return "РГМ";
    default: return "неизвестно";
  }
}

uint32_t crc32_zlib(const uint8_t *p, size_t n) {
  static uint32_t table[256];
  static bool ready = false;
  if (!ready) {
    for (uint32_t i = 0; i < 256; i++) {
      uint32_t c = i;
      for (int k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320UL ^ (c >> 1)) : (c >> 1);
      table[i] = c;
    }
    ready = true;
  }
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < n; i++) crc = table[(crc ^ p[i]) & 0xFF] ^ (crc >> 8);
  return crc ^ 0xFFFFFFFFu;
}

// Собирает кадр и отправляет в UART шины.
void ne_send(uint32_t cmd, const uint8_t *data, uint16_t len) {
  // 10 шапка + payload + 4 CRC. Буфер с запасом: раньше 32 байта хватало
  // только пока payload <= 18, и любой более длинный кадр переполнял стек.
  if (len > 32) {
    Serial1.println("TX: payload слишком длинный, кадр отброшен");
    return;
  }
  uint8_t buf[10 + 32 + 4];
  size_t n = 0;
  buf[n++] = 0xA5;
  buf[n++] = 0x5A;
  buf[n++] = 0x00;  // версия 1 (NE_PROTOCOL_VERSION_FIRST)
  buf[n++] = 0x01;
  buf[n++] = (uint8_t)(cmd >> 24);
  buf[n++] = (uint8_t)(cmd >> 16);
  buf[n++] = (uint8_t)(cmd >> 8);
  buf[n++] = (uint8_t)cmd;
  buf[n++] = (uint8_t)(len >> 8);
  buf[n++] = (uint8_t)len;
  for (uint16_t i = 0; i < len; i++) buf[n++] = data[i];
  uint32_t crc = crc32_zlib(buf, n);
  buf[n++] = (uint8_t)(crc >> 24);
  buf[n++] = (uint8_t)(crc >> 16);
  buf[n++] = (uint8_t)(crc >> 8);
  buf[n++] = (uint8_t)crc;

  Serial.write(buf, n);  // UART0 -> шина
  Serial.flush();        // дождаться окончания кадра (~3 мс), важно для /zero

#if LOG_TX_HEX
  Serial1.print("TX ");  // GPIO2, 74880 - только при отладке
  for (size_t i = 0; i < n; i++) Serial1.printf("%02X", buf[i]);
  Serial1.println();
#endif
}

// --- телеметрия с шины ---------------------------------------------
// Пульт сам шлёт TM_SYNC_CHANNELS несколько раз в секунду; разбираем те же
// каналы, что показывает pult_ui: L (перемещение), F (сила), D (деформация).
float readL = 0.0f, readF = 0.0f, readD = 0.0f;
bool readValid = false;
unsigned long readStamp = 0;
uint32_t tmFrames = 0;        // сколько кадров телеметрии принято
uint32_t badValueCount = 0;   // сколько NaN/Inf отброшено
uint32_t tmPeriodMs = 0;      // период между кадрами телеметрии (сглаженный)
unsigned long tmPrevStamp = 0;
// Пульт шлёт один и тот же кадр пачками (дубли), поэтому частота кадров не
// равна частоте ОБНОВЛЕНИЯ данных. Для задержки контура важен второй
// интервал: считаем кадры, в которых значение силы или смещения изменилось.
uint32_t tmFreshCount = 0;
uint32_t tmFreshPeriodMs = 0;
unsigned long tmFreshPrevStamp = 0;
float tmLastF = 0.0f, tmLastL = 0.0f;
bool tmLastValid = false;

// Общий разборщик кадров ne_protocol: отдельные буферы для шины и TCP-клиента,
// одинаковые шапка/границы/версия/CRC; различается только обработчик кадра.
uint8_t busFrameBuf[200];  // шапка 10 + данные до 185 + CRC 4
uint16_t busFrameLen = 0;
uint8_t tcpFrameBuf[200];
uint16_t tcpFrameLen = 0;

uint32_t u32be(const uint8_t *p) {
  return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
         ((uint32_t)p[2] << 8) | p[3];
}

float f32be(const uint8_t *p) {
  uint32_t bits = u32be(p);
  float f;
  memcpy(&f, &bits, 4);
  return f;
}

double f64be(const uint8_t *p) {
  uint64_t bits = 0;
  for (uint8_t i = 0; i < 8; i++) bits = (bits << 8) | p[i];
  double d;
  memcpy(&d, &bits, 8);
  return d;
}

// Размер значения в зависимости от типа данных (Parser::tmHandler).
uint8_t formatSize(uint8_t fmt) {
  switch (fmt) {
    case 0x00: return 4;  // float
    case 0x01: return 8;  // double
    case 0x02: case 0x06: return 8;
    case 0x03: case 0x07: return 4;
    case 0x04: case 0x08: return 2;
    default: return 1;
  }
}

// Прогнать байт b через буфер buf/len; на цельном кадре с верным CRC вызвать
// onFrame(cmd, data, dataLen). Один проход - те же проверки для шины и для TCP.
void feedFrame(uint8_t *buf, uint16_t &len, uint8_t b,
               void (*onFrame)(uint32_t, const uint8_t *, uint16_t)) {
  if (len == 0 && b != 0xA5) return;
  if (len == 1 && b != 0x5A) {  // стартовое слово не сложилось
    len = (b == 0xA5) ? 1 : 0;
    return;
  }
  buf[len++] = b;
  if (len < 10) return;

  uint16_t ver = ((uint16_t)buf[2] << 8) | buf[3];
  uint16_t dataLen = ((uint16_t)buf[8] << 8) | buf[9];
  if (ver == 0 || dataLen > 185) {  // чужой формат шапки - начинаем заново
    len = 0;
    return;
  }
  uint16_t total = 14 + dataLen;
  if (len < total) return;

  if (crc32_zlib(buf, 10 + dataLen) == u32be(buf + 10 + dataLen)) {
    onFrame(u32be(buf + 4), buf + 10, dataLen);
  }
  len = 0;
}

void handleFrame(uint32_t cmd, const uint8_t *d, uint16_t len) {
  // Ответ на GET_GLOBAL_VARIABLE(0x400D): 4 байта ID + значение.
  // Длина значения разная: тип машины пульт отдаёт 2 байтами (uint16),
  // максимальную скорость — 4 байтами int/float или 8 байтами double.
  if (cmd == NE_CMD_GET_GLOBAL_VARIABLE && len >= 6) {
    if (u32be(d) == GLOBAL_VAR_MOVE_MAX_SPEED) {
      uint16_t vlen = len - 4;
      double v = 0.0;
      bool ok = false;
      if (vlen == 8) {
        v = f64be(d + 4);
        ok = isfinite(v);
      } else if (vlen == 4) {
        float f = f32be(d + 4);
        if (isfinite(f) && f >= 0.1f && f <= 1000.0f) {
          v = f;
          ok = true;
        } else {
          int32_t i = (int32_t)u32be(d + 4);
          if (i > 0 && i <= 1000) {
            v = (double)i;
            ok = true;
          }
        }
      }
      if (ok && v > 0.0) {
        hwMaxSpeed = (float)v;
        hwMaxSpeedNext = millis() + 30000UL;
        Serial1.printf("макс. скорость хода: %.1f мм/с\n", hwMaxSpeed);
      }
    } else if (u32be(d) == GLOBAL_VAR_MACHINE_TYPE) {
      // Ответ на GET_GLOBAL_VARIABLE(0x1003): 4 байта ID + значение.
      // На стенде пульт отдал 2 байта (uint16): 00 02 — механика.
      uint16_t vlen = len - 4;
      double v = 0.0;
      bool ok = false;
      if (vlen == 8) {
        v = f64be(d + 4);
        ok = isfinite(v);
      } else if (vlen == 2) {
        uint16_t u = ((uint16_t)d[4] << 8) | d[5];
        if (u >= 1 && u <= 3) {
          v = (double)u;
          ok = true;
        }
      } else if (vlen == 4) {
        float f = f32be(d + 4);
        if (isfinite(f) && f >= 1.0f && f <= 3.0f) {
          v = f;
          ok = true;
        } else {
          int32_t i = (int32_t)u32be(d + 4);
          if (i >= 1 && i <= 3) {
            v = (double)i;
            ok = true;
          }
        }
      }
      if (ok && v >= 1.0 && v <= 3.0) {
        uint8_t t = (uint8_t)(v + 0.5);
        if (t != hwMachineType) {
          hwMachineType = t;
          Serial1.printf("тип машины: %s (%u)\n", machineTypeName(t), (unsigned)t);
        }
        hwMachineTypeNext = millis() + MACHINE_TYPE_REFRESH_MS;
      }
    }
    return;
  }
  if (cmd != TM_SYNC_CHANNELS || len < 3) return;
  uint8_t count = d[0];
  uint16_t chanLen = ((uint16_t)d[1] << 8) | d[2];
  uint16_t off = 3;
  for (uint8_t i = 0; i < count; i++) {
    if (off + 2 > len) break;
    uint8_t type = d[off];
    uint8_t fmt = d[off + 1];
    off += 2;
    uint8_t size = formatSize(fmt);
    if ((uint16_t)(off + size) > len) break;
    if (fmt == 0x00) {  // значения каналов приходят float
      float v = f32be(d + off);
      // NaN/Inf в каналах реально встречаются. Без этой проверки NaN
      // проходит все сравнения как false и запускает ход в случайную
      // сторону, а baseline навсегда отравляется. Такие кадры — брак.
      if (isfinite(v)) {
        if (type == 0x01) readL = v;
        else if (type == 0x02) readF = v;
        else if (type == 0x03) readD = v;
      } else {
        badValueCount++;
      }
    }
    // chanLen — множитель шага канала; 0 или огромное значение сдвинули бы
    // разбор за пределы payload и подставили чужие байты как силу.
    if (chanLen == 0 || chanLen > 64) break;
    off += (uint16_t)size * chanLen;
  }
  readValid = true;
  unsigned long now = millis();
  if (tmPrevStamp != 0) {
    uint32_t dt = (uint32_t)(now - tmPrevStamp);
    // Сглаженный период: он и есть нижний предел реакции в контуре.
    tmPeriodMs = tmPeriodMs ? (tmPeriodMs * 3 + dt) / 4 : dt;
  }
  tmPrevStamp = now;
  readStamp = now;
  tmFrames++;
  // Частота смены значения (без дублей) — реальная скорость обновления силы.
  if (!tmLastValid || readF != tmLastF || readL != tmLastL) {
    tmLastValid = true;
    tmLastF = readF;
    tmLastL = readL;
    if (tmFreshPrevStamp != 0) {
      uint32_t dtf = (uint32_t)(now - tmFreshPrevStamp);
      tmFreshPeriodMs = tmFreshPeriodMs ? (tmFreshPeriodMs * 3 + dtf) / 4 : dtf;
    }
    tmFreshPrevStamp = now;
    tmFreshCount++;
  }
  // Сразу отдать свежие L/F/D подключённому WebSocket-клиенту. Отправка
  // неблокирующая: при занятом буфере кадр ждёт в очереди, цикл ESP
  // и шина не ждут телефон.
  wsBroadcastTelemetry();
}

void parseByte(uint8_t b) {
  feedFrame(busFrameBuf, busFrameLen, b, handleFrame);  // шина -> телеметрия
}

// Кадры, которые клиент TCP шлёт в шину: нужен только номер команды, чтобы
// взвести/снять сторож движения на TCP-пути. Разбор — общим feedFrame().
void handleTcpCommand(uint32_t cmd, const uint8_t *d, uint16_t len) {
  (void)d;
  (void)len;
  if (cmd == NE_CMD_SET_CONST_DISPLACEMENT_MODE) {
    tcpMotionActive = true;
    Serial1.println("tcp: движение взведено");
  } else if (cmd == NE_CMD_STOP_PISTON) {
    tcpMotionActive = false;
    Serial1.println("tcp: стоп от клиента");
  }
}

void parseTcpByte(uint8_t b) {
  feedFrame(tcpFrameBuf, tcpFrameLen, b, handleTcpCommand);  // TCP -> сторож
}

// --- прозрачный мост TCP <-> UART ---------------------------------

// Прочитать шину целиком: байты уходят в сокет (если клиент есть) и
// разбираются как кадры. Вызывается и при HTTP, чтобы телеметрия не терялась.
void pumpBus() {
  while (Serial.available()) {
    uint8_t b = (uint8_t)Serial.read();
    // bridge.write() блокирует, когда TCP-буфер клиента полон (клиент
    // перестал читать): цикл встал бы и сторож успел бы дать СТОП.
    // Телеметрия — поток «по возможности», поэтому при заполненном
    // буфере байт в сокет не пишем, но шину разбираем дальше.
    if (bridgeActive && bridge.availableForWrite() > 0) bridge.write(b);
    parseByte(b);
  }
}

// Дождаться короткой паузы на шине перед своей передачей, иначе кадр
// наложится на кадр пульта (он тоже мастер на линии). Кадр телеметрии
// ~60 байт на 115200 длится ~5 мс, поэтому тишины 3 мс и максимума 20 мс
// достаточно, чтобы не наложиться, и это всё ещё быстро для кнопки.
#define WIFI_CMD_BUS_QUIET_MS  3
#define WIFI_CMD_BUS_MAX_MS    20

// quiet_ms тишины или max_ms ожидания; байты шины при этом не теряются.
void waitBusIdle(uint16_t quiet_ms, uint16_t max_ms) {
  unsigned long start = millis();
  unsigned long last = millis();
  while ((unsigned long)(millis() - start) < max_ms) {
    if (Serial.available()) {
      pumpBus();
      last = millis();
    } else if ((unsigned long)(millis() - last) >= quiet_ms) {
      return;
    } else {
      delay(1);
    }
  }
}

// --- команды движения и режимов ------------------------------------

void put_f64(uint8_t *p, double v) {
  uint8_t le[8];
  memcpy(le, &v, sizeof le);
  for (uint8_t i = 0; i < 8; i++) p[i] = le[7 - i];  // big-endian
}

// Ход штока: как set_const_displacement_mode в pult_sim, где шток едет
// обратно знаку координаты (PISTON_DIRECTION = -1):
//   ВВЕРХ -> цель -DBL_MAX, ВНИЗ -> +DBL_MAX, возврат к 0 -> 0.0;
//   скорость по умолчанию MOVE_SPEED (кнопки), в слежении - своя.
void send_target(double target, double speed = MOVE_SPEED) {
  uint8_t data[16];
  put_f64(data, target);
  put_f64(data + 8, speed);
  waitBusIdle(WIFI_CMD_BUS_QUIET_MS, WIFI_CMD_BUS_MAX_MS);
  ne_send(NE_CMD_SET_CONST_DISPLACEMENT_MODE, data, 16);
}

void send_cmd(uint32_t cmd) {
  waitBusIdle(WIFI_CMD_BUS_QUIET_MS, WIFI_CMD_BUS_MAX_MS);
  ne_send(cmd, NULL, 0);
}

void stopMotionWatchdog() {
  if (!motionWatchdogActive) return;
  motionWatchdogActive = false;
  motionWatchdogDirection = 0;
  send_cmd(NE_CMD_STOP_PISTON);
}

void armMotionWatchdog(int direction) {
  motionWatchdogActive = true;
  motionWatchdogDirection = direction;
  motionWatchdogDeadline = millis() + MOTION_HEARTBEAT_MS;
}

void refreshMotionWatchdog(int direction, double speed = MOVE_SPEED) {
  if (!motionWatchdogActive || motionWatchdogDirection != direction ||
      fabs(motionWatchdogSpeed - (float)speed) > 0.05f) {
    send_target(direction > 0 ? -DBL_MAX : DBL_MAX, speed);
    motionWatchdogSpeed = (float)speed;
    armMotionWatchdog(direction);
  } else {
    motionWatchdogDeadline = millis() + MOTION_HEARTBEAT_MS;
  }
}

// Продлить сторож, не меняя направление и скорость (heartbeat слежения).
void keepMotionWatchdog() {
  if (motionWatchdogActive) motionWatchdogDeadline = millis() + MOTION_HEARTBEAT_MS;
}

void serviceMotionWatchdog() {
  if (motionWatchdogActive &&
      (int32_t)(millis() - motionWatchdogDeadline) >= 0) {
    stopMotionWatchdog();
  }
}

// Спросить у пульта максимальную скорость хода. Не мешает ходу и
// TCP-мосту; без ответа повторяет запрос раз в 2 с, с ответом — раз в 30 с.
void serviceHwMaxSpeed() {
  if (!readValid) return;  // шина ещё молчит — спрашивать не у кого
  if (motionWatchdogActive || tcpMotionActive || forceDir) return;
  unsigned long now = millis();
  if (hwMaxSpeedNext != 0 && (int32_t)(now - hwMaxSpeedNext) < 0) return;
  hwMaxSpeedNext = now + ((hwMaxSpeed > 0.0f) ? 30000UL : 2000UL);
  uint8_t data[4] = {0x00, 0x00, 0x40, 0x0D};  // 0x0000400D
  waitBusIdle(WIFI_CMD_BUS_QUIET_MS, WIFI_CMD_BUS_MAX_MS);
  ne_send(NE_CMD_GET_GLOBAL_VARIABLE, data, 4);
}

// Спросить у пульта тип машины (1 — гидра, 2 — механика, 3 — РГМ). Путь тот
// же, что у максимальной скорости: без ответа повторяем раз в 2 с, с ответом
// — раз в 30 с. Во время хода не спрашиваем, чтобы не мешать движению.
void serviceMachineType() {
  if (!readValid) return;  // шина ещё молчит — спрашивать не у кого
  if (motionWatchdogActive || tcpMotionActive || forceDir) return;
  unsigned long now = millis();
  if (hwMachineTypeNext != 0 && (int32_t)(now - hwMachineTypeNext) < 0) return;
  hwMachineTypeNext = now + ((hwMachineType > 0) ? MACHINE_TYPE_REFRESH_MS
                                                : MACHINE_TYPE_RETRY_MS);
  hwMachineTypeLast = now;
  uint8_t data[4] = {0x00, 0x00, 0x10, 0x03};  // 0x00001003
  waitBusIdle(WIFI_CMD_BUS_QUIET_MS, WIFI_CMD_BUS_MAX_MS);
  ne_send(NE_CMD_GET_GLOBAL_VARIABLE, data, 4);
}

// Проверка типа машины при подключении клиента. Телефон опрашивает мост
// каждые 400 мс, поэтому не чаще раза в секунду — иначе шина забьётся
// запросами вместо телеметрии.
void forceMachineTypeCheck() {
  unsigned long now = millis();
  if (hwMachineTypeLast != 0 &&
      (int32_t)(now - hwMachineTypeLast) < (int32_t)MACHINE_CONN_GAP_MS) return;
  hwMachineTypeNext = now;  // разрешить отправку на ближайшем витке loop()
}

// --- слежение за силой F --------------------------------------------

// Остановить ход по силе и принять текущее F за новый ноль: после
// возврата силы шток не должен тут же поехать обратно. При остановке
// ударом (rebase=false) ноль не трогаем: удар ещё давит на датчик,
// и ждём, пока сила вернётся в покой (forceWaitRest).
void forceStop(const char *reason, bool rebase = true) {
  if (!forceDir) return;
  forceDir = 0;
  forceImpact = false;
  forceImpactArmed = false;
  forceImpactFalling = false;
  stopMotionWatchdog();
  if (rebase) forceBaseline = readF;
  else forceWaitRest = true;
  forceSmooth = 0.0f;
  forceSmoothValid = false;
  forceSentSpeed = 0.0f;
  forceResumeAt = millis() + FORCE_SETTLE_MS;
  forceStopCount++;
  Serial1.print("сила: стоп, ");
  Serial1.println(reason);
}

void forceOff(const char *reason) {
  forceStop("выключение");
  forceWaitRest = false;
  if (!forceMode) return;
  forceMode = false;
  forceHaveBaseline = false;
  forceBaselineAcc = 0.0f;
  forceBaselineCount = 0;
  Serial1.print("сила: режим выключен, ");
  Serial1.println(reason);
}

// Ручная команда не выключает слежение за силой, а только уступает ему:
// если слежение вело шток — остановить его, а ноль силы заново взять по
// первому кадру после ручной команды. После «стоп» режим сразу продолжает
// следить, без /force?c=1.
void forceYield(const char *reason) {
  if (forceDir) forceStop(reason);
  forceWaitRest = false;
  forceHaveBaseline = false;
  forceBaselineAcc = 0.0f;
  forceBaselineCount = 0;
  forceSmoothValid = false;
  forceResumeAt = millis() + FORCE_SETTLE_MS;
}

// Включить слежение за силой (после /force?c=0, TCP-клиента и т.п.).
void forceOn() {
  if (forceDir) forceStop("перезапуск режима");
  forceMode = true;
  forceWaitRest = false;
  forceHaveBaseline = false;
  forceBaselineAcc = 0.0f;
  forceBaselineCount = 0;
  forceSmoothValid = false;
  forceSmooth = 0.0f;
  forceResumeAt = 0;
  forceBaselineStamp = millis();
}

// Возврат к нулю на ходу: пока шток едет к L = 0, слежение не запускает
// свой ход, иначе его цель перебила бы возврат. Снимается по приходу штока
// в ноль или по таймауту.
bool forceZeroing = false;
uint32_t forceZeroStart = 0;
#define FORCE_ZEROING_TIMEOUT_MS 30000UL
// Режим выключил TCP-клиент: после его отключения включим слежение обратно.
bool forceOffByTcp = false;

// Скорость хода в слежении: слабое нажатие - медленно и точно, сильное -
// быстрее снимает нагрузку. Проскок за задержку кадра пропорционален скорости.
float forceSpeedFor(float delta) {
  if (forceSpeed > 0.0f) return forceSpeed;  // задано вручную: /force?s=
  float n = fabs(delta) / FORCE_FULL_N;
  if (n >= 1.0f) return FORCE_SPEED_MAX;
  return FORCE_SPEED_MIN + (FORCE_SPEED_MAX - FORCE_SPEED_MIN) * n;
}

// Скорость хода от удара: линейный разгон от FORCE_SPEED_MIN до
// FORCE_SPEED_MAX за FORCE_IMPACT_RAMP_MS, но не выше предела пульта.
float forceImpactSpeedAt(uint32_t elapsedMs) {
  float limit = motionSpeedLimit();
  float lo = (limit < FORCE_SPEED_MIN) ? limit : (float)FORCE_SPEED_MIN;
  float hi = (limit < FORCE_SPEED_MAX) ? limit : (float)FORCE_SPEED_MAX;
  if (elapsedMs >= FORCE_IMPACT_RAMP_MS) return hi;
  return lo + (hi - lo) * ((float)elapsedMs / (float)FORCE_IMPACT_RAMP_MS);
}

// Резкий рост силы за один кадр: следующий удар или слабый одиночный импульс.
bool forceImpulseRise(float delta, float step) {
  return fabs(step) >= FORCE_IMPULSE_JUMP_N &&
         fabs(delta) >= FORCE_IMPULSE_JUMP_N &&
         fabs(delta) > fabs(delta - step);
}

// Вызывается каждый цикл: пока стенд стоит — следит за ростом F, пока
// едет по силе — держит сторож свежим (без кадров на шину) и ловит
// возврат силы к нулю.
void serviceForce() {
  if (!readValid || (unsigned long)(millis() - readStamp) > 2000) {
    if (forceMode) {
      if (forceDir) forceStop("нет телеметрии");
      forceHaveBaseline = false;
      forceBaselineAcc = 0.0f;
      forceBaselineCount = 0;
    }
    return;
  }

  if (!forceHaveBaseline) {
    // Усредняем первые FORCE_BASELINE_N кадров, чтобы дрейф одного
    // кадра не сдвигал ноль.
    forceBaselineAcc += readF;
    forceBaselineCount++;
    if (forceBaselineCount >= FORCE_BASELINE_N) {
      forceBaseline = forceBaselineAcc / (float)forceBaselineCount;
      forceHaveBaseline = true;
      forceBaselineAcc = 0.0f;
      forceBaselineCount = 0;
      forcePrevValid = false;  // шаг между кадрами считаем со следующего
    }
    return;  // пока собираем базовую линию — не реагируем на силу
  }

  // Шаг силы между кадрами: нажатие даёт большой шаг, дрейф нуля — малый.
  // По нему отличаем покой от нагружения, не дожидаясь производной по времени.
  float forceStep = 0.0f;
  if (forcePrevValid) forceStep = readF - forcePrevF;
  forcePrevF = readF;
  forcePrevValid = true;

  // Окно последних кадров: размах по нему — единственный признак покоя,
  // который не съедает медленное нажатие. Дрейф нуля размах не меняет
  // (сигнал просто медленно уезжает), а нажатие поднимает его выше шума.
  if (readStamp != forceServedStamp) {
    forceServedStamp = readStamp;
    forceWin[forceWinPos] = readF;
    forceWinPos = (uint8_t)((forceWinPos + 1) % FORCE_QUIET_SAMPLES);
    if (forceWinCount < FORCE_QUIET_SAMPLES) forceWinCount++;
    float wMin = readF, wMax = readF;
    for (uint8_t i = 0; i < forceWinCount; i++) {
      if (forceWin[i] < wMin) wMin = forceWin[i];
      if (forceWin[i] > wMax) wMax = forceWin[i];
    }
    forceSpanN = wMax - wMin;
    forceQuiet = (forceWinCount >= FORCE_QUIET_SAMPLES) &&
                 (forceSpanN <= FORCE_QUIET_SPAN_N);
  }

  // Нагрузка — отклонение от нуля ДО подстройки. Пик считается по нему:
  // подтянутый ноль его больше не занижает.
  float deltaPre = readF - forceBaseline;
  float magnitude = fabs(deltaPre);
  if (magnitude > forcePeakN) {
    forcePeakN = magnitude;
    forcePeakStamp = millis();
    forcePeakValid = true;
  }

  // Подстройка нуля: только в покое (размах окна — это шум) и только внутри
  // узкой полосы вокруг нуля. Скорость ограничена RATE, поэтому дрейф датчика
  // ноль догоняет, а нажатие и удерживаемое усилие — нет: за полосой ноль
  // стоит, и нагрузка (а с ней и пик) остаётся видимой.
  if (!forceDir && forceQuiet && fabs(deltaPre) <= FORCE_ZERO_BAND_N &&
      fabs(forceStep) <= FORCE_STABLE_STEP_N) {
    uint32_t baseNow = millis();
    uint32_t baseDt = baseNow - forceBaselineStamp;
    forceBaselineStamp = baseNow;
    if (baseDt > 2000) baseDt = 2000;  // редкие кадры не разрешают прыжок нуля
    float maxStep = FORCE_BASELINE_RATE_N_S * ((float)baseDt / 1000.0f);
    float corr = deltaPre;
    if (fabs(corr) > maxStep) corr = (corr > 0.0f) ? maxStep : -maxStep;
    forceBaseline += corr;
  }

  float delta = readF - forceBaseline;
  forceDeltaN = delta;

  if (!forceMode) return;

  // Сглаживание по времени: один выброс шума не запускает ход. На запуск
  // постоянная короткая (FORCE_ATTACK_MS) — реакция в пределах кадра
  // телеметрии; на остановку длиннее (FORCE_RELEASE_MS), чтобы не ловить
  // шум датчика у нуля.
  uint32_t smoothNow = millis();
  uint32_t smoothDt = smoothNow - forceSmoothStamp;
  forceSmoothStamp = smoothNow;
  if (!forceSmoothValid) {
    forceSmooth = delta;
    forceSmoothValid = true;
  } else {
    if (smoothDt > 200) smoothDt = 200;
    float smoothTau = forceDir ? (float)FORCE_RELEASE_MS
                               : (float)FORCE_ATTACK_MS;
    forceSmooth += (delta - forceSmooth) *
                   ((float)smoothDt / ((float)smoothDt + smoothTau));
  }

  if (forceDir) {
    // Упор/заклинивание: команда на ход есть, а L не меняется 0.5 с — стоп.
    // Смотрим только новые кадры телеметрии: L обновляется вместе с ними.
    if (readStamp != forceLSeenStamp) {
      forceLSeenStamp = readStamp;
      if (fabs(readL - forceLRef) >= FORCE_STALL_STEP_MM) {
        forceLRef = readL;
        forceLStamp = millis();
      }
    }
    if ((unsigned long)(millis() - forceLStamp) >= FORCE_STALL_CHECK_MS) {
      forceStop("L не меняется (упор)");
      return;
    }
    if (forceImpact) {
      // Ход от удара. Ждём, пока сила вернётся в покой; если она ушла
      // быстро (одиночный удар) — продолжаем на максимуме и ловим
      // следующий удар. Если сила держится дольше FORCE_IMPACT_HOLD_MS —
      // это длительное нажатие, переходим к обычному слежению ниже.
      // Стоп — только по /stop или по датчику упора (L не меняется 0.5 с).
      if (!forceImpactArmed) {
        float ad = fabs(delta);
        if (ad <= FORCE_IMPACT_REST_N) {
          forceImpactArmed = true;
        } else {
          // Сила уже спадает после пика — теперь резкий рост будет новым ударом.
          if (ad < forceImpactPrevAbs) forceImpactFalling = true;
          forceImpactPrevAbs = ad;
          if ((unsigned long)(millis() - forceStartStamp) >= FORCE_IMPACT_HOLD_MS) {
            forceImpact = false;
          }
        }
      }
      if (forceImpact) {
        // Следующий удар в любом направлении — стоп. Смотрим сырую силу,
        // а не сглаженную: её хвост от первого удара ещё не опал.
        // Пока сила только растёт (удар занял два кадра), это тот же самый
        // удар: второй узнаём по росту только после спада.
        bool nextImpact = forceImpactArmed ? (fabs(delta) >= FORCE_TRIGGER_N)
            : (forceImpactFalling && fabs(forceStep) >= FORCE_FAST_TRIGGER_N &&
               fabs(delta) > fabs(delta - forceStep));
        if (nextImpact) {
          forceStop("следующий удар", false);
          return;
        }
        // Плавный разгон: минимальная скорость -> максимальная за 1 с.
        // Кадр шлём не чаще FORCE_SPEED_UPDATE_MS; на максимум выходим
        // точно, даже если последний шаг меньше FORCE_SPEED_STEP.
        if ((unsigned long)(millis() - forceSpeedStamp) >= FORCE_SPEED_UPDATE_MS) {
          uint32_t elapsed = millis() - forceStartStamp;
          float wantSpeed = forceImpactSpeedAt(elapsed);
          bool needSend = fabs(wantSpeed - forceSentSpeed) >= FORCE_SPEED_STEP ||
                          (elapsed >= FORCE_IMPACT_RAMP_MS && wantSpeed > forceSentSpeed);
          if (needSend) {
            if (elapsed >= FORCE_IMPACT_RAMP_MS) forceMaxSpeedHit++;
            forceSentSpeed = wantSpeed;
            forceSpeedStamp = millis();
            send_target(forceDir > 0 ? -DBL_MAX : DBL_MAX, wantSpeed);
            motionWatchdogSpeed = wantSpeed;
            armMotionWatchdog(forceDir);
            forceBeatStamp = millis();
            Serial1.printf("сила: разгон -> %.1f мм/с\n", wantSpeed);
          }
        }
        if ((unsigned long)(millis() - forceBeatStamp) >= FORCE_HEARTBEAT_MS) {
          keepMotionWatchdog();  // только продлевает срок, кадр не шлёт
          forceBeatStamp = millis();
        }
        return;
      }
    }
    // F вернулась к нулю — стенд останавливается.
    if (fabs(forceSmooth) <= FORCE_RELEASE_N) { forceStop("F вернулась к нулю"); return; }
    // Сила перескочила ноль в другую сторону — ход больше её не снимает.
    if (forceSmooth * forceDir < 0 && fabs(forceSmooth) >= FORCE_TRIGGER_N) {
      forceStop("F сменила знак");
      return;
    }
    if ((unsigned long)(millis() - forceStartStamp) > FORCE_MAX_RUN_MS) {
      forceStop("предел времени хода");
      return;
    }
    // Скорость на ходу пересчитывается по текущей силе: слабее нажатие —
    // медленнее и точнее, сильнее — быстрее. Кадр шлём только при заметном
    // изменении и не чаще FORCE_SPEED_UPDATE_MS, чтобы не забивать шину.
    float wantSpeed = forceSpeedFor(delta);
    if ((unsigned long)(millis() - forceSpeedStamp) >= FORCE_SPEED_UPDATE_MS &&
        fabs(wantSpeed - forceSentSpeed) >= FORCE_SPEED_STEP) {
      if (wantSpeed >= FORCE_SPEED_MAX) forceMaxSpeedHit++;
      forceSentSpeed = wantSpeed;
      forceSpeedStamp = millis();
      send_target(forceDir > 0 ? -DBL_MAX : DBL_MAX, wantSpeed);
      motionWatchdogSpeed = wantSpeed;
      armMotionWatchdog(forceDir);
      forceBeatStamp = millis();
      Serial1.printf("сила: скорость -> %.1f мм/с (F %.3f Н)\n",
                     wantSpeed, readF);
    }
    if ((unsigned long)(millis() - forceBeatStamp) >= FORCE_HEARTBEAT_MS) {
      keepMotionWatchdog();  // только продлевает срок, кадр не шлёт
      forceBeatStamp = millis();
    }
    return;
  }

  // Реагируем только на обездвиженном стенде и не во время ручного хода.
  if (motionWatchdogActive || tcpMotionActive) return;
  // Пока шток едет в ноль по /zero, свой ход не запускаем.
  if (forceZeroing) {
    if (fabs(readL) <= 1.0f || (uint32_t)(millis() - forceZeroStart) >= FORCE_ZEROING_TIMEOUT_MS) {
      forceZeroing = false;
      forceHaveBaseline = false;
      forceBaselineAcc = 0.0f;
      forceBaselineCount = 0;
      forceResumeAt = millis() + FORCE_SETTLE_MS;
    }
    return;
  }
  if ((int32_t)(millis() - forceResumeAt) < 0) return;

  // После остановки ударом ждём, пока сила вернётся в покой, иначе
  // затухающий удар сразу запустит новый ход. Но новый резкий удар
  // должен запускать ход сразу, даже если хвост прошлого ещё не опал.
  if (forceWaitRest) {
    bool rest = fabs(delta) <= FORCE_IMPACT_REST_N;
    if (rest || forceImpulseRise(delta, forceStep)) {
      forceWaitRest = false;
      // Хвост удара ещё мог остаться в сглаженном значении — сбрасываем
      // его, иначе старый хвост сразу запустит новый ход.
      forceSmooth = delta;
      forceSmoothValid = true;
      if (rest) return;
    } else {
      return;
    }
  }

  // Большой скачок силы запускает ход сразу, не дожидаясь сглаживания.
  // Дрейф нуля здесь уже сделан выше, общим для всех режимов.
  // Одиночный слабый удар (один кадр) ловим по скачку от покоя: он может
  // не дотянуть до обычных порогов 4/10 мН, но скачок от нуля виден.
  bool impulseHit = forceImpulseRise(delta, forceStep) &&
                    fabs(delta - forceStep) <= FORCE_IMPULSE_PREV_N;
  // Дебаунс 500 мс: не запускать ход чаще, чем раз в полсекунды.
  if (impulseHit && (unsigned long)(millis() - forceLastTriggerStamp) < 500UL) {
    impulseHit = false;
  }
  if (!impulseHit &&
      fabs(forceSmooth) < FORCE_TRIGGER_N && fabs(delta) < FORCE_FAST_TRIGGER_N) {
    return;
  }
  forceLastTriggerStamp = millis();

  forceSmooth = delta;  // слежение за силой стартует с текущего значения
  forceDir = (delta > 0) ? forcePosDirection : -forcePosDirection;
  forceImpact = true;   // сперва считаем, что это одиночный удар
  forceImpactArmed = false;
  forceImpactFalling = false;
  forceImpactPrevAbs = fabs(delta);
  forceStartStamp = millis();
  forceBeatStamp = millis();
  forceLRef = readL;            // слежение за упором начинается с текущего L
  forceLStamp = millis();
  forceLSeenStamp = readStamp;
  float speed = forceImpactSpeedAt(0);  // удар — старт с минимальной скорости
  forceSentSpeed = speed;
  forceSpeedStamp = millis();
  forceRunCount++;
  refreshMotionWatchdog(forceDir, speed);  // отправит цель и взведёт сторож
  Serial1.printf("сила: удар %.3f Н (сглаж. %.3f, ноль %.3f) -> %s %.1f мм/с\n",
                 readF, forceSmooth, forceBaseline,
                 forceDir > 0 ? "вверх" : "вниз", speed);
}

// Сброс статистики: пик силы и счётчики.
void resetStats() {
  forcePeakN = 0.0f;
  forcePeakValid = false;
  forcePeakStamp = 0;
  forceRunCount = 0;
  forceStopCount = 0;
  forceMaxSpeedHit = 0;
  tmFrames = 0;
  badValueCount = 0;
  tmPeriodMs = 0;
  tmPrevStamp = 0;
  tmFreshCount = 0;
  tmFreshPeriodMs = 0;
  tmFreshPrevStamp = 0;
  tmLastValid = false;
  forcePrevValid = false;
  forceWinCount = 0;
  forceWinPos = 0;
  forceSpanN = 0.0f;
  forceQuiet = false;
  forceDeltaN = 0.0f;
  forceServedStamp = 0;
}

// «Обнулить» как в pult_ui: по каждой оси RESET и сразу CALIBRATION.
void send_zero() {
  send_cmd(NE_CMD_ADC_CALIBRATION_RESET);
  send_cmd(NE_CMD_ADC_CALIBRATION);
  send_cmd(NE_CMD_POSITION_CALIBRATION_RESET);
  send_cmd(NE_CMD_POSITION_CALIBRATION);
  send_cmd(NE_CMD_DEFORMATION_CALIBRATION_RESET);
  send_cmd(NE_CMD_DEFORMATION_CALIBRATION);
}

// --- HTTP ----------------------------------------------------------
const char PAGE[] PROGMEM = R"HTML(<!DOCTYPE html><html lang=ru><head>
<meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>
<title>Пульт</title><style>
*{box-sizing:border-box}
body{margin:0;padding:10px;background:#0f1316;color:#e6edf1;font-family:system-ui,-apple-system,'Segoe UI',sans-serif}
.hdr{display:flex;justify-content:space-between;font-size:12px;color:#8a99a3;margin-bottom:8px}
.cells{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.cell{background:#05080a;border:1px solid #243036;border-radius:10px;padding:7px 10px}
.cell .t{display:flex;justify-content:space-between;font-size:11px;color:#8a99a3}
.cell .v{font-family:Consolas,monospace;font-size:24px;font-weight:700;text-align:right;line-height:1.2}
.cell.big{grid-column:span 2}
.cell.big .v{font-size:32px}
.row{display:grid;gap:8px;margin-top:8px}
.r3{grid-template-columns:1fr 1fr 1fr}
.r2{grid-template-columns:1fr 1fr}
button{border:0;border-radius:12px;padding:16px 4px;font-weight:700;font-size:15px;color:#fff;
background:#1d3a44;font-family:inherit;-webkit-user-select:none;user-select:none;touch-action:none}
button.stop{background:#7a2626;font-size:17px}
button.warn{background:#5d2323}
button.grey{background:#1a2126;padding:13px 4px}
button.on{background:#39d0c0;color:#04231f}
button:active{filter:brightness(1.35)}
</style></head><body>
<div class=hdr><span>ПУЛЬТ · Wi-Fi</span><span id=link>нет данных</span></div>
<div class=cells>
<div class="cell big"><div class=t><span>L, мм</span><span>перемещение</span></div><div class=v id=L>&mdash;</div></div>
<div class=cell><div class=t><span>F, Н</span><span>сила</span></div><div class=v id=F>&mdash;</div></div>
<div class=cell><div class=t><span>D, %</span><span>деформация</span></div><div class=v id=D>&mdash;</div></div>
</div>
<div class="row r3">
<button data-move=5>&#9650; ВВЕРХ</button>
<button class=stop id=bStop>&#9632; СТОП</button>
<button data-move=-5>&#9660; ВНИЗ</button>
</div>
<div class="row r2">
<button class=grey id=bStart>ПУСК</button>
<button class=grey id=bStopTest>СТОП ТЕСТА</button>
<button class=grey id=bZero>ВОЗВРАТ К 0</button>
<button class=warn id=bCal>ОБНУЛИТЬ F L D</button>
<button class=grey id=bForce>СЛЕЖЕНИЕ F</button>
</div>
<script>
var link=document.getElementById('link'),guard=null,heartbeat=null,currentDir=0;
var fBtn=document.getElementById('bForce'),forceOn=false;
function cmd(p){return fetch(p,{cache:'no-store'}).catch(function(){});}
// Один heartbeat в полёте: иначе запросы копятся в очереди ESP и STOP
// при отпускании ждёт за ними — шток едет лишние миллиметры.
function beat(){
  if(!currentDir)return;
  cmd('/hw?c='+currentDir).then(function(){
    if(currentDir)heartbeat=setTimeout(beat,120);
  });
}
function release(){
  clearTimeout(guard);guard=null;clearTimeout(heartbeat);heartbeat=null;
  currentDir=0;cmd('/hw?c=0');
}
function hold(d){
  release();currentDir=d;cmd('/hw?c='+d);
  heartbeat=setTimeout(beat,120);
  guard=setTimeout(release,20000);
}
Array.prototype.forEach.call(document.querySelectorAll('[data-move]'),function(b){
  var d=b.getAttribute('data-move');
  b.addEventListener('pointerdown',function(e){e.preventDefault();hold(d);});
  ['pointerup','pointercancel','pointerleave'].forEach(function(ev){b.addEventListener(ev,release);});
});
document.getElementById('bStop').onclick=release;
document.getElementById('bStart').onclick=function(){cmd('/test?c=1');};
document.getElementById('bStopTest').onclick=function(){cmd('/test?c=0');};
document.getElementById('bZero').onclick=function(){release();cmd('/zero');};
document.getElementById('bCal').onclick=function(){cmd('/cal');};
// Слежение за силой: включается на ESP, страница только показывает состояние.
fBtn.onclick=function(){
  var v=!forceOn;forceOn=v;fBtn.classList.toggle('on',v);
  cmd('/force?c='+(v?1:0));
};
function forceState(t){
  var p=t.trim().split(' ');
  var v=p[0]==='live'&&p[4]==='1';
  if(v!==forceOn){forceOn=v;fBtn.classList.toggle('on',v);}
}
window.addEventListener('blur',release);
document.addEventListener('visibilitychange',function(){if(document.hidden)release();});
function show(t){
  var p=t.trim().split(' ');
  if(p[0]!=='live'){
    link.textContent='нет телеметрии';link.style.color='#d9534f';
    return;
  }
  link.textContent='связь';link.style.color='#39d0c0';
  forceState(t);
  document.getElementById('L').textContent=(+p[1]).toFixed(3);
  document.getElementById('F').textContent=(+p[2]).toFixed(3);
  document.getElementById('D').textContent=(+p[3]).toFixed(3);
}
function poll(){
  fetch('/data',{cache:'no-store'}).then(function(r){return r.text();})
    .then(show).catch(function(){
      link.textContent='нет связи с ESP';link.style.color='#d9534f';
    }).then(function(){setTimeout(poll,400);});
}
poll();
</script></body></html>)HTML";

// Тело ответа пишем порциями и между ними добираем байты с шины и продлеваем
// сторож движения. Иначе client.print() на медленном телефоне блокирует цикл
// на всё время отправки страницы, шина теряет кадры, а сторож успевает дать
// СТОП прямо во время слежения.
//
// Жёсткий дедлайн обязателен: если клиент оборвал соединение или перестал
// читать, availableForWrite() навсегда 0 и без таймаута цикл висит вечно.
// На железе это ловилось: ICMP идёт, а TCP не принимается — модуль мёртв
// до перезагрузки по питанию.
#define HTTP_SEND_TIMEOUT_MS 3000UL

bool writeBody(WiFiClient &client, const char *data, size_t len) {
  size_t sent = 0;
  uint32_t started = millis();
  while (sent < len) {
    if (!client.connected()) return false;
    if ((uint32_t)(millis() - started) >= HTTP_SEND_TIMEOUT_MS) {
      Serial1.println("http: клиент не читает, ответ оборван");
      client.stop();
      return false;
    }
    int room = client.availableForWrite();
    if (room <= 0) {
      pumpBus();
      serviceMotionWatchdog();
      serviceWebSocket();  // команды по WS не ждут медленного HTTP-клиента
      delay(1);
      continue;
    }
    size_t chunk = (size_t)room;
    if (chunk > len - sent) chunk = len - sent;
    if (chunk > 256) chunk = 256;
    client.write((const uint8_t *)data + sent, chunk);
    sent += chunk;
    pumpBus();
    serviceMotionWatchdog();
    serviceWebSocket();
  }
  return true;
}

void sendHeaders(WiFiClient &client, const char *contentType, size_t len) {
  char head[192];
  int n = snprintf(head, sizeof head,
                   "HTTP/1.1 200 OK\r\nContent-Type: %s\r\n"
                   "Cache-Control: no-store\r\nContent-Length: %lu\r\n"
                   "Connection: close\r\n\r\n",
                   contentType, (unsigned long)len);
  if (n > 0) writeBody(client, head, (size_t)n);
}

// Нажатие = ход, отпускание = СТОП: без JS-события кнопка шлёт одну команду.
void sendText(WiFiClient &client, const String &body) {
  sendHeaders(client, "text/plain; charset=utf-8", body.length());
  writeBody(client, body.c_str(), body.length());
}

void sendPage(WiFiClient &client) {
  size_t len = strlen_P(PAGE);
  sendHeaders(client, "text/html; charset=utf-8", len);
  char chunk[257];
  size_t off = 0;
  while (off < len) {
    size_t n = len - off;
    if (n > sizeof(chunk) - 1) n = sizeof(chunk) - 1;
    memcpy_P(chunk, PAGE + off, n);
    chunk[n] = '\0';
    if (!writeBody(client, chunk, n)) return;  // клиент отвалился
    off += n;
  }
}

// Значение параметра c= из строки запроса (для /hw и /test).
int paramC(const String &req) {
  int p = req.indexOf("c=");
  return (p > 0) ? req.substring(p + 2).toInt() : 0;
}

// Скорость из параметра s= для /hw, мм/с: 0..предел из настроек пульта.
// Без s= или с нечисловым значением — скорость кнопок MOVE_SPEED.
float paramSpeed(const String &req) {
  int p = req.indexOf("s=");
  if (p < 0) return (float)MOVE_SPEED;
  String val = req.substring(p + 2);
  char c = val.length() ? val[0] : '\0';
  if (!(isDigit((unsigned char)c) || c == '-' || c == '+' || c == '.'))
    return (float)MOVE_SPEED;
  float v = val.toFloat();  // берёт ведущее число, хвост не важен
  if (v < 0.0f) v = 0.0f;
  float limit = motionSpeedLimit();
  return (v > limit) ? limit : v;
}

// Общий обработчик команд: его используют и HTTP (резерв), и WebSocket.
// Возвращает true и кладёт ответ в out, если путь известен; false — это
// запрос страницы пульта по HTTP.
bool handleCommand(const String &req, String &out) {
  if (req.startsWith("GET /hw")) {
    int value = paramC(req);
    float speed = paramSpeed(req);
    // Ручной ход и «стоп» не выключают слежение за силой: на время ручного
    // хода оно уступает, а после «стоп» сразу продолжает следить.
    forceYield("ручной ход");
    if (value == 0 || speed <= 0.0f) {
      stopMotionWatchdog();
      out = "stop";
    } else {
      refreshMotionWatchdog(value > 0 ? 1 : -1, speed);
      out = (value > 0) ? "up" : "down";
    }
    return true;
  }
  if (req.startsWith("GET /test")) {
    bool on = paramC(req) != 0;
    if (!on) stopMotionWatchdog();
    send_cmd(on ? NE_CMD_START_TEST : NE_CMD_STOP_TEST);
    out = on ? "start" : "stop";
    return true;
  }
  if (req.startsWith("GET /zero")) {
    forceYield("возврат к 0");
    stopMotionWatchdog();
    send_target(0.0);
    forceZeroing = true;      // пока шток едет к нулю, свой ход не запускаем
    forceZeroStart = millis();
    out = "zero";
    return true;
  }
  if (req.startsWith("GET /cal")) {
    forceYield("обнуление");
    stopMotionWatchdog();
    send_zero();
    out = "zeroed";
    return true;
  }
  if (req.startsWith("GET /force")) {
    // /force — состояние, /force?c=1 — включить, /force?c=0 — выключить.
    // /force?d=1|-1 — куда ехать при F > нуля (1 — вверх), без перепрошивки.
    // /force?s=N — фиксированная скорость слежения, мм/с; s=0 — снова по силе.
    int dp = req.indexOf("d=");
    if (dp > 0) {
      int v = req.substring(dp + 2).toInt();
      if (v != 0) forcePosDirection = (v > 0) ? 1 : -1;
    }
    int sp = req.indexOf("s=");
    if (sp > 0) {
      float v = req.substring(sp + 2).toFloat();
      if (v >= 0.0f && v <= 50.0f) forceSpeed = v;
    }
    // /force?reset=1 — сбросить пик силы и счётчики.
    if (req.indexOf("reset=1") > 0) resetStats();
    // /force?z=1 — заново взять ноль силы по текущему F. Нужен, если датчик
    // ушёл в стороне быстрее, чем ноль успевает подтянуться (дрейф > 0.3 мН/с).
    if (req.indexOf("z=1") > 0) {
      forceHaveBaseline = false;
      forceBaselineAcc = 0.0f;
      forceBaselineCount = 0;
      forceSmoothValid = false;
      forceWinCount = 0;
      forceQuiet = false;
      Serial1.println("сила: ноль пересчитан по текущему F");
    }
    if (req.indexOf("c=") < 0) {
      String body = forceMode ? "on " : "off ";
      body += (forcePosDirection > 0) ? "1" : "-1";
      body += " ";
      body += (forceSpeed > 0.0f) ? ("s=" + String(forceSpeed, 1))
                                  : String("s=auto");
      out = body;
    } else if (paramC(req) != 0) {
      forceOn();
      Serial1.println("сила: режим включён");
      out = "on";
    } else {
      forceOff("с страницы");
      out = "off";
    }
    return true;
  }
  if (req.startsWith("GET /stats")) {
    // Всё для теста на стенде: период телеметрии, шум, пик силы, счётчики.
    // Буфер с запасом: если строка со всеми счётчиками не влезает, snprintf
    // молча обрежет её, и тест прочитает половину полей.
    char body[1024];
    float noise = 0.0f;
    if (readValid) noise = fabs(readF - forceBaseline);
    snprintf(body, sizeof body,
             "tm_frames %lu\ntm_update_ms %lu\ntm_period_ms %lu\n"
             "bad_values %lu\n"
             "L %.4f\nF %.4f\nD %.4f\nbaseline %.4f\nnoise %.4f\n"
             "delta %.4f\nspan_N %.4f\nquiet %d\n"
             "peak_N %.4f\npeak_age_ms %lu\nfull_N %.4f\n"
             "speed_min %.1f\nspeed_max %.1f\nsent_speed %.1f\n"
             "move_speed_max %.1f\nhw_max_speed %.1f\n"
             "machine_type %u\nmachine_name %s\n"
             "runs %lu\nstops %lu\nspeed_max_hits %lu\n"
             "mode %d\ndir %d\n"
             "impact %d\nimpact_armed %d\nwait_rest %d\n"
    "ws_active %d\nws_tx %lu\nws_dropped %lu\n",
             (unsigned long)tmFrames, (unsigned long)tmFreshPeriodMs,
             (unsigned long)tmPeriodMs,
             (unsigned long)badValueCount,
             readL, readF, readD, forceBaseline, noise,
             forceDeltaN, forceSpanN, forceQuiet ? 1 : 0,
             forcePeakN,
             forcePeakValid ? (unsigned long)(millis() - forcePeakStamp) : 0UL,
             FORCE_FULL_N, FORCE_SPEED_MIN, FORCE_SPEED_MAX, forceSentSpeed,
             motionSpeedLimit(), hwMaxSpeed,
             (unsigned)hwMachineType, machineTypeName(hwMachineType),
             (unsigned long)forceRunCount, (unsigned long)forceStopCount,
             (unsigned long)forceMaxSpeedHit,
             forceMode ? 1 : 0, forceDir,
             forceImpact ? 1 : 0, forceImpactArmed ? 1 : 0,
             forceWaitRest ? 1 : 0,
             wsActive ? 1 : 0, (unsigned long)wsTxFrames,
             (unsigned long)wsDropped);
    out = body;
    return true;
  }
  if (req.startsWith("GET /speed")) {
    // Предел скорости /hw, мм/с: из настроек пульта или запасные 25.
    char body[16];
    snprintf(body, sizeof body, "%.1f", motionSpeedLimit());
    out = body;
    return true;
  }
  if (req.startsWith("GET /data")) {
    char body[48];
    if (readValid && (unsigned long)(millis() - readStamp) < 2000)
      snprintf(body, sizeof body, "live %.3f %.3f %.3f %d",
               readL, readF, readD, forceMode ? 1 : 0);
    else
      strcpy(body, "stale");
    out = body;
    return true;
  }
  if (req.startsWith("GET /machine")) {
    // Тип машины для экрана смартфона: код и имя, например «1 гидра».
    char body[32];
    snprintf(body, sizeof body, "%u %s", (unsigned)hwMachineType,
             machineTypeName(hwMachineType));
    out = body;
    return true;
  }
  if (req.startsWith("GET /ip")) {
    String body = "AP:  " + WiFi.softAPIP().toString() + "\n";
    body += "STA: " + (WiFi.status() == WL_CONNECTED
                           ? WiFi.localIP().toString()
                           : String("нет связи")) + "\n";
    body += "мост: порт " + String(BRIDGE_PORT);
    out = body;
    return true;
  }
  return false;
}

void handleHttpRequest(WiFiClient &client, const String &req) {
  String out;
  if (handleCommand(req, out)) sendText(client, out);
  else sendPage(client);
}

// --- WebSocket: порт 81 ----------------------------------------------------
// Сервер минимальный, без внешних библиотек: только Upgrade, текстовые
// кадры, ping/pong и close. Один клиент — телефон; HTTP на 80 не занят им
// и остаётся резервом.
void wsStopClient() {
  if (wsClient) wsClient.stop();
  wsActive = false;
  wsHandshaking = false;
  wsHandshakeLen = 0;
  wsRxLen = 0;
}

bool wsSendFrame(uint8_t opcode, const uint8_t *data, size_t len) {
  if (!wsActive || !wsClient.connected()) return false;
  if (len > 65000) return false;
  uint8_t head[4];
  size_t h = 0;
  head[h++] = (uint8_t)(0x80 | (opcode & 0x0F));
  if (len < 126) {
    head[h++] = (uint8_t)len;
  } else {
    head[h++] = 126;
    head[h++] = (uint8_t)(len >> 8);
    head[h++] = (uint8_t)(len & 0xFF);
  }
  // Неблокирующе: если буфер сокета полон, кадр отбрасывается.
  if (wsClient.availableForWrite() < h + len) return false;
  wsClient.write(head, h);
  if (len) wsClient.write(data, len);
  return true;
}

bool wsSendText(const char *s) {
  return wsSendFrame(0x1, (const uint8_t *)s, strlen(s));
}

// Сразу отдать свежие L/F/D клиенту. Если буфер сокета занят, кадр
// пропускается: следующая телеметрия придёт через ~40 мс уже новее.
void wsBroadcastTelemetry() {
  if (!wsActive || !wsClient.connected()) return;
  char body[64];
  wsTmSeq++;
  snprintf(body, sizeof body, "live %.3f %.3f %.3f %d seq=%lu",
           readL, readF, readD, forceMode ? 1 : 0, (unsigned long)wsTmSeq);
  if (wsSendText(body)) wsTxFrames++;
  else wsDropped++;
}

void wsHandleCommand(const String &msg) {
  String m = msg;
  m.trim();
  if (!m.length()) return;
  String out = "err";
  if (m.startsWith("/")) {
    if (!handleCommand("GET " + m, out)) out = "err";
  } else if (m.startsWith("GET ")) {
    if (!handleCommand(m, out)) out = "err";
  }
  // Ответ не влез в буфер сокета — закрываем канал: телефон переподключится
  // и повторит команду по HTTP, иначе ответы на команды сдвинулись бы.
  if (!wsSendText(out.c_str())) wsStopClient();
}

void wsClose(uint16_t code) {
  uint8_t p[2] = { (uint8_t)(code >> 8), (uint8_t)code };
  wsSendFrame(0x8, p, 2);
  wsStopClient();
}

void wsParseFrames() {
  while (wsActive && wsRxLen >= 2) {
    uint8_t b0 = wsRx[0];
    uint8_t b1 = wsRx[1];
    bool fin = (b0 & 0x80) != 0;
    uint8_t opcode = b0 & 0x0F;
    bool masked = (b1 & 0x80) != 0;
    uint32_t plen = b1 & 0x7F;
    uint16_t pos = 2;
    if (plen == 126) {
      if (wsRxLen < 4) return;
      plen = ((uint32_t)wsRx[2] << 8) | wsRx[3];
      pos = 4;
    } else if (plen == 127) {
      wsClose(1009);
      return;
    }
    if (!masked) {  // кадры клиента обязаны быть замаскированы
      wsClose(1002);
      return;
    }
    if (plen > WS_MAX_PAYLOAD) {
      wsClose(1009);
      return;
    }
    if ((uint32_t)wsRxLen < (uint32_t)pos + 4u + plen) return;
    uint8_t mask[4] = { wsRx[pos], wsRx[pos + 1], wsRx[pos + 2], wsRx[pos + 3] };
    pos += 4;
    uint8_t payload[WS_MAX_PAYLOAD + 1];
    for (uint32_t i = 0; i < plen; i++) payload[i] = wsRx[pos + i] ^ mask[i & 3];
    payload[plen] = 0;
    uint16_t total = (uint16_t)(pos + plen);
    memmove(wsRx, wsRx + total, wsRxLen - total);
    wsRxLen = (uint16_t)(wsRxLen - total);
    if (!fin) {
      wsClose(1003);
      return;
    }
    if (opcode == 0x8) {
      wsSendFrame(0x8, payload, 0);
      wsStopClient();
      return;
    }
    if (opcode == 0x9) {
      wsSendFrame(0xA, payload, plen);
      continue;
    }
    if (opcode == 0xA) continue;
    if (opcode == 0x1) {
      String msg;
      msg.reserve(plen);
      for (uint32_t i = 0; i < plen; i++) msg += (char)payload[i];
      wsHandleCommand(msg);
    }
  }
}

void wsRejectHandshake() {
  wsClient.print("HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n");
  wsStopClient();
}

void wsHandleHandshake() {
  String req(wsHandshake);
  int kp = req.indexOf("Sec-WebSocket-Key:");
  if (!req.startsWith("GET ") || kp < 0 || req.indexOf("Upgrade:") < 0) {
    wsRejectHandshake();
    return;
  }
  int ks = kp + (int)strlen("Sec-WebSocket-Key:");
  int ke = req.indexOf("\r\n", ks);
  String key = req.substring(ks, ke < 0 ? req.length() : ke);
  key.trim();
  if (!key.length()) {
    wsRejectHandshake();
    return;
  }
  uint8_t hash[20];
  sha1(key + String(WS_GUID), hash);
  String accept = base64::encode(hash, 20, false);
  String resp = "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Accept: " + accept + "\r\n\r\n";
  wsClient.write((const uint8_t *)resp.c_str(), resp.length());
  wsActive = true;
  wsHandshaking = false;
  wsHandshakeLen = 0;
  wsRxLen = 0;
  wsLastPing = millis();
  wsLastSeen = millis();
  forceMachineTypeCheck();
  Serial1.println("ws: клиент подключён");
  if (readValid && (unsigned long)(millis() - readStamp) < 2000)
    wsBroadcastTelemetry();
}

void serviceWebSocket() {
  // Новый клиент (телефон переподключился) важнее старого: иначе показания
  // ждали бы таймаута мёртвого соединения.
  WiFiClient next = wsServer.available();
  if (next) {
    if (wsActive || wsHandshaking) {
      Serial1.println("ws: новый клиент, старый закрыт");
      wsStopClient();
    }
    wsClient = next;
    wsClient.setNoDelay(true);
    wsHandshaking = true;
    wsHandshakeLen = 0;
    wsHandshakeStarted = millis();
    wsLastSeen = millis();
  }
  if (wsActive) {
    if (!wsClient.connected()) {
      Serial1.println("ws: клиент отключился");
      wsStopClient();
      return;
    }
    while (wsClient.available() && wsRxLen < WS_RX_SIZE) {
      int v = wsClient.read();
      if (v < 0) break;
      wsRx[wsRxLen++] = (uint8_t)v;
      wsLastSeen = millis();
    }
    wsParseFrames();
    if (!wsActive) return;
    if (wsRxLen >= WS_RX_SIZE) {  // кадр не разобран и буфер полон — мусор
      wsClose(1009);
      return;
    }
    uint32_t now = millis();
    if ((uint32_t)(now - wsLastPing) >= WS_PING_MS) {
      wsLastPing = now;
      wsSendFrame(0x9, NULL, 0);
    }
    if ((uint32_t)(now - wsLastSeen) >= WS_CLIENT_TIMEOUT_MS) {
      Serial1.println("ws: таймаут клиента");
      wsStopClient();
    }
    return;
  }
  if (!wsHandshaking) return;
  if (!wsClient.connected()) {
    wsStopClient();
    return;
  }
  while (wsClient.available() && wsHandshakeLen < sizeof(wsHandshake) - 1) {
    int v = wsClient.read();
    if (v < 0) break;
    wsHandshake[wsHandshakeLen++] = (char)v;
    if (wsHandshakeLen >= 4 &&
        wsHandshake[wsHandshakeLen - 4] == '\r' &&
        wsHandshake[wsHandshakeLen - 3] == '\n' &&
        wsHandshake[wsHandshakeLen - 2] == '\r' &&
        wsHandshake[wsHandshakeLen - 1] == '\n') {
      wsHandshake[wsHandshakeLen] = '\0';
      wsHandleHandshake();
      return;
    }
  }
  if ((uint32_t)(millis() - wsHandshakeStarted) >= WS_HANDSHAKE_TIMEOUT_MS ||
      wsHandshakeLen >= sizeof(wsHandshake) - 1) {
    wsStopClient();
  }
}

void resetHttpClient() {
  if (httpClient) httpClient.stop();
  httpRequestLen = 0;
  httpRequest[0] = '\0';
}

bool httpRequestComplete() {
  return httpRequestLen >= 4 &&
         httpRequest[httpRequestLen - 4] == '\r' &&
         httpRequest[httpRequestLen - 3] == '\n' &&
         httpRequest[httpRequestLen - 2] == '\r' &&
         httpRequest[httpRequestLen - 1] == '\n';
}

void serviceHttp() {
  if (!httpClient.connected()) {  // у по умолчанию созданного клиента connected() == false
    resetHttpClient();
    WiFiClient c = httpServer.available();
    if (c) {
      httpClient = c;
      httpClient.setNoDelay(true);
      httpRequestStarted = millis();
      forceMachineTypeCheck();  // новый клиент — уточнить тип машины
    }
    return;
  }

  while (httpClient.available() && httpRequestLen < sizeof(httpRequest) - 1) {
    httpRequest[httpRequestLen++] = (char)httpClient.read();
    httpRequest[httpRequestLen] = '\0';
    if (httpRequestComplete()) {
      handleHttpRequest(httpClient, String(httpRequest));
      resetHttpClient();
      return;
    }
  }

  if (httpRequestLen >= sizeof(httpRequest) - 1 ||
      (uint32_t)(millis() - httpRequestStarted) >= HTTP_REQUEST_TIMEOUT_MS) {
    resetHttpClient();
  }
}

void serviceWifiReconnect() {
  if (sta_ssid[0] == '\0' || WiFi.status() == WL_CONNECTED) return;
  if ((int32_t)(millis() - nextStaReconnect) < 0) return;

  WiFi.disconnect();
  WiFi.begin(sta_ssid, sta_pass);
  nextStaReconnect = millis() + STA_RECONNECT_INTERVAL_MS;
  Serial1.println("STA reconnect...");
}

// --- мост и цикл ----------------------------------------------------
void setup() {
  Serial.begin(LINK_BAUD);   // UART0 -> шина
  Serial1.begin(LOG_BAUD);   // GPIO2 -> лог на второй USB-TTL


  WiFi.mode(WIFI_AP_STA);
  // Без modem sleep: с ним ответ на HTTP-запрос ждёт до следующего окна
  // пробуждения радиомодуля — это и была основная задержка кнопок.
  WiFi.setSleepMode(WIFI_NONE_SLEEP);
  WiFi.softAP(ap_ssid, ap_pass, 1, 0, 6);
  Serial1.print("AP готов, http://");
  Serial1.print(WiFi.softAPIP());
  Serial1.println();

  if (sta_ssid[0] != '\0') {
    WiFi.begin(sta_ssid, sta_pass);
    Serial1.print("подключение к ");
    Serial1.println(sta_ssid);
    nextStaReconnect = millis() + STA_RECONNECT_INTERVAL_MS;
  }

  httpServer.setNoDelay(true);
  httpServer.begin();
  wsServer.setNoDelay(true);
  wsServer.begin();
  bridgeServer.setNoDelay(true);
  bridgeServer.begin();
  Serial1.println("HTTP 80, WS 81, мост 5000 готовы");
}

void loop() {
  serviceMotionWatchdog();
  serviceWifiReconnect();

  // Обрыв клиента моста: остановить движение, начатое TCP-командой.
  if (bridgeActive && !bridge.connected()) {
    Serial1.println("мост: клиент отключился");
    bool wasTcpMotion = tcpMotionActive;
    tcpMotionActive = false;
    tcpFrameLen = 0;
    bridge.stop();
    bridgeActive = false;
    stopMotionWatchdog();
    if (wasTcpMotion) send_cmd(NE_CMD_STOP_PISTON);
    if (forceOffByTcp) {
      forceOffByTcp = false;
      forceOn();
      Serial1.println("сила: режим включён после TCP-клиента");
    }
  }

  // Новый клиент моста (один за раз: шина всё равно полудуплексная).
  if (!bridgeActive) {
    WiFiClient c = bridgeServer.available();
    if (c) {
      bridge.stop();  // старый клиент, если он был
      bridge = c;
      bridge.setNoDelay(true);
      bridgeActive = true;
      tcpMotionActive = false;
      tcpFrameLen = 0;
      if (forceMode) forceOffByTcp = true;
      forceOff("подключён TCP-клиент");  // с ПК управляет клиент, не ESP
      forceMachineTypeCheck();           // уточнить тип машины
      Serial1.println("мост: клиент подключён");
    }
  }

  if (bridgeActive && bridge.connected()) {
    pumpBus();

    int avail = bridge.available();
    if (avail > 0) {
      uint8_t buf[128];
      int n = bridge.read(buf, avail > (int)sizeof(buf) ? (int)sizeof(buf) : avail);
      if (n > 0) {
        for (int i = 0; i < n; i++) parseTcpByte(buf[i]);
        waitBusIdle(WIFI_CMD_BUS_QUIET_MS, WIFI_CMD_BUS_MAX_MS);
        Serial.write(buf, (size_t)n);
        Serial.flush();
        Serial1.printf("-> bus %d байт\n", n);
      }
    }

    return;  // пока идёт сессия с ПК, HTTP не обслуживаем
  }

  pumpBus();
  // WebSocket (push L/F/D и команды) — первым после шины: HTTP-ответ
  // медленному клиенту не должен задерживать обратную связь.
  serviceWebSocket();

  serviceHwMaxSpeed();
  serviceMachineType();  // тип машины (гидра/механика/РГМ) — для экрана телефона
  serviceForce();
  serviceHttp();
}
