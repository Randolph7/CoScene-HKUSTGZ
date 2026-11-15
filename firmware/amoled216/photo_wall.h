#pragma once
#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <JPEGDEC.h>
#include "voice_audio.h"
#include "voice_api.h"
#include "local_photos.h"

constexpr int MAX_PHOTOS = 60;
constexpr size_t MAX_JPEG = LOCAL_MAX_IMAGE;
struct Photo { int id; String base; String nodeId; };
Photo photos[MAX_PHOTOS];
int photoCount = 0, photoIndex = 0;
String nodeUrl;
float nodePower = 0;
bool mdnsReady = false, wasConnected = false, photoLoaded = false;
uint32_t lastConnect = 0, lastDiscover = 0, lastList = 0, lastTap = 0;
int listFailures = 0;
JPEGDEC jpeg;
String voiceQuestion;
bool voiceSubmitPending = false;
bool galleryRetryRequested = false;
bool faceResults = false;
bool personalResults = false;
String selectedFaceNode;
int selectedFaceId = 0;
int imageLeft = 0, imageTop = 0, imageWidth = 0, imageHeight = 0;
int photoTapX = 0, photoTapY = 0;
String listError;

void drawPersonalReference(int centerX, int top, int maxWidth, int maxHeight);
#include "ui.h"

String normalizedUrl(String url) {
  url.trim();
  while (url.endsWith("/")) url.remove(url.length() - 1);
  return url;
}

void footer() {
  uiGalleryControls(photoIndex, photoCount);
}

void galleryMessage(const String &text) {
  galleryNotice = text;
  Serial.println("[gallery] " + text);
  if (uiPage == UiPage::Gallery) uiGalleryStatus(text);
}

void redrawPage() {
  if (uiPage == UiPage::Home) uiHome();
  else if (uiPage == UiPage::Personal) uiPersonal();
  else if (uiPage == UiPage::Voice) uiVoice(millis());
  else if (uiPage == UiPage::Transcript) uiTranscript();
  else if (!photoLoaded) uiGalleryStatus(galleryNotice.isEmpty() ? "Finding photo node..." : galleryNotice);
}
void announceLocalNode() {
  if (!mdnsReady) return;
  coscene::announce(MDNS, LOCAL_HTTP_PORT);
  localMeshAnnounced = true;
  Serial.println("[mesh] CoScene AMOLED announced at http://" + WiFi.localIP().toString() + ":" + String(LOCAL_HTTP_PORT));
}

bool beginMeshDiscovery() {
  if (!mdnsReady) {
    String hostname = "coscene-" + localNodeId;
    mdnsReady = MDNS.begin(hostname.c_str());
  }
  if (mdnsReady && !localMeshAnnounced) announceLocalNode();
  return mdnsReady;
}

bool selectPhotoNode(const String &url) {
  HTTPClient http; http.setConnectTimeout(1500); http.setTimeout(3000);
  if (!http.begin(url + "/api/info")) return false;
  int code = http.GET(); VoiceResponseSink response(16384);
  bool ok = code == 200 && http.writeToStream(&response) > 0 && !response.overflow;
  http.end(); if (!ok) return false;
  JsonDocument doc;
  if (deserializeJson(doc, response.text)) return false;
  // A coordinator must be able to embed queries: a face model for "My photos" or the
  // OCR+BGE text model for voice/note search. Pure photo holders (other boards) are skipped.
  String face = doc["models"]["face"] | "", text = doc["models"]["text"] | "";
  bool hasFace = face.startsWith("insightface:"), hasText = text == "bge-small-zh-v1.5";
  // Other boards (the 4.3C, another AMOLED) announce the same models for their stored
  // vectors but cannot run them; they report power 0.1.
  float power = doc["power"] | 1.0f;
  if ((!hasFace && !hasText) || power < 1.0f) return false;
  // Several nodes qualify; the strongest one embeds queries fastest (the GPU PC, not the Jetson).
  if (!nodeUrl.isEmpty() && power <= nodePower) return true;
  nodeUrl = url; nodePower = power;
  Serial.println("[mesh] photo node " + nodeUrl + " power " + String(power, 1) + (hasFace ? " face" : "") + (hasText ? " text" : ""));
  return true;
}

