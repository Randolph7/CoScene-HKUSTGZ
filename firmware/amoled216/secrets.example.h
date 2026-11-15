#pragma once
// Copy to secrets.h and edit locally. secrets.h is already git-ignored.
// Empty WIFI_SSID selects hardware test mode. ESP32 requires 2.4 GHz Wi-Fi.
#define WIFI_SSID ""
#define WIFI_PASS ""
// Prefer the coordinator used by the main terminal, e.g. http://192.168.1.50:8765
// Empty NODE_URL discovers a node through _coscene._tcp mDNS.
#define NODE_URL ""
// DeepSeek Speech to Text API. Keep the real key only in ignored secrets.h.
// https://api-docs.deepseek.com/guides/asr
#define DEEPSEEK_API_KEY ""
