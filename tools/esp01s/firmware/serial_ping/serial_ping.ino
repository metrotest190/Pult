// serial_ping.ino - минимальный тест: жив ли скетч, идёт ли вывод в UART0
// и почему плата перезагружается. Ни Wi-Fi, ни второго UART - чистая проверка
// питания и запуска: если счётчик растёт 1,2,3..., перезагрузок нет.
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.print("=== serial_ping start, reset reason: ");
  Serial.print(ESP.getResetReason());
  Serial.println(" ===");
}

void loop() {
  static unsigned long n = 0;
  Serial.printf("PING %lu uptime %lu ms\n", ++n, millis());
  delay(1000);
}