bool discoverNode() {
  if (!beginMeshDiscovery()) return false;
  if (strlen(NODE_URL)) return selectPhotoNode(normalizedUrl(NODE_URL));
  nodeUrl = ""; nodePower = 0;
  int count = MDNS.queryService("coscene", "tcp");
  for (int i = 0; i < count; ++i) {
    IPAddress ip = MDNS.address(i);
    if (ip == IPAddress(0, 0, 0, 0) || ip == WiFi.localIP()) continue;
    selectPhotoNode("http://" + ip.toString() + ":" + String(MDNS.port(i)));
  }
  return !nodeUrl.isEmpty();
}

// A fans the query BACK to this node. Pump the local HTTP server while an
// outbound request waits, otherwise searches would deadlock on our own index.
bool runMeshOperation(bool (*function)()) {
  struct Operation { bool (*function)(); bool result = false; std::atomic<bool> done{false}; };
  Operation operation; operation.function = function;
  auto task = [](void *parameter) {
    auto *op = static_cast<Operation *>(parameter);
    op->result = op->function();
    op->done.store(true);
    vTaskDelete(nullptr);
  };
  if (xTaskCreate(task, "mesh-request", 16384, &operation, 1, nullptr) != pdPASS) return false;
  while (!operation.done.load()) { photoServer.handleClient(); delay(1); }
  return operation.result;
}

