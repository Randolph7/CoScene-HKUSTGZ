// Copy to secrets.h (git-ignored) and fill in. The ESP32-S3 only joins 2.4 GHz WPA2-Personal.
#define WIFI_SSID "your-2.4GHz-wifi"
#define WIFI_PASS "password"
// Optional fallback when mDNS discovery fails, e.g. "http://192.168.137.1:8765". Leave "" to rely on mDNS.
#define NODE_URL ""
// DeepSeek speech-to-text for voice search (keep the real key only in secrets.h).
// Without it the board relays speech through a compute node's /api/asr.
#define DEEPSEEK_API_KEY ""
