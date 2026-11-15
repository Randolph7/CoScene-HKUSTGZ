// CoScene badge for M5StickC Plus (240 x 135, buttons A and B): a terminal AND a tiny node.
//
// Terminal (like the AMOLED):
//   Home        A = Find me (faces like the main person in this badge's own photo 1)
//               hold B = ask by voice; release -> DeepSeek ASR -> text search on the mesh
//   Results     one photo at a time, from whichever device holds it. A = next, B = home
//
// Node: photos built into the firmware (photo_data.h, see make_photo.py). After every
// boot they are indexed on the compute nodes like any TF-card photo; the shared CoSceneNode
// library then answers /api/local/search for faces and text with dot products.
// Store JSON numbers as float, not double: a 4-face photo's vectors are ~2,500 numbers and
// this board has no PSRAM. Must come before any ArduinoJson include.
#define ARDUINOJSON_USE_DOUBLE 0
#include <M5Unified.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <WebServer.h>
#include <ArduinoJson.h>
#include <CoSceneNode.h>
#include "photo_data.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy secrets.example.h to secrets.h and fill in your Wi-Fi"
#endif
#ifndef DEEPSEEK_API_KEY
#define DEEPSEEK_API_KEY ""
#endif

constexpr uint16_t NODE_PORT = 8765;
constexpr int W = 240, H = 135;
constexpr uint32_t REC_RATE = 8000;      // DeepSeek ASR transcribes 8 kHz as well as 16 kHz (tested); halves RAM
constexpr int REC_SECONDS = 4;
constexpr int MAX_RESULTS = 20;

WebServer server(NODE_PORT);
String nodeId, myUrl, nodeUrl;
float nodePower = 0;

enum class Page { Home, Busy, Results };
Page page = Page::Home;
struct Hit { int id; String base, nodeId, device; };
Hit hits[MAX_RESULTS];
int hitCount = 0, hitIndex = 0;
String lastQuery;
int onlineDevices = 0;
uint32_t lastMesh = 0, lastDiscover = 0;

// ===================================================================== drawing
const uint16_t BG = 0x0841, INK = TFT_WHITE, MUTED = 0x8C71, TEAL = 0x04F1, CORAL = 0xE2EA;

void homeScreen() {
  auto &d = M5.Display;
  d.fillScreen(BG);
  d.setFont(&fonts::FreeSansBold9pt7b);
  d.setTextColor(INK);
  d.setTextDatum(top_left);
  d.drawString("CoScene", 8, 6);
  d.setFont(&fonts::Font0);
  d.setTextColor(MUTED);
  d.setTextDatum(top_right);
  d.drawString(String(M5.Power.getBatteryLevel()) + "%", W - 6, 9);
  d.setTextDatum(top_left);
  String mesh = WiFi.status() != WL_CONNECTED ? "Connecting Wi-Fi..." :
                nodeUrl.isEmpty() ? "Finding compute node..." : String(onlineDevices) + " devices online";
  d.drawString(mesh, 8, 28);
  d.setTextColor(TEAL);
  d.drawString(coscene::status, 8, 40);

  d.fillRoundRect(6, 56, W - 12, 34, 8, TEAL);
  d.fillRoundRect(6, 96, W - 12, 34, 8, CORAL);
  d.setTextColor(INK);
  d.setFont(&fonts::FreeSansBold9pt7b);
  d.drawString("Find me", 46, 64);
  d.drawString("Ask by voice", 46, 104);
  d.setFont(&fonts::Font0);
  d.fillRoundRect(14, 62, 24, 22, 5, INK); d.setTextColor(TEAL); d.drawString("A", 23, 69);
  d.fillRoundRect(14, 102, 24, 22, 5, INK); d.setTextColor(CORAL); d.drawString("B", 23, 109);
  d.setTextColor(INK);
  d.setTextDatum(top_right);
  d.drawString("press", W - 14, 70);
  d.drawString("hold", W - 14, 110);
  d.setTextDatum(top_left);
}

