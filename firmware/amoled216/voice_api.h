#pragma once
#include <WiFiClientSecure.h>
#include <time.h>
#include "deepseek_ca.h"

#ifndef DEEPSEEK_API_KEY
#define DEEPSEEK_API_KEY ""
#endif

String voiceApiError;

// HTTPClient decodes chunked bodies into this bounded sink.
class VoiceResponseSink : public Stream {
 public:
  String text;
  size_t cap;
  bool overflow = false;
  explicit VoiceResponseSink(size_t limit) : cap(limit) { text.reserve(min(limit, size_t(2048))); }
  size_t write(uint8_t c) override { return write(&c, 1); }
  size_t write(const uint8_t *data, size_t n) override {
    if (n > cap - text.length()) { overflow = true; return 0; }
    return text.concat(reinterpret_cast<const char *>(data), n) ? n : 0;
  }
  int available() override { return 0; }
  int read() override { return -1; }
  int peek() override { return -1; }
  void flush() override {}
};

String voiceFormEncode(const String &text) {
  const char *hex = "0123456789ABCDEF";
  String out;
  out.reserve(text.length() * 3);
  for (size_t i = 0; i < text.length(); ++i) {
    uint8_t c = uint8_t(text[i]);
    if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
        (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.' || c == '~') out += char(c);
    else { out += '%'; out += hex[c >> 4]; out += hex[c & 15]; }
  }
  return out;
}

bool voiceTranscribe(String &transcript) {
  transcript = "";
  voiceApiError = "";
  if (!strlen(DEEPSEEK_API_KEY)) { voiceApiError = "API key not configured"; return false; }
  if (WiFi.status() != WL_CONNECTED) { voiceApiError = "Wi-Fi disconnected"; return false; }
  if (time(nullptr) < 1700000000) { voiceApiError = "Clock sync: try again"; return false; }
  const String boundary = "CoSceneVoice" + String(esp_random(), HEX);
  const String prefix = "--" + boundary + "\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\nContent-Type: audio/wav\r\n\r\n";
  const String suffix = "\r\n--" + boundary + "--\r\n";
  const size_t wavBytes = 44 + voicePcmBytes;
  const size_t length = prefix.length() + wavBytes + suffix.length();
  auto *payload = static_cast<uint8_t *>(ps_malloc(length));
  if (!payload) { voiceApiError = "Not enough audio memory"; return false; }
  memcpy(payload, prefix.c_str(), prefix.length());
  memcpy(payload + prefix.length(), voiceWav, wavBytes);
  memcpy(payload + prefix.length() + wavBytes, suffix.c_str(), suffix.length());
  WiFiClientSecure tls;
  tls.setCACert(DEEPSEEK_ROOT_CA);
  tls.setHandshakeTimeout(15);
  HTTPClient http;
  http.setConnectTimeout(10000);
  http.setTimeout(60000);
  if (!http.begin(tls, "https://api.deepseek.com/v1/tools/asr")) {
    free(payload); voiceApiError = "Could not connect API"; return false;
  }
  http.addHeader("Authorization", String("Bearer ") + DEEPSEEK_API_KEY);
  http.addHeader("Content-Type", "multipart/form-data; boundary=" + boundary);
  int code = http.POST(payload, length);
  free(payload);
  Serial.printf("[voice] DeepSeek ASR HTTP %d\n", code); // Never log headers/key/audio.
  if (code != 200) {
    http.end();
    if (code == 401 || code == 403) voiceApiError = "API key rejected";
    else if (code == 402) voiceApiError = "API balance too low";
    else if (code == 429) voiceApiError = "API busy: try again";
    else if (code <= 0) voiceApiError = "API network/TLS error";
    else voiceApiError = "ASR error " + String(code);
    return false;
  }
  VoiceResponseSink response(8192);
  int received = http.writeToStream(&response);
  http.end();
  JsonDocument doc;
  if (received <= 0 || response.overflow || deserializeJson(doc, response.text)) {
    voiceApiError = "Invalid ASR response"; return false;
  }
  if (!doc["text"].is<const char *>()) {
    voiceApiError = "ASR response missing text"; return false;
  }
  transcript = doc["text"] | "";
  transcript.trim();
  if (transcript.isEmpty()) {
    voiceApiError = voiceMaxRms < 200 ? "Mic too quiet: speak closer" : "No words: tap and retry";
    Serial.printf("[voice] ASR empty text; max-frame-rms=%lu\n", (unsigned long)voiceMaxRms);
    return false;
  }
  if (transcript.length() > 2048) { transcript = ""; voiceApiError = "Speech text too long"; return false; }
  Serial.printf("[voice] recognized %u UTF-8 bytes\n", unsigned(transcript.length()));
  return true;
}