bool requestPhotoList() {
  listError = "Search failed";
  if (nodeUrl.isEmpty()) { listError = "Waiting for photo node"; return false; }
  if (!voiceResults && !personalResults && !faceResults) { listError = "Choose a reference photo"; return false; }
  HTTPClient http;
  http.useHTTP10(true); // Direct stream parsing needs an unchunked body.
  http.setConnectTimeout(3000);
  http.setTimeout(120000);
  if (!http.begin(nodeUrl + "/api/search")) return false;
  String body = "limit=" + String(MAX_PHOTOS);
  int code;
  if (voiceResults) {
    // The node embeds the question once (OCR+BGE text model) and fans the vector out to every
    // peer, the same path as the web UI; this board only sends the words it heard.
    body += "&q=" + voiceFormEncode(voiceQuestion);
    http.addHeader("Content-Type", "application/x-www-form-urlencoded");
    code = http.POST(body);
  } else if (faceResults) {
    if (selectedFaceNode.isEmpty() || selectedFaceId <= 0) {
      http.end(); listError = "Face reference missing"; return false;
    }
    body += "&face_node=" + voiceFormEncode(selectedFaceNode) + "&face_id=" + String(selectedFaceId);
    http.addHeader("Content-Type", "application/x-www-form-urlencoded");
    code = http.POST(body);
  } else {
    // Send the private reference, not an empty query (which would list all photos).
    File reference;
    size_t imageSize = PERSONAL_REFERENCE_SIZE;
    if (!imageSize && photoFs) {
      reference = photoFs->open("/identity/me.jpg");
      if (reference) imageSize = reference.size();
    }
    if (!imageSize || imageSize > LOCAL_MAX_IMAGE) {
      reference.close(); http.end(); listError = "Reference photo missing"; return false;
    }
    String boundary = "CoScenePersonal" + String(esp_random(), HEX);
    String prefix = "--" + boundary + "\r\nContent-Disposition: form-data; name=\"limit\"\r\n\r\n" + String(MAX_PHOTOS) +
                    "\r\n--" + boundary + "\r\nContent-Disposition: form-data; name=\"selfie\"; filename=\"me.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n";
    String suffix = "\r\n--" + boundary + "--\r\n";
    size_t size = prefix.length() + imageSize + suffix.length();
    auto *payload = static_cast<uint8_t *>(ps_malloc(size));
    if (!payload) { reference.close(); http.end(); listError = "Image memory unavailable"; return false; }
    memcpy(payload, prefix.c_str(), prefix.length());
    bool copied = true;
    if (PERSONAL_REFERENCE_SIZE) memcpy(payload + prefix.length(), PERSONAL_REFERENCE_JPEG, imageSize);
    else copied = reference.read(payload + prefix.length(), imageSize) == imageSize;
    reference.close();
    if (!copied) { free(payload); http.end(); listError = "Cannot read reference"; return false; }
    memcpy(payload + prefix.length() + imageSize, suffix.c_str(), suffix.length());
    http.addHeader("Content-Type", "multipart/form-data; boundary=" + boundary);
    Serial.printf("[personal] reference JPEG -> face model, %u bytes\n", unsigned(imageSize));
    code = http.POST(payload, size);
    free(payload);
  }
  Serial.printf("[personal] face search HTTP %d\n", code);
  if (code != 200 || http.getSize() > 96 * 1024) {
    Serial.printf("[wall] photo list HTTP %d, length %d\n", code, http.getSize());
    listError = code == 422 ? "Face query rejected" :
                code == 400 || code == 503 ? "Face model unavailable" :
                code == 502 ? "Encoding failed" : "Photo node unavailable";
    if (code == 422 && !faceResults) {
      VoiceResponseSink errorBody(4096);
      if (http.writeToStream(&errorBody) > 0 && !errorBody.overflow) {
        JsonDocument error;
        if (!deserializeJson(error, errorBody.text)) {
          String detail = error["detail"] | "";
          detail.toLowerCase();
          if (detail.indexOf("no face") >= 0 || detail.indexOf("exactly one face") >= 0)
            listError = "No face in reference";
        }
      }
    }
    http.end();
    return false;
  }
  JsonDocument filter;
  filter["results"][0]["photo_id"] = true;
  filter["results"][0]["kind"] = true;
  filter["results"][0]["node"]["url"] = true;
  filter["results"][0]["node"]["id"] = true;
  filter["llm_error"] = true;
  filter["nodes"][0]["error"] = true;
  filter["nodes"][0]["count"] = true;
  JsonDocument doc;
  VoiceResponseSink response(96 * 1024);
  int received = http.writeToStream(&response);
  http.end();
  auto err = deserializeJson(doc, response.text, DeserializationOption::Filter(filter));
  if (received <= 0 || response.overflow || err || !doc["results"].is<JsonArray>()) {
    Serial.printf("[wall] invalid photo list: %s\n", err.c_str());
    return false;
  }
  for (JsonObjectConst hit : doc["results"].as<JsonArrayConst>()) {
    String kind = hit["kind"] | "";
    // Never show an unfiltered date listing as if it matched the face or the question.
    if (voiceResults ? (kind != "text" && kind != "keyword") : kind != "face") {
      listError = voiceResults ? "Invalid text search result" : "Invalid face search result"; return false;
    }
  }
  {
    bool allFailed = doc["nodes"].is<JsonArray>() && doc["nodes"].size() > 0;
    for (JsonObject report : doc["nodes"].as<JsonArray>()) {
      if (report["error"].isNull()) allFailed = false;
    }
    if (allFailed) { listError = "Photo nodes unavailable"; Serial.println("[mesh] every node rejected/failed query"); return false; }
    bool semantic = false, keyword = false;
    for (JsonObject item : doc["results"].as<JsonArray>()) {
      String kind = item["kind"] | "";
      semantic |= kind == "semantic" || kind == "text" || kind == "clip";
      keyword |= kind == "keyword";
    }
    if (voiceResults) voiceResultLabel = semantic && keyword ? "MIXED RESULTS" :
                       semantic ? "VECTOR RESULTS" : keyword ? "KEYWORD RESULTS" : "VOICE RESULTS";
    if (!doc["llm_error"].isNull()) Serial.println("[voice] node AI unavailable; search used fallback");
  }
  String oldBase = photoCount ? photos[photoIndex].base : "";
  int oldId = photoCount ? photos[photoIndex].id : -1;
  photoCount = 0;
  int retained = -1;
  for (JsonObject item : doc["results"].as<JsonArray>()) {
    if (photoCount == MAX_PHOTOS) break;
    int id = item["photo_id"] | 0;
    if (id <= 0) continue;
    String base = normalizedUrl(item["node"]["url"] | "");
    // The coordinator deliberately returns an empty URL for its own photos.
    if (base.isEmpty()) base = nodeUrl;
    if (!base.startsWith("http://")) continue;
    photos[photoCount] = {id, base, item["node"]["id"] | ""};
    if (id == oldId && base == oldBase) retained = photoCount;
    ++photoCount;
  }
  photoIndex = retained < 0 ? 0 : retained;
  if (retained < 0) photoLoaded = false;
  Serial.printf("[wall] %d photos\n", photoCount);
  return true;
}

bool loadList() { return runMeshOperation(requestPhotoList); }