void busyScreen(const String &title, const String &detail = "", uint16_t color = TEAL) {
  auto &d = M5.Display;
  d.fillScreen(BG);
  d.setTextDatum(middle_center);
  d.setFont(&fonts::FreeSansBold9pt7b);
  d.setTextColor(color);
  d.drawString(title, W / 2, 46);
  d.setFont(&fonts::efontCN_12);          // transcripts may be Chinese
  d.setTextColor(INK);
  d.drawString(detail, W / 2, 80);
  d.setFont(&fonts::Font0);
  d.setTextColor(MUTED);
  d.drawString("B: home", W / 2, 120);
  d.setTextDatum(top_left);
}

// Width and height from a baseline JPEG's SOF0 header.
bool jpegSize(const uint8_t *j, size_t n, int &w, int &h) {
  for (size_t i = 2; i + 9 < n;) {
    if (j[i] != 0xFF) return false;
    uint8_t m = j[i + 1];
    size_t len = (j[i + 2] << 8) | j[i + 3];
    if (m == 0xC0 || m == 0xC2) { h = (j[i + 5] << 8) | j[i + 6]; w = (j[i + 7] << 8) | j[i + 8]; return w && h; }
    i += 2 + len;
  }
  return false;
}

uint8_t *fetch(const String &url, size_t &len) {
  len = 0;
  HTTPClient http; http.setConnectTimeout(3000); http.setTimeout(8000);
  if (!http.begin(url)) return nullptr;
  int code = http.GET();
  int n = http.getSize();
  if (code != 200 || n <= 0 || n > 70000) { http.end(); return nullptr; }   // node thumbnails are ~30-50 KB
  auto *b = (uint8_t *)malloc(n);
  if (b && http.getStream().readBytes(b, n) == (size_t)n) len = n; else { free(b); b = nullptr; }
  http.end();
  return b;
}

void showHit() {
  auto &d = M5.Display;
  const Hit &h = hits[hitIndex];
  size_t len = 0;
  uint8_t *jpg = (h.nodeId == nodeId || h.base == myUrl) ? coscene::readOwnPhoto(h.id, len)
                                                          : fetch(h.base + "/api/thumb/" + String(h.id), len);
  d.fillScreen(TFT_BLACK);
  int w = 0, hh = 0;
  if (jpg && jpegSize(jpg, len, w, hh)) {
    float s = std::min(float(W) / w, float(H - 16) / hh);
    d.drawJpg(jpg, len, (W - int(w * s)) / 2, (H - 16 - int(hh * s)) / 2, W, H - 16, 0, 0, s, s);
  } else {
    d.setTextColor(MUTED); d.setTextDatum(middle_center);
    d.drawString("photo unavailable", W / 2, H / 2 - 8); d.setTextDatum(top_left);
  }
  free(jpg);
  d.fillRect(0, H - 16, W, 16, BG);
  d.setFont(&fonts::Font0);
  d.setTextColor(INK);
  d.drawString(String(hitIndex + 1) + "/" + String(hitCount) + "  " + h.device, 6, H - 12);
  d.setTextColor(MUTED);
  d.setTextDatum(top_right);
  d.drawString("A next  B home", W - 6, H - 12);
  d.setTextDatum(top_left);
}

// ===================================================================== mesh
// The strongest node that can embed queries (face + text models); boards report power 0.1.
void considerNode(const String &url) {
  HTTPClient http; http.setConnectTimeout(1500); http.setTimeout(3000);
  if (!http.begin(url + "/api/info")) return;
  int code = http.GET();
  JsonDocument filter;
  filter["power"] = true; filter["models"]["face"] = true; filter["models"]["text"] = true;
  JsonDocument doc;
  bool ok = code == 200 && !deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
  http.end();
  float power = doc["power"] | 0.0f;
  if (!ok || power < 1.0f || doc["models"]["face"].as<String>() != coscene::FACE_MODEL) return;
  if (power > nodePower) { nodeUrl = url; nodePower = power; }
}

