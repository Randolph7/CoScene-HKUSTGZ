#pragma once
#include <Arduino.h>
#include <Wire.h>
#include <Arduino_GFX_Library.h>
#include <TouchDrvCSTXXX.hpp>
#include <pin_config.h>
#include <esp_heap_caps.h>

// Pin map and initialization follow the Waveshare 2.16-inch examples.
Arduino_ESP32QSPI displayBus(LCD_CS, LCD_SCLK, LCD_SDIO0, LCD_SDIO1, LCD_SDIO2, LCD_SDIO3);
Arduino_CO5300 panel(&displayBus, LCD_RESET, 0, LCD_WIDTH, LCD_HEIGHT, 0, 0, 0, 0);
Arduino_Canvas screen(LCD_WIDTH, LCD_HEIGHT, &panel);
TouchDrvCST92xx touch;
bool touchReady = false;
volatile bool touchPending = false;

void IRAM_ATTR touchInterrupt() { touchPending = true; }

void centerText(int y, const String &text, uint16_t color = RGB565_WHITE, int size = 2) {
  screen.setTextSize(size);
  screen.setTextColor(color);
  screen.setCursor(max(20, (480 - int(text.length()) * 6 * size) / 2), y);
  screen.print(text);
}

void message(const String &text) {
  screen.fillScreen(RGB565_BLACK);
  centerText(70, "CoScene", RGB565_CYAN, 3);
  centerText(220, text, RGB565_WHITE, 1);
  screen.flush();
  Serial.println("[amoled] " + text);
}

bool beginBoard() {
  Serial.begin(115200);
  if (!psramFound()) {
    Serial.println("[amoled] PSRAM missing: compile with PSRAM=opi");
    return false;
  }
  // The 460800-byte canvas must be allocated from PSRAM.
  heap_caps_malloc_extmem_enable(4096);
  Wire.begin(IIC_SDA, IIC_SCL);
  if (!screen.begin()) {
    Serial.println("[amoled] display/canvas initialization failed");
    return false;
  }
  displayBus.beginWrite();
  displayBus.writeC8D8(0x36, 0xA0);
  displayBus.endWrite();
  panel.setBrightness(150);
  screen.setTextWrap(false);
  touch.setPins(TP_RST, TP_INT);
  touchReady = touch.begin(Wire, CST92XX_SLAVE_ADDRESS, IIC_SDA, IIC_SCL);
  if (touchReady) {
    touch.setMaxCoordinates(480, 480);
    touch.setSwapXY(true);
    touch.setMirrorXY(true, false);
    pinMode(TP_INT, INPUT_PULLUP);
    attachInterrupt(digitalPinToInterrupt(TP_INT), touchInterrupt, FALLING);
  }
  Serial.printf("[amoled] display 480x480, PSRAM %u bytes, touch %s\n",
                ESP.getPsramSize(), touchReady ? "OK" : "FAILED");
  return true;
}

bool readTap(int16_t &x, int16_t &y) {
  if (!touchReady) return false;
  noInterrupts();
  bool pending = touchPending;
  touchPending = false;
  interrupts();
  if (!pending) return false;
  // The vendor driver can return multiple points even if one is requested.
  int16_t xs[5] = {}, ys[5] = {};
  if (!touch.getPoint(xs, ys, 1)) return false;
  x = xs[0]; y = ys[0];
  return x >= 0 && x < 480 && y >= 0 && y < 480;
}

void hardwareTest() {
  static uint32_t lastDraw = 0;
  if (!lastDraw || millis() - lastDraw >= 2000) {
    lastDraw = millis();
    screen.fillScreen(RGB565_BLACK);
    centerText(65, "CoScene", RGB565_CYAN, 3);
    centerText(115, "AMOLED hardware test");
    screen.fillRect(105, 160, 90, 65, RGB565_RED);
    screen.fillRect(195, 160, 90, 65, RGB565_GREEN);
    screen.fillRect(285, 160, 90, 65, RGB565_BLUE);
    centerText(255, "480x480 / PSRAM OK");
    centerText(290, touchReady ? "Touch: tap the screen" : "Touch init FAILED",
               touchReady ? RGB565_WHITE : RGB565_RED);
    centerText(340, "Wi-Fi not configured", RGB565_YELLOW, 1);
    centerText(370, "Uptime " + String(millis() / 1000) + "s", RGB565_WHITE, 1);
    screen.flush();
    Serial.printf("[hwtest] alive %lus, free PSRAM %u\n", millis() / 1000, ESP.getFreePsram());
  }
  int16_t x, y;
  if (readTap(x, y)) {
    screen.fillCircle(x, y, 8, RGB565_YELLOW);
    screen.flush();
    Serial.printf("[hwtest] touch x=%d y=%d\n", x, y);
  }
}
