#pragma once
// This board as a CoScene photo node: its TF card (hot-pluggable) plus the embedded personal
// reference. The node logic lives in the shared CoSceneNode library; only the card wiring
// and the embedded photo are board specific.
#include <SD.h>
#include <SPI.h>
#include <WebServer.h>
#include <CoSceneNode.h>
#include "personal_reference.h"

// Waveshare schematic: SD MOSI=1, SCK=2, MISO=3, CS=41.
SPIClass photoSpi(HSPI); // SPI3: keep SD separate from the QSPI display on SPI2.
fs::FS *photoFs = nullptr;     // card filesystem while mounted (/identity/me.jpg fallback)
constexpr uint16_t LOCAL_HTTP_PORT = 8765;
WebServer photoServer(LOCAL_HTTP_PORT);
constexpr size_t LOCAL_MAX_IMAGE = 2 * 1024 * 1024;
String localNodeId;
bool localIdentityReady = PERSONAL_REFERENCE_SIZE > 0;
bool localMeshAnnounced = false;
String &sdStatus = coscene::status;

bool localUnitVector(JsonArrayConst values, std::vector<float> &out) { return coscene::unitVector(values, out); }

bool mountCard() {
  if (!SD.begin(41, photoSpi, 10000000)) return false;
  photoFs = &SD;
  return true;
}
void unmountCard() { SD.end(); photoFs = nullptr; }

// The personal reference joins the mesh as photo 1 and is indexed on the compute nodes.
void beginSharedReference() {
  if (PERSONAL_REFERENCE_SIZE) coscene::addEmbedded("me.jpg", PERSONAL_REFERENCE_JPEG, PERSONAL_REFERENCE_SIZE);
}

void beginLocalPhotos() {
  localNodeId = "amoled-" + String(uint32_t(ESP.getEfuseMac()), HEX);
  coscene::board.mount = mountCard;
  coscene::board.unmount = unmountCard;
  coscene::board.fs = &SD;
  beginSharedReference();
  photoSpi.begin(2, 3, 1, 41);
  coscene::begin(photoServer, localNodeId, "CoScene AMOLED");
  photoServer.begin();
  Serial.printf("[mesh] HTTP server listening on port %u\n", unsigned(LOCAL_HTTP_PORT));
}