void discover() {
  nodeUrl = ""; nodePower = 0;
  if (strlen(NODE_URL)) { considerNode(NODE_URL); return; }
  int n = MDNS.queryService("coscene", "tcp");
  for (int i = 0; i < n; ++i) {
    IPAddress ip = MDNS.address(i);
    if (ip == IPAddress(0, 0, 0, 0) || ip == WiFi.localIP()) continue;
    considerNode("http://" + ip.toString() + ":" + String(MDNS.port(i)));
  }
  Serial.printf("[mesh] compute node %s (power %.1f)\n", nodeUrl.c_str(), nodePower);
}

void countDevices() {
  HTTPClient http; http.setConnectTimeout(2000); http.setTimeout(6000);
  if (!http.begin(nodeUrl + "/api/mesh")) return;
  int code = http.GET();
  JsonDocument filter; filter["nodes"][0]["online"] = true;
  JsonDocument doc;
  bool ok = code == 200 && !deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
  http.end();
  if (!ok) { nodeUrl = ""; return; }      // lost it: rediscover
  int n = 0;
  for (JsonObject x : doc["nodes"].as<JsonArray>()) n += x["online"] | false;
  onlineDevices = n;
}

// POST /api/search on the compute node and keep the hits of the expected kind.
bool search(const String &body, const char *kindA, const char *kindB) {
  HTTPClient http; http.setConnectTimeout(3000); http.setTimeout(60000);
  if (!http.begin(nodeUrl + "/api/search")) return false;
  http.addHeader("Content-Type", "application/x-www-form-urlencoded");
  int code = http.POST(body);
  JsonDocument filter;
  JsonObject f = filter["results"][0].to<JsonObject>();
  f["photo_id"] = true; f["kind"] = true;
  f["node"]["url"] = true; f["node"]["id"] = true; f["node"]["name"] = true;
  JsonDocument doc;
  bool ok = code == 200 && !deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
  http.end();
  if (!ok) { Serial.printf("[search] HTTP %d\n", code); return false; }
  hitCount = 0; hitIndex = 0;
  for (JsonObject r : doc["results"].as<JsonArray>()) {
    String kind = r["kind"] | "";
    if (kind != kindA && kind != kindB) continue;      // never show an unfiltered listing
    if (hitCount >= MAX_RESULTS) break;
    String base = r["node"]["url"] | "";
    hits[hitCount++] = {r["photo_id"] | 0, base.length() ? base : nodeUrl, r["node"]["id"] | "", r["node"]["name"] | "?"};
  }
  return true;
}

String formEncode(const String &s) {
  static const char *hex = "0123456789ABCDEF";
  String out;
  for (size_t i = 0; i < s.length(); ++i) {
    uint8_t c = s[i];
    if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') out += char(c);
    else { out += '%'; out += hex[c >> 4]; out += hex[c & 15]; }
  }
  return out;
}

void results(const String &empty) {
  if (!hitCount) { busyScreen(empty, lastQuery, CORAL); page = Page::Busy; return; }
  page = Page::Results;
  showHit();
}

// ===================================================================== actions
void findMe() {
  // "me" is the main subject of our own photo 1: a large face near the centre (in a group
  // photo the biggest box is often someone at the edge)
  int fid = 0; float best = 0;
  { coscene::Guard g;
    for (const auto &p : coscene::photos) if (p.id == 1)
      for (size_t k = 0; k < p.boxes.size(); ++k) {
        const auto &b = p.boxes[k];
        float area = (b[2] - b[0]) * (b[3] - b[1]);
        float dx = (b[0] + b[2]) / 2 - 0.5f, dy = (b[1] + b[3]) / 2 - 0.45f;
        float score = area / (1.0f + 8.0f * (dx * dx + dy * dy));
        if (score > best) { best = score; fid = coscene::faceIdOf(1, k); }
      } }
  if (!fid) { busyScreen("Still indexing", "my photos are not ready yet", CORAL); page = Page::Busy; return; }
  if (nodeUrl.isEmpty()) { busyScreen("No compute node", "", CORAL); page = Page::Busy; return; }
  busyScreen("Finding me...", "on every device");
  lastQuery = "";
  if (!search("face_node=" + formEncode(nodeId) + "&face_id=" + String(fid) + "&limit=20", "face", "face")) {
    busyScreen("Search failed", "", CORAL); page = Page::Busy; return;
  }
  results("Not found elsewhere");
}