bool requestFacePhotoList() {
  if (!photoCount || !photoLoaded) return false;
  Photo source = photos[photoIndex];
  HTTPClient http; http.setConnectTimeout(2500); http.setTimeout(6000);
  if (!http.begin(source.base + "/api/photo/" + String(source.id) + "/meta")) return false;
  int code = http.GET(); VoiceResponseSink response(32768);
  bool ok = code == 200 && http.writeToStream(&response) > 0 && !response.overflow;
  http.end();
  JsonDocument filter; filter["width"] = true; filter["height"] = true;
  filter["faces"][0]["id"] = true; filter["faces"][0]["box"] = true;
  JsonDocument doc;
  if (!ok || deserializeJson(doc, response.text, DeserializationOption::Filter(filter))) {
    listError = "Face data unavailable"; return false;
  }
  JsonArrayConst faces = doc["faces"].as<JsonArrayConst>();
  if (faces.isNull() || !faces.size()) { listError = "No face in photo"; return false; }
  int faceId = 0;
  if (faces.size() == 1) faceId = faces[0]["id"] | 0;
  else {
    int width = doc["width"] | 0, height = doc["height"] | 0;
    if (width <= 0 || height <= 0 || imageWidth <= 0 || imageHeight <= 0) {
      listError = "Face data unavailable"; return false;
    }
    float x = float(photoTapX - imageLeft) * width / imageWidth;
    float y = float(photoTapY - imageTop) * height / imageHeight;
    float smallest = INFINITY;
    for (JsonObjectConst f : faces) {
      JsonArrayConst box = f["box"].as<JsonArrayConst>();
      if (box.size() != 4) continue;
      float left = box[0], top = box[1], right = box[2], bottom = box[3];
      float area = (right - left) * (bottom - top);
      if (x >= left && x <= right && y >= top && y <= bottom && area > 0 && area < smallest) {
        smallest = area; faceId = f["id"] | 0;
      }
    }
    if (faceId <= 0) { listError = "Tap a face in photo"; return false; }
  }
  if (faceId <= 0 || source.nodeId.isEmpty()) { listError = "Face reference missing"; return false; }
  selectedFaceNode = source.nodeId; selectedFaceId = faceId;
  faceResults = true; voiceResults = false;
  return requestPhotoList();
}

int drawJpegBlock(JPEGDRAW *block) {
  // JPEG edge blocks have padded row strides; do not display padding pixels.
  for (int row = 0; row < block->iHeight; ++row) {
    screen.draw16bitRGBBitmap(block->x, block->y + row,
                             block->pPixels + row * block->iWidth, block->iWidthUsed, 1);
  }
  // Only flush the full aligned canvas to CO5300 after decoding completes.
  return 1;
}

void drawPersonalReference(int centerX, int top, int maxWidth, int maxHeight) {
  uint8_t *owned = nullptr;
  const uint8_t *data = PERSONAL_REFERENCE_JPEG;
  size_t size = PERSONAL_REFERENCE_SIZE;
  if (!size && photoFs) {
    File f = photoFs->open("/identity/me.jpg");
    if (f && f.size() && f.size() <= LOCAL_MAX_IMAGE) {
      size = f.size(); owned = static_cast<uint8_t *>(ps_malloc(size));
      if (owned && f.read(owned, size) == size) data = owned;
      else size = 0;
    }
    f.close();
  }
  if (size && jpeg.openRAM(const_cast<uint8_t *>(data), size, drawJpegBlock)) {
    int width = jpeg.getWidth(), height = jpeg.getHeight(), divisor = 1;
    while (divisor < 8 && ((width + divisor - 1) / divisor > maxWidth ||
                          (height + divisor - 1) / divisor > maxHeight)) divisor *= 2;
    if (width > 0 && height > 0 && (width + divisor - 1) / divisor <= maxWidth &&
        (height + divisor - 1) / divisor <= maxHeight) {
      jpeg.setPixelType(RGB565_LITTLE_ENDIAN);
      jpeg.decode(centerX - (width + divisor - 1) / divisor / 2,
                  top + (maxHeight - (height + divisor - 1) / divisor) / 2,
                  divisor == 8 ? JPEG_SCALE_EIGHTH : divisor == 4 ? JPEG_SCALE_QUARTER : divisor == 2 ? JPEG_SCALE_HALF : 0);
    }
    jpeg.close();
  }
  free(owned);
}

