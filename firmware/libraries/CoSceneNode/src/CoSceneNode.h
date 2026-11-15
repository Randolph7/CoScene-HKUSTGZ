#pragma once
// CoSceneNode: an ESP32 board with a TF (SD) card as a CoScene photo node.
//
// The board runs no model. Each new photo on the card is sent to the compute node that
// would finish it soonest ((queue + 1) / power, read from the coordinator's /api/mesh) via
// POST /api/compute/photo, which returns face vectors, OCR text + BGE vector and a
// thumbnail. Vectors and thumbnails are kept in RAM only (the card is never written); the
// board answers /api/local/search with dot products and serves thumbnails itself.
// Inserting a card = a device with new photos joins; removing it = its photos leave.
//
// The board supplies mount/unmount for its own card wiring (SPI or SD_MMC) and may add one
// embedded photo (id 1) whose vectors are compiled into the firmware.
#include <Arduino.h>
#include <FS.h>
#include <WebServer.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <vector>
#include "mbedtls/base64.h"

namespace coscene {

constexpr const char *TEXT_MODEL = "bge-small-zh-v1.5";
constexpr const char *FACE_MODEL = "insightface:buffalo_l";
constexpr size_t MAX_IMAGE = 8 * 1024 * 1024;
constexpr size_t MAX_INDEX = 256 * 1024;
constexpr int MAX_VECTOR = 8192;
// Same calibration as coscene/search.py, so merged results from all nodes rank together.
constexpr float TEXT_LO = 0.40f, TEXT_HI = 0.62f;

struct Photo {
  int id = 0; String path; size_t size = 0;
  bool indexed = false;
  bool embedded = false;                      // compiled into the firmware (ids 1..)
  const uint8_t *jpeg = nullptr;              // embedded photo bytes
  bool inFlight = false;                      // being indexed right now
  int width = 0, height = 0;
  String text, helper;
  std::vector<float> textVec;                 // empty = no text in the photo
  std::vector<std::vector<float>> faces;      // unit vectors
  std::vector<std::array<float, 4>> boxes;    // 0..1
};

struct Board {
  bool (*mount)() = nullptr;       // true when a card is mounted and readable
  void (*unmount)() = nullptr;
  fs::FS *fs = nullptr;            // the card's filesystem once mounted
};

inline Board board;
inline WebServer *server = nullptr;
inline String nodeId, nodeName;
inline std::vector<Photo> photos;
inline SemaphoreHandle_t lock = nullptr;
inline bool cardMounted = false;
inline std::atomic<bool> indexing{false};
inline std::atomic<bool> statusChanged{false};
inline String status = "";
// Thumbnails returned by the compute nodes, per card photo id (PSRAM). Cleared with the card.
inline std::vector<std::pair<int, std::vector<uint8_t>>> thumbs;

struct Guard {
  Guard() { if (!lock) lock = xSemaphoreCreateMutex(); xSemaphoreTake(lock, portMAX_DELAY); }
  ~Guard() { xSemaphoreGive(lock); }
};

// Face ids are unique per board: the embedded photo keeps 1..15, card photos id*16+k+1.
inline int faceIdOf(int photoId, int k) { return photoId == 1 ? k + 1 : photoId * 16 + k + 1; }

// PSRAM when the board has it (S3 screens), internal RAM otherwise (M5StickC).
inline void *bigAlloc(size_t n) { void *p = ps_malloc(n); return p ? p : malloc(n); }

inline bool unitVector(JsonArrayConst values, std::vector<float> &out) {
  if (values.isNull() || values.size() < 1 || values.size() > MAX_VECTOR) return false;
  double norm = 0;
  out.clear(); out.reserve(values.size());
  for (JsonVariantConst item : values) {
    if (!item.is<float>() && !item.is<int>()) return false;
    float v = item.as<float>(); if (!std::isfinite(v)) return false;
    out.push_back(v); norm += double(v) * v;
  }
  if (!std::isfinite(norm) || norm < 1e-16) return false;
  float scale = 1.0 / sqrt(norm);
  for (float &v : out) v *= scale;
  return true;
}

inline bool unitVector(const float *values, size_t n, std::vector<float> &out) {
  double norm = 0;
  out.assign(values, values + n);
  for (float v : out) norm += double(v) * v;
  if (!std::isfinite(norm) || norm < 1e-16) return false;
  for (float &v : out) v /= sqrt(norm);
  return true;
}

inline float dot(const std::vector<float> &a, const std::vector<float> &b) {
  if (a.size() != b.size()) return -2;
  double s = 0;
  for (size_t i = 0; i < a.size(); ++i) s += double(a[i]) * b[i];
  return float(s);
}

// Vectors from an index record (the card's JSON or an embedded index).
inline bool loadRecord(JsonDocument &record, Photo &p) {
  if (record["models"]["face"].as<String>() != FACE_MODEL) return false;
  p.faces.clear(); p.boxes.clear(); p.textVec.clear();
  for (JsonObjectConst f : record["faces"].as<JsonArrayConst>()) {
    std::vector<float> v;
    JsonArrayConst src = f["vec"].isNull() ? f["vector"].as<JsonArrayConst>() : f["vec"].as<JsonArrayConst>();
    if (!unitVector(src, v)) return false;
    JsonArrayConst b = f["box"].as<JsonArrayConst>();
    p.faces.push_back(v);
    p.boxes.push_back({b[0] | 0.f, b[1] | 0.f, b[2] | 0.f, b[3] | 0.f});
  }
  if (!record["text_vec"].isNull() && record["models"]["text"].as<String>() == TEXT_MODEL &&
      !unitVector(record["text_vec"].as<JsonArrayConst>(), p.textVec)) return false;
  p.text = record["text"] | "";
  p.helper = record["helper"] | "";
  p.width = record["width"] | 0; p.height = record["height"] | 0;
  p.indexed = true;
  return true;
}

// A photo compiled into the firmware; ids 1, 2, ... in order. Like a card photo it is
// indexed on the compute nodes after every boot (no vectors are baked into the firmware).
inline void addEmbedded(const String &name, const uint8_t *jpeg, size_t len) {
  Guard g;
  int id = 1;
  for (const auto &x : photos) if (x.embedded) ++id;
  Photo e;
  e.id = id; e.path = "/firmware/" + name; e.embedded = true; e.jpeg = jpeg; e.size = len;
  photos.insert(photos.begin() + (id - 1), e);
}


inline int photoIdOf(const String &path, size_t size) {
  uint32_t hash = 2166136261u;
  for (size_t i = 0; i < path.length(); ++i) { hash ^= uint8_t(path[i]); hash *= 16777619u; }
  hash ^= uint32_t(size); hash *= 16777619u;
  return int(hash % 1000000u) + 100;   // 1..99 are embedded photos
}

// Built-in and card photos: totals and how many are indexed.
inline void counts(int &builtIn, int &builtInDone, int &card, int &cardDone) {
  Guard g;
  builtIn = builtInDone = card = cardDone = 0;
  for (const auto &p : photos) {
    if (p.embedded) { ++builtIn; builtInDone += p.indexed; }
    else { ++card; cardDone += p.indexed; }
  }
}
inline void counts(int &total, int &indexed) {
  int b, bd, c, cd; counts(b, bd, c, cd);
  total = b + c; indexed = bd + cd;
}

inline void setStatus(const String &s) {
  if (s == status) return;
  status = s; statusChanged.store(true);
  Serial.println("[sd] " + s);
}

inline void dropCardPhotos() {
  Guard g;
  thumbs.clear();
  photos.erase(std::remove_if(photos.begin(), photos.end(),
                              [](const Photo &p) { return !p.embedded; }), photos.end());
}

inline bool isJpeg(const String &name) {
  String lower = name; lower.toLowerCase();
  return lower.endsWith(".jpg") || lower.endsWith(".jpeg");
}

// Every JPEG on the card: the root and its first-level folders (no particular layout).
// Nothing is cached on the card, so every insert is indexed again on the compute nodes.
inline void scanCard() {
  fs::FS &fs = *board.fs;
  std::vector<Photo> found;
  std::vector<String> dirs = {"/"};
  File root = fs.open("/");
  if (root && root.isDirectory())
    for (File f = root.openNextFile(); f; f = root.openNextFile()) {
      String name = f.name();
      name = name.substring(name.lastIndexOf('/') + 1);
      // "coscene" holds thumbnail copies written by earlier firmware: not the owner's photos
      if (f.isDirectory() && !name.startsWith(".") && name != "System Volume Information" && name != "coscene")
        dirs.push_back("/" + name);
      f.close();
    }
  root.close();
  for (const auto &dir : dirs) {
    File d = fs.open(dir);
    if (!d || !d.isDirectory()) { d.close(); continue; }
    for (File f = d.openNextFile(); f; f = d.openNextFile()) {
      String name = f.name();
      name = name.substring(name.lastIndexOf('/') + 1);
      if (!f.isDirectory() && !name.startsWith(".") && isJpeg(name) && f.size() <= MAX_IMAGE) {
        Photo p;
        p.path = (dir == "/" ? "" : dir) + "/" + name;
        p.size = f.size();
        p.id = photoIdOf(p.path, p.size);
        found.push_back(p);
      }
      f.close();
    }
    d.close();
  }
  dropCardPhotos();
  Guard g;
  for (auto &p : found) photos.push_back(p);
}

inline void indexStatus();

// Hot plug check. Runs in its own task (see begin): mounting an absent card can block
// for a second, which must never stall the UI loop.
inline void poll() {
  if (indexing.load()) return;
  if (cardMounted) {
    File root = board.fs->open("/");
    bool alive = root && root.isDirectory();
    root.close();
    if (alive) return;
    if (board.unmount) board.unmount();
    cardMounted = false;
    dropCardPhotos();
    setStatus("TF CARD REMOVED - PHOTOS LEFT THE MESH");
    return;
  }
  if (!board.mount || !board.mount()) return;
  cardMounted = true;
  scanCard();
  indexStatus();
}

// ---------------------------------------------------------------- indexing
// One worker per compute node pulls photos from the card: whoever is free takes the next
// one, so a fast GPU node does most of the work and slower nodes (the Jetson) add their
// share in parallel instead of idling. A slower node only takes a photo while the faster
// nodes could not clear the remaining queue before it would finish (no straggler at the
// end). Speeds are measured per node (EWMA of real request times), not guessed.
struct Helper { String url, name; float power = 1; };

constexpr int MAX_HELPERS = 3;
inline Helper helpers[MAX_HELPERS];
inline float helperMs[MAX_HELPERS];         // measured ms per photo
inline int helperDone[MAX_HELPERS];
inline int helperCount = 0;
inline std::atomic<int> workers{0};

inline int listHelpers(const String &coordinator, Helper *out, int max) {
  HTTPClient http; http.setConnectTimeout(2000); http.setTimeout(6000);
  if (!http.begin(coordinator + "/api/mesh")) return 0;
  int code = http.GET();
  JsonDocument filter;
  JsonObject fn = filter["nodes"][0].to<JsonObject>();
  fn["url"] = true; fn["name"] = true; fn["online"] = true; fn["power"] = true; fn["helper"] = true;
  fn["models"]["face"] = true; fn["models"]["text"] = true;
  JsonDocument doc;
  bool ok = code == 200 && !deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
  http.end();
  if (!ok) return 0;
  int n = 0;
  for (JsonObjectConst node : doc["nodes"].as<JsonArrayConst>()) {
    if (n >= max) break;
    if (!(node["online"] | true) || !(node["helper"] | true)) continue;
    if (node["models"]["face"].as<String>() != FACE_MODEL || node["models"]["text"].as<String>() != TEXT_MODEL) continue;
    float power = node["power"] | 1.0f;
    if (power < 1.0f) continue;                       // other boards
    String url = node["url"] | "";
    if (url.isEmpty()) url = coordinator;               // the coordinator itself
    out[n].url = url; out[n].name = node["name"] | "node"; out[n].power = power;
    ++n;
  }
  return n;
}

inline void indexStatus() {
  int b, bd, c, cd; counts(b, bd, c, cd);
  if (bd + cd < b + c) { setStatus("INDEXING " + String(bd + cd) + "/" + String(b + c)); return; }
  String s = b ? "BUILT-IN " + String(bd) : String("");
  if (cardMounted) s += (s.length() ? " | " : "") + String("TF CARD ") + String(cd);
  setStatus(s.length() ? s + " INDEXED" : "");
}

// Claim the next photo for helper h, or none if a faster node should take the rest.
inline bool claim(int h, Photo &todo) {
  Guard g;
  int left = 0;
  for (const auto &p : photos) if (!p.indexed && !p.inFlight) ++left;
  if (!left) return false;
  float fastest = helperMs[h];
  for (int i = 0; i < helperCount; ++i) fastest = std::min(fastest, helperMs[i]);
  // the faster nodes would finish the remaining photos before this one: leave them
  if (helperMs[h] > fastest && float(left) * fastest < helperMs[h]) return false;
  for (auto &p : photos)
    if (!p.indexed && !p.inFlight) { p.inFlight = true; todo = p; return true; }
  return false;
}

inline void release(int id, const Photo *done) {
  Guard g;
  for (auto &p : photos) if (p.id == id) { if (done) p = *done; p.inFlight = false; break; }
}

// Send one photo to helper h and store what comes back.
inline bool indexOn(int h, const Photo &todo) {
  const Helper &helper = helpers[h];
  File image;
  if (!todo.embedded) { image = board.fs->open(todo.path); if (!image) return false; }
  HTTPClient http; http.setConnectTimeout(3000); http.setTimeout(120000);
  if (!http.begin(helper.url + "/api/compute/photo")) { image.close(); return false; }
  http.addHeader("Content-Type", "image/jpeg");
  uint32_t t0 = millis();
  int code = todo.embedded ? http.POST(const_cast<uint8_t *>(todo.jpeg), todo.size)
                           : http.sendRequest("POST", &image, todo.size);
  image.close();
  if (code != 200) {
    http.end();
    Serial.printf("[sd] %s on %s: HTTP %d\n", todo.path.c_str(), helper.name.c_str(), code);
    return false;
  }
  // Parse straight from the socket (no copy of the whole body). A built-in photo needs no
  // thumbnail, so the filter drops it while parsing: on a board without PSRAM the base64
  // thumbnail plus a group photo's face vectors exhausted the heap.
  JsonDocument filter;
  filter["models"] = true; filter["width"] = true; filter["height"] = true;
  filter["faces"] = true; filter["text"] = true; filter["text_vec"] = true;
  if (!todo.embedded) filter["thumb"] = true;
  JsonDocument record;
  DeserializationError err = deserializeJson(record, http.getStream(), DeserializationOption::Filter(filter));
  http.end();
  uint32_t ms = millis() - t0;
  if (err) {
    Serial.printf("[sd] %s on %s: bad response (%s), heap %u\n", todo.path.c_str(), helper.name.c_str(),
                  err.c_str(), unsigned(ESP.getFreeHeap()));
    return false;
  }
  helperMs[h] = 0.6f * helperMs[h] + 0.4f * float(ms);
  String b64 = record["thumb"] | "";
  size_t thumbLen = 0;
  mbedtls_base64_decode(nullptr, 0, &thumbLen, (const uint8_t *)b64.c_str(), b64.length());
  if (thumbLen && !todo.embedded) {
    std::vector<uint8_t> thumb(thumbLen);
    if (!mbedtls_base64_decode(thumb.data(), thumbLen, &thumbLen, (const uint8_t *)b64.c_str(), b64.length())) {
      thumb.resize(thumbLen);
      Guard g;
      thumbs.emplace_back(todo.id, std::move(thumb));
    }
  }
  record.remove("thumb"); b64 = "";
  record["path"] = todo.path; record["size"] = todo.size; record["helper"] = helper.name;
  Photo done = todo;
  if (!loadRecord(record, done)) {
    Serial.printf("[sd] %s from %s rejected: %u face(s), model %s, json %u B, heap %u (largest %u)\n",
                  todo.path.c_str(), helper.name.c_str(), unsigned(record["faces"].size()),
                  record["models"]["face"].as<const char *>() ? record["models"]["face"].as<const char *>() : "?",
                  unsigned(measureJson(record)), unsigned(ESP.getFreeHeap()),
                  unsigned(heap_caps_get_largest_free_block(MALLOC_CAP_8BIT)));
    return false;
  }
  done.inFlight = false;
  release(todo.id, &done);
  ++helperDone[h];
  Serial.printf("[sd] %s indexed on %s in %lu ms: %u face(s), %s text\n", todo.path.c_str(), helper.name.c_str(),
                (unsigned long)ms, unsigned(done.faces.size()), done.textVec.empty() ? "no" : "with");
  indexStatus();
  return true;
}

inline bool anyUnclaimed() {
  Guard g;
  for (const auto &p : photos) if (!p.indexed && !p.inFlight) return true;
  return false;
}

inline void workerTask(void *arg) {
  int h = (int)(intptr_t)arg;
  Photo todo;
  int failures = 0;
  while (failures < 3) {
    if (claim(h, todo)) {
      if (indexOn(h, todo)) failures = 0;
      else { release(todo.id, nullptr); ++failures; delay(1000); }
    } else if (anyUnclaimed()) {
      delay(500);      // declined for now: re-check once the faster nodes' real speed is measured
    } else {
      break;
    }
  }
  if (--workers == 0) { indexing.store(false); indexStatus(); }
  vTaskDelete(nullptr);
}

// Start one worker per compute node when the card has photos without vectors.
inline void maybeIndex(const String &coordinator) {
  static uint32_t last = 0;
  if (coordinator.isEmpty() || indexing.load() || millis() - last < 5000) return;
  last = millis();
  int total, indexed; counts(total, indexed);
  if (indexed >= total) return;
  Helper found[MAX_HELPERS];
  // Boards without PSRAM (M5StickC) hold one response at a time: one worker, best node only.
  int n = listHelpers(coordinator, found, MAX_HELPERS);
  if (!ESP.getPsramSize() && n > 1) {
    std::sort(found, found + n, [](const Helper &a, const Helper &b) { return a.power > b.power; });
    n = 1;
  }
  if (!n) { setStatus("NO COMPUTE NODE YET"); return; }
  for (int i = 0; i < n; ++i) {
    // keep measured speeds for nodes we already know; otherwise start from the announced power
    float ms = 4000.0f / found[i].power;
    for (int j = 0; j < helperCount; ++j) if (helpers[j].url == found[i].url) ms = helperMs[j];
    helpers[i] = found[i]; helperMs[i] = ms; helperDone[i] = 0;
  }
  helperCount = n;
  indexing.store(true);
  workers = n;
  for (int i = 0; i < n; ++i)
    if (xTaskCreate(workerTask, "sd-index", 16384, (void *)(intptr_t)i, 1, nullptr) != pdPASS)
      if (--workers == 0) indexing.store(false);
  indexStatus();
}

// ---------------------------------------------------------------- peer API
inline void sendJson(int code, JsonDocument &doc) {
  String text; serializeJson(doc, text); server->send(code, "application/json", text);
}

inline void handleSearch() {
  JsonDocument query;
  if (deserializeJson(query, server->arg("plain"))) {
    server->send(422, "application/json", "{\"detail\":\"invalid query\"}"); return;
  }
  bool face = !query["face_vec"].isNull();
  bool text = !query["text_vec"].isNull() && query["models"]["text"].as<String>() == TEXT_MODEL;
  if (face && query["models"]["face"].as<String>() != FACE_MODEL) {
    server->send(409, "application/json", "{\"detail\":\"model mismatch\"}"); return;
  }
  std::vector<float> faceVec, textVec;
  if ((face && !unitVector(query["face_vec"].as<JsonArrayConst>(), faceVec)) ||
      (text && !unitVector(query["text_vec"].as<JsonArrayConst>(), textVec))) {
    server->send(422, "application/json", "{\"detail\":\"invalid vector\"}"); return;
  }
  // Keywords without a vector, or a date filter: no keyword index or capture dates here.
  bool keywordsOnly = !face && !text && query["keywords"].as<JsonArrayConst>().size();
  bool dated = (!query["date_from"].isNull() && query["date_from"].as<double>() > 0) ||
               (!query["date_to"].isNull() && query["date_to"].as<double>() <= 0);
  int limit = query["limit"] | 24;
  if (limit < 1 || limit > 60) { server->send(422, "application/json", "{\"detail\":\"invalid limit\"}"); return; }
  float threshold = query["face_threshold"] | 0.4f;
  struct Hit { int id; float score; int faceId; };
  std::vector<Hit> hits;
  if (!keywordsOnly && !dated) {
    Guard g;
    for (const auto &p : photos) {
      if (!p.indexed) continue;
      float score = 0; int bestFace = 0;
      if (face) {
        float best = -2;
        for (size_t k = 0; k < p.faces.size(); ++k) {
          float s = dot(p.faces[k], faceVec);
          if (s > best) { best = s; bestFace = faceIdOf(p.id, k); }
        }
        if (best < threshold) continue;
        score = best;
      } else if (text) {
        if (p.textVec.empty()) continue;
        score = std::min(1.0f, std::max(0.0f, (dot(p.textVec, textVec) - TEXT_LO) / (TEXT_HI - TEXT_LO)));
        if (score <= 0) continue;
      }
      hits.push_back({p.id, score, bestFace});
    }
  }
  std::sort(hits.begin(), hits.end(), [](const Hit &a, const Hit &b) { return a.score > b.score; });
  if (hits.size() > size_t(limit)) hits.resize(limit);
  JsonDocument response; JsonArray results = response["results"].to<JsonArray>();
  for (const auto &hit : hits) {
    JsonObject r = results.add<JsonObject>(); r["photo_id"] = hit.id;
    r["score"] = hit.score; r["kind"] = face ? "face" : text ? "text" : "date"; r["taken_at"] = 0;
    if (face) { r["face_id"] = hit.faceId; r["face_score"] = hit.score; }
  }
  sendJson(200, response);
}

inline bool sendCardFile(const String &path) {
  if (!cardMounted) return false;
  File f = board.fs->open(path);
  if (!f) return false;
  server->streamFile(f, "image/jpeg"); f.close();
  return true;
}

// /api/thumb/<id>, /api/photo/<id>, /api/photo/<id>/meta, /api/local/face/<fid>/vector
inline void handleOther() {
  String url = server->uri();
  if (server->method() != HTTP_GET) { server->send(404, "application/json", "{\"detail\":\"not found\"}"); return; }
  if (url.startsWith("/api/local/face/") && url.endsWith("/vector")) {
    int fid = url.substring(16, url.length() - 7).toInt();
    Guard g;
    for (const auto &p : photos) for (size_t k = 0; k < p.faces.size(); ++k) {
      if (faceIdOf(p.id, k) != fid) continue;
      JsonDocument d; d["face_model"] = FACE_MODEL;
      JsonArray v = d["vec"].to<JsonArray>(); for (float x : p.faces[k]) v.add(x);
      sendJson(200, d); return;
    }
    server->send(404, "application/json", "{\"detail\":\"no such face\"}"); return;
  }
  bool thumb = url.startsWith("/api/thumb/"), photo = url.startsWith("/api/photo/");
  if (!thumb && !photo) { server->send(404, "application/json", "{\"detail\":\"not found\"}"); return; }
  String rest = url.substring(11);
  bool meta = rest.endsWith("/meta");
  int id = (meta ? rest.substring(0, rest.length() - 5) : rest).toInt();
  Photo p;
  { Guard g; for (const auto &x : photos) if (x.id == id) { p = x; break; } }
  if (!p.id) { server->send(404, "application/json", "{\"detail\":\"not found\"}"); return; }
  if (meta) {
    JsonDocument d; d["id"] = p.id; d["name"] = p.path.substring(p.path.lastIndexOf('/') + 1);
    d["width"] = p.width; d["height"] = p.height; d["taken_at"] = 0;
    d["caption"] = ""; d["tags"] = ""; d["slide_text"] = ""; d["ocr_text"] = p.text; d["indexed_by"] = p.helper;
    JsonArray faces = d["faces"].to<JsonArray>();
    for (size_t k = 0; k < p.boxes.size(); ++k) {
      JsonObject f = faces.add<JsonObject>(); f["id"] = faceIdOf(p.id, k);
      JsonArray b = f["box"].to<JsonArray>(); for (float x : p.boxes[k]) b.add(x);
    }
    sendJson(200, d); return;
  }
  if (p.embedded && p.jpeg) {
    server->send_P(200, "image/jpeg", reinterpret_cast<const char *>(p.jpeg), p.size);
    return;
  }
  if (thumb) {
    Guard g;
    for (const auto &t : thumbs) if (t.first == p.id) {
      server->send_P(200, "image/jpeg", reinterpret_cast<const char *>(t.second.data()), t.second.size());
      return;
    }
  }
  if (sendCardFile(p.path)) return;
  server->send(404, "application/json", "{\"detail\":\"card removed\"}");
}

inline void handleInfo() {
  int total, indexed; counts(total, indexed);       // built-in + card
  JsonDocument d; d["id"] = nodeId; d["name"] = nodeName;
  d["models"]["clip"] = "off"; d["models"]["face"] = FACE_MODEL; d["models"]["text"] = TEXT_MODEL;
  d["power"] = 0.1; d["helper"] = false; d["face_enabled"] = true; d["llm"] = false;
  d["stats"]["photos"] = total; d["stats"]["indexed"] = indexed;
  d["storage"] = cardMounted ? "TF card" : "no TF card"; d["sd_status"] = status;
  sendJson(200, d);
}

// GET /api/sysstats: the same shape the Python nodes return (coscene/sysstats.py) so the /nodes
// dashboard shows boards too. Real values only: memory (internal heap + PSRAM), chip, cores,
// Wi-Fi signal. No CPU-load figure (null) and no GPU; boards run no model stages.
inline void handleSysstats() {
  time_t now = time(nullptr);
  double t = now > 1600000000 ? double(now) : millis() / 1000.0;
  size_t heapTotal = heap_caps_get_total_size(MALLOC_CAP_8BIT), heapFree = heap_caps_get_free_size(MALLOC_CAP_8BIT);
  JsonDocument d;
  d["id"] = nodeId; d["node"] = nodeName;
  d["url"] = "http://" + WiFi.localIP().toString() + ":8765";
  d["sampled_at"] = t;
  d["cpu_name"] = String(ESP.getChipModel()) + " " + String(ESP.getCpuFreqMHz()) + " MHz";
  d["cores"] = ESP.getChipCores();
  d["os"] = String("ESP-IDF ") + esp_get_idf_version();
  d["arch"] = "xtensa"; d["python"] = "-"; d["hostname"] = nodeName; d["psutil"] = false; d["gpu_source"] = "none";
  JsonObject latest = d["latest"].to<JsonObject>();
  latest["t"] = t;
  latest["cpu"] = nullptr;
  latest["per_core"] = nullptr;
  JsonObject mem = latest["mem"].to<JsonObject>();
  mem["used_mb"] = double(heapTotal - heapFree) / 1048576.0;
  mem["total_mb"] = double(heapTotal) / 1048576.0;
  latest["gpus"].to<JsonArray>();
  latest["rssi_dbm"] = WiFi.RSSI();
  d["history"].to<JsonArray>();
  d["active"].to<JsonArray>();
  d["recent"].to<JsonArray>();
  d["active_tasks"] = 0;
  d["totals"]["started_at"] = t - millis() / 1000.0;
  d["totals"]["stages"].to<JsonObject>();
  JsonObject b = d["backends"].to<JsonObject>();
  b["face"] = "on compute nodes"; b["scheduler"] = "board"; b["offload"] = "always";
  int total, indexed; counts(total, indexed);
  d["photos"] = total; d["indexed"] = indexed; d["sd_status"] = status;
  sendJson(200, d);
}

// Register the peer API on the board's web server. Call once, before server.begin().
inline void begin(WebServer &web, const String &id, const String &name) {
  server = &web; nodeId = id; nodeName = name;
  // Coordinators fan every search out to the boards: Wi-Fi modem sleep added ~0.5 s per
  // request (and connect timeouts under load). The boards run on USB power in the demo.
  WiFi.setSleep(false);
  // Dashboards (/nodes on the GPU node) read boards from the browser: cross-origin.
  web.enableCORS(true);
  web.on("/api/info", HTTP_GET, handleInfo);
  web.on("/api/sysstats", HTTP_GET, handleSysstats);
  web.on("/api/local/search", HTTP_POST, handleSearch);
  web.onNotFound(handleOther);
  xTaskCreate([](void *) {
    for (;;) { poll(); vTaskDelay(pdMS_TO_TICKS(2500)); }
  }, "tf-card", 8192, nullptr, 1, nullptr);
}

// Bytes of a photo this board owns (embedded or on the card), for drawing it locally instead
// of requesting it from our own web server. Caller frees with free(). Thumbnail preferred.
inline uint8_t *readOwnPhoto(int id, size_t &len) {
  len = 0;
  Photo p;
  { Guard g; for (const auto &x : photos) if (x.id == id) { p = x; break; } }
  if (p.embedded && p.jpeg) {
    uint8_t *b = (uint8_t *)bigAlloc(p.size);
    if (b) { memcpy(b, p.jpeg, p.size); len = p.size; }
    return b;
  }
  if (!p.id || !cardMounted) return nullptr;
  { Guard g;
    for (const auto &t : thumbs) if (t.first == id) {
      uint8_t *b = (uint8_t *)bigAlloc(t.second.size());
      if (b) { memcpy(b, t.second.data(), t.second.size()); len = t.second.size(); }
      return b;
    } }
  File f = board.fs->open(p.path);
  if (!f || f.size() > MAX_IMAGE) { f.close(); return nullptr; }
  size_t n = f.size();
  uint8_t *b = (uint8_t *)bigAlloc(n);
  if (b && f.read(b, n) == n) len = n; else { free(b); b = nullptr; }
  f.close();
  return b;
}

// mDNS TXT records every board publishes, so coordinators include it in searches.
template <typename Mdns>
inline void announce(Mdns &mdns, uint16_t port) {
  mdns.addService("coscene", "tcp", port);
  mdns.addServiceTxt("coscene", "tcp", "id", nodeId.c_str());
  mdns.addServiceTxt("coscene", "tcp", "name", nodeName.c_str());
  mdns.addServiceTxt("coscene", "tcp", "clip", "off");
  mdns.addServiceTxt("coscene", "tcp", "face", FACE_MODEL);
  mdns.addServiceTxt("coscene", "tcp", "text", TEXT_MODEL);
  mdns.addServiceTxt("coscene", "tcp", "power", "0.1");
  mdns.addServiceTxt("coscene", "tcp", "helper", "0");
}

}  // namespace coscene