// ---------------------------------------------------------------- voice buffer
// The ESP32's largest contiguous free block is ~73 KB even right after boot, so a single
// 96 KB recording buffer can never be allocated, and keeping it reserved leaves too little
// for TLS and thumbnails. The recording (8 kHz, up to 4 s = 64 KB) is allocated only while B is
// held, in 8 chunks of 8 KB (they fit a fragmented heap), uploaded as a stream (multipart header, WAV header,
// chunks, footer; no big copy) and freed right after the upload.
const char VOICE_PRE[] = "--cosceneM5\r\nContent-Disposition: form-data; name=\"file\"; filename=\"q.wav\"\r\n"
                         "Content-Type: audio/wav\r\n\r\n";
const char VOICE_POST[] = "\r\n--cosceneM5--\r\n";
constexpr size_t MAX_PCM = REC_RATE * REC_SECONDS * 2;
constexpr int VOICE_CHUNKS = 8;
constexpr size_t CHUNK_BYTES = MAX_PCM / VOICE_CHUNKS;          // 8,000
constexpr size_t REC_STEP = 800;                                  // samples per mic read (100 ms), divides a chunk
int16_t *voiceChunk[VOICE_CHUNKS] = {};

void logHeap(const char *where) {
  Serial.printf("[mem] %s: free %u, largest block %u\n", where, unsigned(ESP.getFreeHeap()),
                unsigned(heap_caps_get_largest_free_block(MALLOC_CAP_8BIT)));
}

bool voiceReady() {
  for (auto *c : voiceChunk) if (!c) return false;
  return true;
}

bool allocVoice() {
  for (auto *&c : voiceChunk) if (!c) c = (int16_t *)malloc(CHUNK_BYTES);
  logHeap(voiceReady() ? "voice buffer (8 x 8 KB)" : "voice buffer FAILED");
  return voiceReady();
}

void freeVoice() {
  for (auto *&c : voiceChunk) { free(c); c = nullptr; }
}

// Streams the multipart body without assembling it in memory.
class VoiceBody : public Stream {
 public:
  // multipart = the DeepSeek form body (direct call); otherwise just the WAV (node relay)
  VoiceBody(size_t pcmBytes, bool multipart) : pcm(pcmBytes),
      pre(multipart ? VOICE_PRE : ""), post(multipart ? VOICE_POST : "") {
    uint32_t riff = 36 + pcmBytes, fmtLen = 16, rate = REC_RATE, byteRate = REC_RATE * 2, data = pcmBytes;
    uint16_t pcmFmt = 1, ch = 1, align = 2, bits = 16;
    memcpy(wav, "RIFF", 4); memcpy(wav + 4, &riff, 4); memcpy(wav + 8, "WAVEfmt ", 8); memcpy(wav + 16, &fmtLen, 4);
    memcpy(wav + 20, &pcmFmt, 2); memcpy(wav + 22, &ch, 2); memcpy(wav + 24, &rate, 4); memcpy(wav + 28, &byteRate, 4);
    memcpy(wav + 32, &align, 2); memcpy(wav + 34, &bits, 2); memcpy(wav + 36, "data", 4); memcpy(wav + 40, &data, 4);
  }
  size_t total() const { return strlen(pre) + 44 + pcm + strlen(post); }
  int available() override { return int(total() - pos); }
  int read() override { uint8_t b; return readBytes(&b, 1) == 1 ? b : -1; }
  int peek() override { return -1; }
  size_t write(uint8_t) override { return 0; }
  size_t readBytes(char *buf, size_t len) override { return readBytes((uint8_t *)buf, len); }
  size_t readBytes(uint8_t *buf, size_t len) {
    size_t n = 0;
    while (n < len && pos < total()) {
      size_t at = pos, preLen = strlen(pre);
      const uint8_t *src; size_t avail;
      if (at < preLen) { src = (const uint8_t *)pre + at; avail = preLen - at; }
      else if ((at -= preLen) < 44) { src = wav + at; avail = 44 - at; }
      else if ((at -= 44) < pcm) {
        size_t c = at / CHUNK_BYTES, off = at % CHUNK_BYTES;
        src = (const uint8_t *)voiceChunk[c] + off;
        avail = std::min(CHUNK_BYTES - off, pcm - at);
      } else { at -= pcm; src = (const uint8_t *)post + at; avail = strlen(post) - at; }
      size_t k = std::min(avail, len - n);
      memcpy(buf + n, src, k); n += k; pos += k;
    }
    return n;
  }
 private:
  size_t pcm, pos = 0;
  const char *pre, *post;
  uint8_t wav[44];
};