bool requestPhoto() {
  photoLoaded = false;
  if (!photoCount) return false;
  int length = 0;
  size_t received = 0;
  uint8_t *bytes = nullptr;
  String self = "http://" + WiFi.localIP().toString() + ":" + String(LOCAL_HTTP_PORT);
  if (photos[photoIndex].base == self || photos[photoIndex].nodeId == localNodeId) {
    // Our own photo (embedded or TF card): read it directly, never HTTP to ourselves.
    bytes = coscene::readOwnPhoto(photos[photoIndex].id, received);
    length = int(received);
    if (!bytes) { galleryMessage("Photo left with its TF card"); return false; }
  } else {
    HTTPClient http;
    http.useHTTP10(true);
    http.setConnectTimeout(3000);
    http.setTimeout(6000);
    String url = photos[photoIndex].base + "/api/thumb/" + String(photos[photoIndex].id);
    if (!http.begin(url)) return false;
    int code = http.GET();
    length = http.getSize();
    if (code != 200 || length <= 0 || size_t(length) > MAX_JPEG) {
      Serial.printf("[wall] thumbnail HTTP %d, length %d\n", code, length);
      http.end();
      galleryMessage("Device with this photo is offline");
      return false;
    }
    bytes = static_cast<uint8_t *>(ps_malloc(length));
    if (!bytes) { http.end(); galleryMessage("Not enough image memory"); return false; }
    auto *stream = http.getStreamPtr();
    uint32_t started = millis();
    while (received < size_t(length) && millis() - started < 10000) {
      int available = stream->available();
      if (available > 0) {
        size_t chunk = min(size_t(available), size_t(length) - received);
        int got = stream->read(bytes + received, chunk);
        if (got > 0) received += got;
      } else if (!http.connected()) break;
      else delay(1);
    }
    http.end();
  }
  bool ok = false;
  if (received == size_t(length) && jpeg.openRAM(bytes, length, drawJpegBlock)) {
    int w = jpeg.getWidth(), h = jpeg.getHeight();
    if (w > 0 && h > 0 && w <= 1920 && h <= 1920) {
      int divisor = 1;
      while ((w + divisor - 1) / divisor > 240 || (h + divisor - 1) / divisor > 240) divisor *= 2;
      uiGalleryBase();
      jpeg.setPixelType(RGB565_LITTLE_ENDIAN);
      imageWidth = (w + divisor - 1) / divisor; imageHeight = (h + divisor - 1) / divisor;
      imageLeft = (480 - imageWidth) / 2; imageTop = 164 + (240 - imageHeight) / 2;
      ok = jpeg.decode(imageLeft, imageTop,
                       divisor == 8 ? JPEG_SCALE_EIGHTH : divisor == 4 ? JPEG_SCALE_QUARTER : divisor == 2 ? JPEG_SCALE_HALF : 0);
    }
    jpeg.close();
  }
  free(bytes);
  if (ok) { photoLoaded = true; galleryNotice = ""; footer(); Serial.printf("[gallery] displayed photo %d\n", photos[photoIndex].id); }
  else galleryMessage("Could not open this photo");
  return ok;
}

bool showPhoto() { return runMeshOperation(requestPhoto); }

void searchPhotoFace(int16_t x, int16_t y) {
  photoTapX = x; photoTapY = y;
  bool previousVoice = voiceResults, previousFace = faceResults;
  String previousNode = selectedFaceNode;
  int previousId = selectedFaceId;

  uiPill(120, 134, 240, "FINDING SAME PERSON", UI_MINT, RGB565(21, 57, 58));
  screen.flush();
  listError = "Face search failed";
  if (!runMeshOperation(requestFacePhotoList)) {
    voiceResults = previousVoice; faceResults = previousFace;
    selectedFaceNode = previousNode; selectedFaceId = previousId;
    Serial.println("[personal] " + listError);
    uiPill(120, 134, 240, listError, UI_ORANGE, RGB565(21, 57, 58));
    footer();
    return;
  }
  lastList = millis();
  photoLoaded = false;
  if (photoCount) showPhoto();
  else galleryMessage("No matching people");
}

void beginWall() {
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  beginLocalPhotos();
  lastConnect = millis();
  uiPage = UiPage::Home;
  uiHome();
  Serial.println("[ui] personal face search / classroom note voice search");
  Serial.println(voiceBeginMic() ? "[voice] microphone initialized" : "[voice] microphone init failed; tap will retry");
}

