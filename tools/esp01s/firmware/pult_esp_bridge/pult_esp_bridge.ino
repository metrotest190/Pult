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
 * Programming: GPIO0 замкнуть на GND, подать питание, прошить esptool.
 * После прошивки GPIO0 от GND отсоединить.
 */

#include <ESP8266WiFi.h>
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
#define BRIDGE_PORT 5000
#define LINK_BAUD   115200               // скорость USART1 пульта
#define LOG_BAUD    74880                // GPIO2, второй USB-TTL

WiFiServer httpServer(HTTP_PORT);
WiFiServer bridgeServer(BRIDGE_PORT);
WiFiClient bridge;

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
  uint8_t buf[32];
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
  Serial.flush();

  Serial1.print("TX ");  // GPIO2, 74880 - отладка
  for (size_t i = 0; i < n; i++) Serial1.printf("%02X", buf[i]);
  Serial1.println();
}

// --- телеметрия с шины ---------------------------------------------
// Пульт сам шлёт TM_SYNC_CHANNELS несколько раз в секунду; разбираем те же
// каналы, что показывает pult_ui: L (перемещение), F (сила), D (деформация).
float readL = 0.0f, readF = 0.0f, readD = 0.0f;
bool readValid = false;
unsigned long readStamp = 0;

uint8_t frameBuf[200];  // шапка 10 + данные до 185 + CRC 4
uint16_t frameLen = 0;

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

void handleFrame(uint32_t cmd, const uint8_t *d, uint16_t len) {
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
      if (type == 0x01) readL = f32be(d + off);
      else if (type == 0x02) readF = f32be(d + off);
      else if (type == 0x03) readD = f32be(d + off);
    }
    off += size * chanLen;
  }
  readValid = true;
  readStamp = millis();
}

void parseByte(uint8_t b) {
  if (frameLen == 0 && b != 0xA5) return;
  if (frameLen == 1 && b != 0x5A) {  // стартовое слово не сложилось
    frameLen = (b == 0xA5) ? 1 : 0;
    return;
  }
  frameBuf[frameLen++] = b;
  if (frameLen < 10) return;

  uint16_t ver = ((uint16_t)frameBuf[2] << 8) | frameBuf[3];
  uint16_t len = ((uint16_t)frameBuf[8] << 8) | frameBuf[9];
  if (ver == 0 || len > 185) {  // чужой формат шапки - начинаем заново
    frameLen = 0;
    return;
  }
  uint16_t total = 14 + len;
  if (frameLen < total) return;

  if (crc32_zlib(frameBuf, 10 + len) != u32be(frameBuf + 10 + len)) {
    frameLen = 0;
    return;
  }
  handleFrame(u32be(frameBuf + 4), frameBuf + 10, len);
  frameLen = 0;
}

// --- прозрачный мост TCP <-> UART ---------------------------------

// Прочитать шину целиком: байты уходят в сокет (если клиент есть) и
// разбираются как кадры. Вызывается и при HTTP, чтобы телеметрия не терялась.
void pumpBus() {
  while (Serial.available()) {
    uint8_t b = (uint8_t)Serial.read();
    if (bridge) bridge.write(b);
    parseByte(b);
  }
}

// Дождаться паузы на шине перед своей передачей, иначе кадр наложится
// на кадр пульта (он тоже мастер на линии). quiet_ms тишины или max_ms
// ожидания; байты шины при этом не теряются.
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
//   скорость всегда MOVE_SPEED.
void send_target(double target) {
  uint8_t data[16];
  put_f64(data, target);
  put_f64(data + 8, MOVE_SPEED);
  waitBusIdle(4, 25);
  ne_send(NE_CMD_SET_CONST_DISPLACEMENT_MODE, data, 16);
}