int lastAsrCode = 0;

String asrText(int code, const String &resp) {
  lastAsrCode = code;
  JsonDocument doc;
  if (code != 200 || resp.isEmpty() || deserializeJson(doc, resp)) return "";
  return String((const char *)(doc["text"] | ""));
}

// Speech to text. First through the compute node (plain HTTP on the LAN; the node holds the
// key and the TLS session), which leaves this board's small heap for the recording. Only if
// no node can relay, call DeepSeek directly over TLS.
String transcribe(size_t pcmBytes) {
  logHeap("before ASR upload");
  if (!nodeUrl.isEmpty()) {
    VoiceBody wav(pcmBytes, false);
    HTTPClient http; http.setConnectTimeout(3000); http.setTimeout(60000);
    if (http.begin(nodeUrl + "/api/asr")) {
      http.addHeader("Content-Type", "audio/wav");
      int code = http.sendRequest("POST", &wav, wav.total());
      String resp = code == 200 ? http.getString() : "";
      http.end();
      Serial.printf("[voice] ASR via node HTTP %d\n", code);
      if (code == 200) return asrText(code, resp);
    }
  }
  if (!strlen(DEEPSEEK_API_KEY)) return asrText(-100, "");
  VoiceBody body(pcmBytes, true);
  WiFiClientSecure tls; tls.setInsecure();      // no CA bundle on this board; demo network
  HTTPClient http; http.setTimeout(30000);
  if (!http.begin(tls, "https://api.deepseek.com/v1/tools/asr")) return "";
  http.addHeader("Authorization", String("Bearer ") + DEEPSEEK_API_KEY);
  http.addHeader("Content-Type", "multipart/form-data; boundary=cosceneM5");
  int code = http.sendRequest("POST", &body, body.total());
  String resp = code == 200 ? http.getString() : "";
  http.end();
  Serial.printf("[voice] ASR direct HTTP %d\n", code);
  return asrText(code, resp);
}

void askByVoice() {
  if (!allocVoice()) { freeVoice(); busyScreen("Out of memory", "try again", CORAL); page = Page::Busy; return; }
  M5.Speaker.end();
  M5.Mic.begin();
  size_t samples = 0;
  const size_t perChunk = CHUNK_BYTES / 2;
  uint32_t t0 = millis(), lastDraw = 0;
  while (M5.BtnB.isPressed() && samples + REC_STEP <= MAX_PCM / 2) {
    M5.Mic.record(voiceChunk[samples / perChunk] + samples % perChunk, REC_STEP, REC_RATE);
    while (M5.Mic.isRecording()) delay(1);
    samples += REC_STEP;
    if (millis() - lastDraw > 250) {
      lastDraw = millis();
      busyScreen("Listening... " + String((millis() - t0) / 1000.0f, 1) + "s", "release B when done", CORAL);
    }
    M5.update();
  }
  M5.Mic.end();
  if (samples < REC_RATE / 2) { freeVoice(); busyScreen("Too short", "hold B while you speak", CORAL); page = Page::Busy; return; }
  busyScreen("Recognizing speech...");
  String text = transcribe(samples * 2);
  freeVoice();                 // give the heap back for the search and thumbnails
  text.trim();
  if (text.isEmpty()) { busyScreen("Speech not recognized", "check Wi-Fi / API key", CORAL); page = Page::Busy; return; }
  lastQuery = text;
  if (nodeUrl.isEmpty()) { busyScreen("No compute node", text, CORAL); page = Page::Busy; return; }
  busyScreen("Searching...", text);
  if (!search("q=" + formEncode(text) + "&limit=20", "text", "keyword")) {
    busyScreen("Search failed", text, CORAL); page = Page::Busy; return;
  }
  results("No matching slides");
}