void voiceFail(const String &reason) {
  voiceState = VoiceState::Error; voiceStatus = reason;
  voiceSubmitPending = false;
  voiceReleaseAudio();
  Serial.println("[voice] " + reason);
  uiVoice(millis());
}

String pendingTranscript;
bool requestSpeechTranscription() { return voiceTranscribe(pendingTranscript); }

void submitVoiceSearch() {
  voiceSubmitPending = false;
  if (voiceCaptureError.load()) { voiceFail("Microphone read failed"); return; }
  if (voicePcmBytes < VOICE_RATE) { voiceFail("Too short: speak longer"); return; }
  Serial.printf("[voice] captured %u bytes / %u ms\n", unsigned(voicePcmBytes), unsigned(voicePcmBytes * 500 / VOICE_RATE));
  double audioGain = voiceNormalizePcm(reinterpret_cast<int16_t *>(voiceWav + 44), voicePcmBytes / 2);
  Serial.printf("[voice] PCM normalization gain=%.2f\n", audioGain);
  voiceState = VoiceState::Transcribing; voiceStatus = "Sending audio to DeepSeek";
  uiVoice(millis());
  pendingTranscript = "";
  bool ok = runMeshOperation(requestSpeechTranscription);
  voiceReleaseAudio();
  if (!ok) { voiceFail(voiceApiError); return; }
  voiceQuestion = pendingTranscript;
  pendingTranscript = "";
  transcriptRows = transcriptWrap(voiceQuestion.c_str(), voiceQuestion.length());
  transcriptPage = 0; transcriptNotice = "";
  voiceState = VoiceState::Idle; voiceStatus = "Speech recognized";
  uiPage = UiPage::Transcript;
  uiTranscript();
}

void searchRecognizedText() {
  // Only an explicit confirmation sends the unmodified transcript to the node.
  if (voiceQuestion.isEmpty()) return;
  if (WiFi.status() != WL_CONNECTED) {
    transcriptNotice = "Wi-Fi disconnected";
    uiTranscript(); return;
  }
  voiceState = VoiceState::Searching; voiceStatus = "Searching your words";
  uiPage = UiPage::Voice;
  uiVoice(millis());
  if (nodeUrl.isEmpty() && !runMeshOperation(discoverNode)) {
    voiceState = VoiceState::Idle; transcriptNotice = "Photo node not found";
    uiPage = UiPage::Transcript; uiTranscript(); return;
  }
  voiceResults = true;
  faceResults = false;
  personalResults = false;
  galleryRetryRequested = false;
  photoLoaded = false;
  if (!loadList()) {
    voiceResults = false;
    voiceState = VoiceState::Idle;
    transcriptNotice = listError;
    uiPage = UiPage::Transcript;
    uiTranscript();
    return;
  }
  uiPage = UiPage::Gallery;
  lastList = millis();
  if (!photoCount) galleryMessage("No matching photos");
  else { showPhoto(); }
}

void stepPhoto(int delta) {
  if (!photoCount) return;
  photoIndex = (photoIndex + photoCount + delta) % photoCount;
  showPhoto();
}

