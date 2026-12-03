/*
 * wifi_check.ino - диагностика Wi-Fi для ESP-01S.
 *
 * Печатает в UART0 (COM6, 115200): список видимых сетей с каналом и RSSI,
 * затем состояние подключения к sta_ssid и полученный адрес раз в 5 секунд.
 * Нужен, чтобы понять, видит ли модуль нужную сеть и проходит ли пароль,
 * когда ПК не может достучаться до него по сети.
 *
 * Прошивается вместо pult_esp_bridge; после диагностики вернуть мост:
 *   arduino-cli compile --fqbn esp8266:esp8266:generic:eesz=1M \
 *       --output-dir build/esp_bridge tools/esp01s/firmware/pult_esp_bridge
 *   python -m esptool --chip esp8266 -p COM6 -b 115200 --connect-attempts 20 \
 *       write-flash 0x0 build/esp_bridge/pult_esp_bridge.ino.bin
 */

#include <ESP8266WiFi.h>

const char *sta_ssid = "MT-18-JOB";
const char *sta_pass = "888855552222";

void reportScan() {
  int n = WiFi.scanNetworks();
  Serial.printf("найдено сетей: %d\n", n);
  if (n <= 0) return;
  for (int i = 0; i < n; i++) {
    Serial.printf("  ch=%2d rssi=%4d %-20s %s%s\n",
                  WiFi.channel(i), WiFi.RSSI(i), WiFi.SSID(i).c_str(),
                  WiFi.encryptionType(i) == ENC_TYPE_NONE ? "open" : "enc",
                  WiFi.SSID(i) == sta_ssid ? "  <== цель" : "");
  }
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println("=== wifi_check ===");
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(sta_ssid, sta_pass);
  reportScan();
}

void loop() {
  static unsigned long last = 0;
  if (millis() - last >= 5000) {
    last = millis();
    wl_status_t st = WiFi.status();
    Serial.printf("status=%d (%s) ", (int)st,
                  st == WL_CONNECTED ? "connected" : "not connected");
    if (st == WL_CONNECTED) {
      Serial.printf("ip=%s gw=%s rssi=%d\n",
                    WiFi.localIP().toString().c_str(),
                    WiFi.gatewayIP().toString().c_str(), WiFi.RSSI());
    } else {
      Serial.println();
    }
  }
  delay(50);
}