// ===================================================================== lifecycle
// Test hook (LAN): the real voice memory path (allocate, stream to DeepSeek ASR, free) with
// one second of a synthetic tone instead of the microphone.
void debugAsr() {
  JsonDocument d;
  d["heap_before"] = ESP.getFreeHeap();
  if (allocVoice()) {
    for (size_t i = 0; i < REC_RATE; ++i)
      voiceChunk[i / (CHUNK_BYTES / 2)][i % (CHUNK_BYTES / 2)] = int16_t(3000 * sin(i * 2 * PI * 440 / REC_RATE));
    String text = transcribe(REC_RATE * 2);
    d["asr_http"] = lastAsrCode; d["text"] = text;
  } else d["asr_http"] = "alloc failed";
  freeVoice();
  d["heap_after"] = ESP.getFreeHeap();
  d["largest_after"] = heap_caps_get_largest_free_block(MALLOC_CAP_8BIT);
  String out; serializeJson(d, out); server.send(200, "application/json", out);
}

void serverTask(void *) {
  for (;;) { server.handleClient(); vTaskDelay(pdMS_TO_TICKS(2)); }
}

void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);
  M5.Display.setRotation(1);
  Serial.begin(115200);
  for (int i = 0; i < M5_PHOTO_COUNT; ++i)
    coscene::addEmbedded(M5_PHOTOS[i].name, M5_PHOTOS[i].jpg, M5_PHOTOS[i].len);
  homeScreen();
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
}

void loop() {
  M5.update();
  static bool started = false;
  if (WiFi.status() == WL_CONNECTED && !started) {
    started = true;
    uint8_t mac[6]; WiFi.macAddress(mac);
    char id[24]; snprintf(id, sizeof id, "m5stick-%02x%02x%02x", mac[3], mac[4], mac[5]);
    nodeId = id;
    myUrl = "http://" + WiFi.localIP().toString() + ":" + String(NODE_PORT);
    MDNS.begin(nodeId.c_str());
    server.on("/api/debug/asr", HTTP_GET, debugAsr);
    coscene::begin(server, nodeId, "M5Stick");
    server.begin();
    coscene::announce(MDNS, NODE_PORT);
    xTaskCreatePinnedToCore(serverTask, "node-http", 8192, nullptr, 1, nullptr, 0);
    Serial.println("[node] " + myUrl + " with " + String(M5_PHOTO_COUNT) + " built-in photos");
    lastDiscover = 0;
  }
  if (started) {
    if (nodeUrl.isEmpty() && millis() - lastDiscover > 8000) { lastDiscover = millis(); discover(); }
    if (!nodeUrl.isEmpty()) {
      coscene::maybeIndex(nodeUrl);
      if (millis() - lastMesh > 10000) { lastMesh = millis(); countDevices(); if (page == Page::Home) homeScreen(); }
    }
  }
  if (coscene::statusChanged.exchange(false) && page == Page::Home) homeScreen();

  if (page == Page::Home) {
    if (M5.BtnA.wasPressed()) { findMe(); if (page == Page::Busy) {} }
    else if (M5.BtnB.wasPressed()) askByVoice();
  } else {
    if (M5.BtnB.wasPressed()) { page = Page::Home; homeScreen(); }
    else if (page == Page::Results && M5.BtnA.wasPressed() && hitCount) { hitIndex = (hitIndex + 1) % hitCount; showHit(); }
  }
  delay(10);
}