void handleUiTap(int16_t x, int16_t y) {
  if (uiPage == UiPage::Home) {
    if (x >= 44 && x <= 436 && y >= 146 && y <= 257) {
      uiPage = UiPage::Personal;
      voiceResults = faceResults = false;
      personalResults = true;
      selectedFaceNode = ""; selectedFaceId = 0;
      galleryRetryRequested = false;
      photoLoaded = false; photoCount = 0;
      lastList = millis() - 60000;
      Serial.println("[ui] personal reference photo");
      uiPersonal();
    } else if (x >= 44 && x <= 436 && y >= 270 && y <= 381) {
      uiPage = UiPage::Voice;
      voiceState = VoiceState::Idle;
      voiceStatus = "Say a knowledge point";
      Serial.println("[ui] voice search entry");
      uiVoice(millis());
    }
    return;
  }
  if (x >= 96 && x <= 172 && y >= 42 && y <= 100) {
    voiceStop.store(true);
    voiceSubmitPending = false;
    voiceState = VoiceState::Idle;
    if (uiPage == UiPage::Gallery && (faceResults || personalResults)) {
      faceResults = voiceResults = false;
      selectedFaceNode = ""; selectedFaceId = 0;
      photoLoaded = false; photoCount = 0;
      personalResults = true;
      galleryRetryRequested = false;
      uiPage = UiPage::Personal;
      uiPersonal();
    } else if (uiPage == UiPage::Gallery && voiceResults && !voiceQuestion.isEmpty()) {
      uiPage = UiPage::Transcript;
      transcriptNotice = "";
      uiTranscript();
    } else {
      uiPage = UiPage::Home;
      uiHome();
    }
    return;
  }
  if (uiPage == UiPage::Personal) {
    if (x >= 76 && x <= 404 && y >= 364 && y <= 420) {
      uiPage = UiPage::Gallery;
      voiceResults = faceResults = false;
      personalResults = true;
      galleryRetryRequested = true;
      photoLoaded = false; photoCount = 0;
     
      lastList = millis() - 60000;
      galleryMessage(localIdentityReady ? "Finding matching faces..." : "Reference photo missing");
    }
  } else if (uiPage == UiPage::Voice) {
    int dx = x - 240, dy = y - 245;
    if (dx * dx + dy * dy <= 75 * 75) {
      if (voiceState == VoiceState::Recording) {
        voiceStop.store(true);
      } else {
        if (WiFi.status() != WL_CONNECTED) { voiceFail("Wi-Fi disconnected"); return; }
        // Recording and cloud ASR do not need a photo/vector node. Check A only
        // after the user confirms the transcript and requests photo search.
        if (!strlen(DEEPSEEK_API_KEY)) { voiceFail("API key not configured"); return; }
        voiceState = VoiceState::Recording;
        voiceStatus = "Speak, then tap to finish";
        voiceLevel = 0; voiceElapsed = 0;
        // Draw 0s before enabling DMA; slow full-screen drawing must not
        // consume the first seconds of the user's recording.
        uiVoice(millis());
        if (!voiceStartCapture()) { voiceFail("Microphone unavailable"); return; }
        voiceSubmitPending = true;
        voiceStarted = millis();
        lastAnimation = voiceStarted;
        return;
      }
      uiVoice(millis());
    }
  } else if (uiPage == UiPage::Transcript) {
    if (y >= 388 && y <= 436) {
      if (x >= 104 && x <= 232) {
        uiPage = UiPage::Voice;
        voiceState = VoiceState::Idle;
        voiceStatus = "Tap mic to record again";
        uiVoice(millis());
      } else if (x >= 248 && x <= 376) searchRecognizedText();
    } else if (y >= 344 && y <= 378) {
      if (x >= 104 && x <= 164 && transcriptPage) --transcriptPage;
      else if (x >= 316 && x <= 376 && transcriptPage + 1 < transcriptPageCount()) ++transcriptPage;
      uiTranscript();
    }
  } else if (uiPage == UiPage::Gallery) {
    if (!photoLoaded) {
      if (y >= 165 && y <= 405) { lastList = millis() - 60000; galleryRetryRequested = true; }
      return;
    }
    if (x >= imageLeft && x < imageLeft + imageWidth && y >= imageTop && y < imageTop + imageHeight) {
      searchPhotoFace(x, y);
      return;
    }
    if (y >= 410 && y <= 458 && x >= 108 && x <= 372) {
      if (x < 190) stepPhoto(-1);
      else if (x > 290) stepPhoto(1);
    }
  }
}