void send_cmd(uint32_t cmd) {
  waitBusIdle(4, 25);
  ne_send(cmd, NULL, 0);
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
</div>
<script>
var link=document.getElementById('link'),guard=null;
function cmd(p){fetch(p,{cache:'no-store'}).catch(function(){});}
function release(){clearTimeout(guard);guard=null;cmd('/hw?c=0');}
function hold(d){cmd('/hw?c='+d);clearTimeout(guard);guard=setTimeout(release,20000);}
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
window.addEventListener('blur',release);
document.addEventListener('visibilitychange',function(){if(document.hidden)release();});
function show(t){
  var p=t.trim().split(' ');
  if(p[0]!=='live'){
    link.textContent='нет телеметрии';link.style.color='#d9534f';
    return;
  }
  link.textContent='связь';link.style.color='#39d0c0';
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

// Нажатие = ход, отпускание = СТОП: без JS-события кнопка шлёт одну команду.
void sendText(WiFiClient &client, const String &body) {
  client.print("HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n");
  client.print("Cache-Control: no-store\r\nContent-Length: " + String(body.length()) + "\r\n");
  client.print("Connection: close\r\n\r\n");
  client.print(body);
}

void sendPage(WiFiClient &client) {
  client.print("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n");
  client.print("Cache-Control: no-store\r\nContent-Length: " + String(strlen_P(PAGE)) + "\r\n");
  client.print("Connection: close\r\n\r\n");
  client.print(FPSTR(PAGE));
}

// Значение параметра c= из строки запроса (для /hw и /test).
int paramC(const String &req) {
  int p = req.indexOf("c=");
  return (p > 0) ? req.substring(p + 2).toInt() : 0;
}

void handleHttp(WiFiClient &client) {
  client.setNoDelay(true);  // без Nagle: ответ уходит сразу, а не через 200 мс
  // Читаем запрос до пустой строки и сразу действуем: каждая лишняя
  // миллисекунда здесь - задержка кнопки СТОП. Если заголовок не пришёл
  // за 300 мс, работаем с тем, что есть.
  // Ждём до 1 с: при плохом Wi-Fi первые байты запроса приходят позже.
  // Команду это не тормозит — как только пришла пустая строка, выходим.
  String req;
  unsigned long start = millis();
  while (millis() - start < 1000 && req.indexOf("\r\n\r\n") < 0) {
    int avail = client.available();
    if (avail > 0) {
      while (avail-- > 0 && client.available()) req += (char)client.read();
    } else {
      delay(1);
    }
  }
  if (req.length() == 0) return;

  if (req.startsWith("GET /hw")) {
    int value = paramC(req);
    if (value == 0) {
      send_cmd(NE_CMD_STOP_PISTON);
      sendText(client, "stop");
    } else {
      send_target(value > 0 ? -DBL_MAX : DBL_MAX);
      sendText(client, value > 0 ? "up" : "down");
    }
  } else if (req.startsWith("GET /test")) {
    bool on = paramC(req) != 0;
    send_cmd(on ? NE_CMD_START_TEST : NE_CMD_STOP_TEST);
    sendText(client, on ? "start" : "stop");
  } else if (req.startsWith("GET /zero")) {
    send_target(0.0);
    sendText(client, "zero");
  } else if (req.startsWith("GET /cal")) {
    send_zero();
    sendText(client, "zeroed");
  } else if (req.startsWith("GET /data")) {
    char body[48];
    if (readValid && (unsigned long)(millis() - readStamp) < 2000)
      snprintf(body, sizeof body, "live %.3f %.3f %.3f", readL, readF, readD);
    else
      strcpy(body, "stale");
    sendText(client, body);
  } else if (req.startsWith("GET /ip")) {
    String body = "AP:  " + WiFi.softAPIP().toString() + "\n";
    body += "STA: " + (WiFi.status() == WL_CONNECTED
                           ? WiFi.localIP().toString()
                           : String("нет связи")) + "\n";
    body += "мост: порт " + String(BRIDGE_PORT);
    sendText(client, body);
  } else {
    sendPage(client);
  }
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
    for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) {
      delay(500);
      Serial1.print(".");
    }
    Serial1.println();
    if (WiFi.status() == WL_CONNECTED) {
      Serial1.print("STA ok, http://");
      Serial1.print(WiFi.localIP());
      Serial1.print("  мост tcp ");
      Serial1.println(BRIDGE_PORT);
    } else {
      Serial1.println("STA НЕ ПОДКЛЮЧЕНО: проверь SSID, пароль и что сеть 2.4 ГГц");
    }
  }

  httpServer.setNoDelay(true);
  httpServer.begin();
  bridgeServer.setNoDelay(true);
  bridgeServer.begin();
  Serial1.println("HTTP 80 готов, мост 5000 готов");
}

void loop() {
  // Новый клиент моста (один за раз: шина всё равно полудуплексная).
  if (!bridge || !bridge.connected()) {
    WiFiClient c = bridgeServer.available();
    if (c) {
      bridge.stop();  // старый клиент, если он был
      bridge = c;
      bridge.setNoDelay(true);
      Serial1.println("мост: клиент подключён");
    }
  }

  if (bridge && bridge.connected()) {
    pumpBus();

    int avail = bridge.available();
    if (avail > 0) {
      uint8_t buf[128];
      int n = bridge.read(buf, avail > (int)sizeof(buf) ? (int)sizeof(buf) : avail);
      if (n > 0) {
        waitBusIdle(4, 25);
        Serial.write(buf, (size_t)n);
        Serial.flush();
        Serial1.printf("-> bus %d байт\n", n);
      }
    }

    if (!bridge.connected()) {
      Serial1.println("мост: клиент отключился");
      bridge.stop();
    }
    return;  // пока идёт сессия с ПК, HTTP не обслуживаем
  }

  pumpBus();

  WiFiClient client = httpServer.available();
  if (client) {
    handleHttp(client);
    client.stop();
  }
}
