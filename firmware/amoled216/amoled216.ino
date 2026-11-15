// CoScene photo wall for Waveshare ESP32-S3-Touch-AMOLED-2.16.
// No secrets.h (or empty WIFI_SSID): display/touch hardware test.
#include <U8g2lib.h> // Enable Arduino_GFX UTF-8 fonts in every library compilation unit.
#include "board.h"
#if __has_include("secrets.h")
#include "secrets.h"
#else
#define WIFI_SSID ""
#define WIFI_PASS ""
#define NODE_URL ""
#endif
#include "photo_wall.h"

bool boardReady = false;
bool testMode = true;

void setup() {
  boardReady = beginBoard();
  if (!boardReady) return;
  testMode = strlen(WIFI_SSID) == 0;
  if (!testMode) beginWall();
}

void loop() {
  if (boardReady) {
    if (testMode) hardwareTest();
    else updateWall();
  }
  delay(10);
}