void updateWall() {
  // Socket reads can block for seconds. Keep them out of microphone capture.
  if (!voiceCapturing.load() && !(uiPage == UiPage::Voice && voiceState == VoiceState::Recording))
    photoServer.handleClient();
  uint32_t now = millis();
  int16_t x, y;
  // One press = one action, decided when the finger lifts: a horizontal drag on a photo
  // browses (swipe), anything else is a tap at the press point. Pages never swipe.
  static bool touching = false;
  static int16_t startX = 0, startY = 0, lastX = 0, lastY = 0;
  static uint32_t lastTouchSample = 0;
  if (readTap(x, y)) {
    if (!touching) { touching = true; startX = lastX = x; startY = lastY = y; }
    else { lastX = x; lastY = y; }
    lastTouchSample = now;
  } else if (touching && now - lastTouchSample > 120) {
    touching = false;
    int dx = lastX - startX, dy = lastY - startY;
    if (uiPage == UiPage::Gallery && photoLoaded && abs(dx) >= 70 && abs(dx) > 2 * abs(dy)) {
      stepPhoto(dx < 0 ? 1 : -1);          // finger moves left -> next photo
    } else if (now - lastTap >= 450) {
      lastTap = now;
      handleUiTap(startX, startY);
    }
  }
  now = millis(); // Touch handlers can render or fetch an image; refresh the timestamp.
  if (!voiceCapturing.load() && uiPage != UiPage::Voice) voiceReleaseAudio();
  if (uiPage == UiPage::Voice && voiceState == VoiceState::Recording && !voiceCapturing.load() && voiceSubmitPending) {
    submitVoiceSearch();
    return;
  }
  if (uiPage == UiPage::Voice && voiceState == VoiceState::Recording && now - lastAnimation >= 120) {
    lastAnimation = now;
    voiceElapsed = min(uint32_t(VOICE_MAX_SECONDS * 1000), now - voiceStarted);
    voiceLevel = voicePeak.load();
    voiceStatus = voiceElapsed < 600 ? "Speak, then tap to finish" :
                  voiceRms.load() < 200 ? "Speak closer to the mic" : "Listening - tap to finish";
    uiVoice(now, true);
    lastAnimation = millis();
  }
  // No Wi-Fi maintenance, discovery or indexing while the recorder runs.
  if (voiceCapturing.load()) return;
  if (coscene::statusChanged.exchange(false) && uiPage == UiPage::Home) uiHome();
  if (WiFi.status() == WL_CONNECTED && !nodeUrl.isEmpty()) coscene::maybeIndex(nodeUrl);
  if (WiFi.status() != WL_CONNECTED) {
    if (wasConnected) {
      wasConnected = false;
      nodeUrl = "";
      serviceReady = false;
      connectionLabel = "RECONNECTING WI-FI";
      photoCount = 0;
      photoLoaded = false;
      galleryNotice = "Wi-Fi disconnected";
      if (mdnsReady) MDNS.end();
      mdnsReady = false;
      localMeshAnnounced = false;
      redrawPage();
    }
    if (now - lastConnect >= 20000) {
      lastConnect = now;
      WiFi.reconnect();
      connectionLabel = "WAITING FOR WI-FI";
      if (uiPage == UiPage::Home) uiHome();
      Serial.println("[wall] Wi-Fi retry");
    }
    return;
  }
  if (!wasConnected) {
    wasConnected = true;
    configTime(0, 0, "ntp.aliyun.com", "pool.ntp.org", "time.cloudflare.com");
    lastDiscover = now - 10000;
    connectionLabel = "FINDING PHOTO NODE";
    if (uiPage == UiPage::Home) uiHome();
    Serial.println("[wall] Wi-Fi " + WiFi.localIP().toString());
    // Announce even when no helper is available or the microphone page is open.
    beginMeshDiscovery();
  }
  if (nodeUrl.isEmpty()) {
    // Discovery resumes on Home / Gallery; microphone and transcript pages
    // remain usable without any photo service.
    if (uiPage == UiPage::Voice || uiPage == UiPage::Transcript) return;
    if (now - lastDiscover >= 10000) {
      lastDiscover = now;
      if (discoverNode()) {
        lastList = millis() - 60000;
        listFailures = 0;
        serviceReady = true;
        connectionLabel = "PHOTO NODE FOUND";
        galleryNotice = "Loading photos...";
      } else {
        serviceReady = false;
        connectionLabel = "WAITING FOR PHOTO NODE";
        galleryNotice = "Waiting for photo node";
      }
      redrawPage();
    }
    return;
  }
  if (uiPage != UiPage::Gallery) return;
  // Reference and voice searches repeat only when the user explicitly retries.
  if ((!voiceResults && !personalResults && now - lastList >= 60000) || galleryRetryRequested) {
    galleryRetryRequested = false;
    lastList = now;
    if (loadList()) {
      listFailures = 0;
      serviceReady = true;
      connectionLabel = "CONNECTED TO MESH";
      if (!photoCount) { photoLoaded = false; galleryMessage(voiceResults ? "No matching photos" : "No matching people"); }
      else if (!photoLoaded) { showPhoto(); }
      else footer();
    } else {
      photoLoaded = false;
      galleryMessage(listError);
      if (++listFailures >= 2) {
        nodeUrl = "";
        serviceReady = false;
        connectionLabel = "FINDING PHOTO NODE";
        lastDiscover = millis();
      }
    }
    return;
  }
}
