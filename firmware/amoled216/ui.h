#pragma once
#include "CoSceneSans13.h"
#include "transcript_layout.h"

// All controls are inside the circular panel's safe area. Artwork is drawn
// locally with GFX primitives; no downloaded images or animation assets.
constexpr uint16_t UI_BG = RGB565(8, 17, 31);
constexpr uint16_t UI_INK = RGB565(235, 246, 255);
constexpr uint16_t UI_MUTED = RGB565(143, 163, 187);
constexpr uint16_t UI_MINT = RGB565(87, 229, 196);
constexpr uint16_t UI_ORANGE = RGB565(255, 164, 119);
constexpr uint16_t UI_BLUE = RGB565(108, 161, 255);
enum class UiPage { Home, Personal, Voice, Transcript, Gallery };
enum class VoiceState { Idle, Recording, Transcribing, Searching, Error };
UiPage uiPage = UiPage::Home;
VoiceState voiceState = VoiceState::Idle;
String voiceStatus;
uint32_t voiceLevel = 0, voiceElapsed = 0;
bool voiceResults = false;
String voiceResultLabel = "VOICE RESULTS";
String connectionLabel = "CONNECTING WI-FI";
bool serviceReady = false;
String galleryNotice;
uint32_t voiceStarted = 0, lastAnimation = 0;
size_t transcriptPage = 0;
std::vector<TranscriptLine> transcriptRows;
String transcriptNotice;

void uiChinese(int x, int baseline, const String &text, uint16_t color = UI_INK) {
  screen.setFont(u8g2_font_unifont_h_chinese);
  screen.setUTF8Print(true);
  screen.setTextSize(2);
  screen.setTextColor(color);
  screen.setTextWrap(false);
  screen.setCursor(x, baseline);
  screen.print(text);
  screen.setFont();
  screen.setUTF8Print(false);
}

void uiText(int x, int y, const String &text, uint16_t color = UI_INK, bool heading = false) {
  screen.setTextSize(heading ? 1 : 2);
  screen.setTextColor(color);
  screen.setTextWrap(false);
  if (heading) {
    screen.setFont(&CoSceneSans13);
    screen.setCursor(x, y + 25);
  } else {
    screen.setFont();
    screen.setCursor(x, y);
  }
  screen.print(text);
  screen.setFont();
}

void uiCentered(int y, const String &text, uint16_t color = UI_INK, bool heading = false) {
  screen.setTextSize(heading ? 1 : 2);
  if (heading) screen.setFont(&CoSceneSans13);
  else screen.setFont();
  int16_t x1, y1;
  uint16_t w, h;
  screen.getTextBounds(text, 0, 0, &x1, &y1, &w, &h);
  uiText((480 - int(w)) / 2 - x1, y, text, color, heading);
}

void uiBackdrop() {
  for (int y = 0; y < 480; ++y) {
    screen.drawFastHLine(0, y, 480, RGB565(8 + y / 120, 17 + y / 80, 31 + y / 40));
  }
  screen.drawCircle(240, 240, 232, RGB565(26, 45, 64));
  screen.drawCircle(240, 240, 226, RGB565(18, 34, 50));
  // A constellation of locally connected devices.
  screen.drawLine(55, 230, 78, 187, RGB565(35, 67, 77));
  screen.drawLine(403, 285, 426, 233, RGB565(48, 52, 76));
  screen.fillCircle(55, 230, 3, UI_MINT);
  screen.fillCircle(78, 187, 2, UI_BLUE);
  screen.fillCircle(403, 285, 2, UI_ORANGE);
  screen.fillCircle(426, 233, 3, UI_BLUE);
}

void uiPill(int x, int y, int w, const String &label, uint16_t color, uint16_t fill) {
  screen.fillRoundRect(x, y, w, 30, 15, fill);
  uiText(x + (w - int(label.length()) * 12) / 2, y + 8, label, color);
}

void uiBack() {
  screen.fillRoundRect(104, 49, 60, 44, 22, RGB565(28, 45, 62));
  screen.drawLine(142, 61, 132, 71, UI_INK);
  screen.drawLine(132, 71, 142, 81, UI_INK);
  uiText(183, 63, "CoScene", UI_MUTED);
}

void uiAvatar(int cx, int cy, uint16_t color, uint16_t fill) {
  screen.fillCircle(cx, cy, 31, fill);
  screen.fillCircle(cx, cy - 8, 9, color);
  screen.fillRoundRect(cx - 17, cy + 6, 34, 17, 9, color);
  screen.fillCircle(cx + 24, cy - 24, 7, UI_BG);
  screen.drawLine(cx + 21, cy - 24, cx + 23, cy - 21, UI_MINT);
  screen.drawLine(cx + 23, cy - 21, cx + 28, cy - 27, UI_MINT);
}

void uiMic(int cx, int cy, uint16_t color, uint16_t fill) {
  screen.fillRoundRect(cx - 8, cy - 19, 16, 29, 8, color);
  screen.drawRoundRect(cx - 15, cy - 12, 30, 30, 14, color);
  screen.fillRect(cx - 17, cy - 14, 34, 12, fill);
  screen.fillRoundRect(cx - 8, cy - 19, 16, 29, 8, color);
  screen.fillRect(cx - 1, cy + 18, 3, 8, color);
  screen.fillRoundRect(cx - 10, cy + 25, 21, 3, 1, color);
}

void uiPhotoArt(int x, int y, uint16_t color) {
  screen.drawRoundRect(x + 6, y - 5, 32, 38, 5, color);
  screen.fillRoundRect(x, y, 32, 38, 5, RGB565(22, 63, 64));
  screen.drawRoundRect(x, y, 32, 38, 5, color);
  screen.fillCircle(x + 22, y + 10, 3, color);
  screen.fillTriangle(x + 4, y + 29, x + 13, y + 16, x + 23, y + 29, color);
  screen.drawFastHLine(x + 6, y + 33, 19, color);
}

void uiHome() {
  uiBackdrop();
  uiCentered(36, "CoScene", UI_INK, true);
  uiCentered(76, sdStatus.length() ? sdStatus : String("YOUR MOMENTS, CONNECTED"), sdStatus.length() ? UI_MINT : UI_MUTED);
  uiPill(108, 103, 264, connectionLabel, serviceReady ? UI_MINT : UI_ORANGE, RGB565(24, 41, 53));

  screen.fillRoundRect(44, 146, 392, 111, 26, RGB565(17, 55, 57));
  screen.drawRoundRect(44, 146, 392, 111, 26, RGB565(45, 104, 96));
  uiAvatar(91, 197, UI_MINT, RGB565(27, 79, 76));
  uiText(142, 157, "My photos", UI_INK, true);
  uiText(143, 198, "Find matching faces", RGB565(168, 207, 200));
  uiText(143, 229, "MY REFERENCE  >", UI_MINT);
  uiPhotoArt(381, 160, RGB565(74, 146, 128));

  screen.fillRoundRect(44, 270, 392, 111, 26, RGB565(56, 35, 48));
  screen.drawRoundRect(44, 270, 392, 111, 26, RGB565(111, 68, 71));
  screen.fillCircle(91, 322, 31, RGB565(94, 52, 57));
  uiMic(91, 320, UI_ORANGE, RGB565(94, 52, 57));
  uiText(142, 281, "Voice search", UI_INK, true);
  uiText(143, 322, "Find class notes", RGB565(219, 183, 176));
  uiText(143, 353, "TAP TO SPEAK  >", UI_ORANGE);
  const int heights[] = {8, 15, 24, 13, 6};
  for (int i = 0; i < 5; ++i) screen.fillRoundRect(397 + i * 5, 295 - heights[i] / 2, 3, heights[i], 1, UI_ORANGE);
  uiCentered(410, "One mesh. Your moments.", UI_MUTED);
  screen.flush();
}

void uiPersonal() {
  uiBackdrop(); uiBack();
  uiCentered(103, "My photo reference", UI_INK, true);
  screen.fillRoundRect(154, 146, 172, 174, 18, RGB565(20, 43, 50));
  drawPersonalReference(240, 151, 162, 164);
  uiCentered(333, localIdentityReady ? "Reference photo ready" : "Add /identity/me.jpg", UI_MUTED);
  screen.fillRoundRect(76, 364, 328, 56, 28, UI_MINT);
  uiCentered(379, "Find my photos", UI_BG, true);
  uiCentered(437, "FACE VECTOR MATCHING", UI_MUTED);
  screen.flush();
}

void uiVoice(uint32_t now, bool recordingUpdate = false) {
  if (!recordingUpdate) {
    uiBackdrop(); uiBack();
    uiCentered(104, "Say it your way", UI_INK, true);
  }
  const bool active = voiceState == VoiceState::Recording;
  const bool busy = voiceState == VoiceState::Transcribing || voiceState == VoiceState::Searching;
  String pill = active ? "RECORDING " + String(voiceElapsed / 1000) + " / 12s" :
                voiceState == VoiceState::Transcribing ? "RECOGNIZING SPEECH" :
                voiceState == VoiceState::Searching ? "FINDING PHOTOS" : "VOICE PHOTO SEARCH";
  uiPill(102, 146, 276, pill, UI_ORANGE, RGB565(64, 40, 47));
  const int phase = (now / 120) % 16;
  if (!recordingUpdate) {
  screen.drawCircle(240, 245, 64 + (active ? phase / 6 : 0), RGB565(67, 47, 66));
  screen.drawCircle(240, 245, 68 + (active ? phase / 16 : 0), RGB565(38, 38, 58));
  screen.fillCircle(240, 245, 57, UI_ORANGE);
  uiMic(240, 241, RGB565(57, 34, 43), UI_ORANGE);
  if (active) {
    screen.fillRoundRect(231, 227, 18, 22, 3, RGB565(57, 34, 43));
  }
  } else {
    // Only clear moving content; rebuilding the gradient and ornaments for
    // every microphone frame delays the clock and touch handling.
    for (int y = 326; y <= 362; ++y)
      screen.drawFastHLine(150, y, 180, RGB565(8 + y / 120, 17 + y / 80, 31 + y / 40));
    for (int y = 407; y <= 427; ++y)
      screen.drawFastHLine(44, y, 392, RGB565(8 + y / 120, 17 + y / 80, 31 + y / 40));
  }
  for (int i = 0; i < 17; ++i) {
    int distance = abs(i - 8);
    int height = active ? 5 + min(30, int(voiceLevel * (9 - distance) / 2500)) :
                 busy ? 7 + ((i * 7 + phase * 3) % 24) : 6;
    screen.fillRoundRect(159 + i * 10, 344 - height / 2, 5, height, 2, i % 3 ? UI_ORANGE : UI_BLUE);
  }
  if (!recordingUpdate)
    uiCentered(379, active ? "Tap mic to finish" : busy ? "Please wait..." : "Tap mic to record", UI_INK);
  uiCentered(409, voiceStatus.isEmpty() ? "Say a knowledge point" : voiceStatus,
             voiceState == VoiceState::Error ? UI_ORANGE : UI_MUTED);
  screen.flush();
}

size_t transcriptPageCount() { return (transcriptRows.size() + 3) / 4; }

void uiTranscript() {
  uiBackdrop(); uiBack();
  uiChinese(176, 131, "识别结果");
  screen.fillRoundRect(52, 151, 376, 184, 22, RGB565(17, 44, 57));
  screen.drawRoundRect(52, 151, 376, 184, 22, RGB565(44, 93, 102));
  for (size_t row = 0; row < 4; ++row) {
    size_t index = transcriptPage * 4 + row;
    if (index >= transcriptRows.size()) break;
    auto line = transcriptRows[index];
    int x = 80;
    for (size_t at = line.begin; at < line.end;) {
      auto glyph = transcriptGlyph(voiceQuestion.c_str(), voiceQuestion.length(), at);
      if (glyph.codepoint != '\r') {
        // The font uses 16-bit Unicode. Unsupported supplementary glyphs have
        // an explicit placeholder; never alter the original search question.
        String rendered = glyph.codepoint > 0xffff || glyph.codepoint < 0x20 ? "?" :
                          glyph.codepoint == '?' && uint8_t(voiceQuestion[at]) >= 0x80 ? "?" :
                          voiceQuestion.substring(at, at + glyph.bytes);
        uiChinese(x, 193 + row * 42, rendered);
        x += transcriptGlyphWidth(glyph.codepoint);
      }
      at += glyph.bytes;
    }
  }
  size_t pages = transcriptPageCount();
  if (pages > 1) {
    screen.fillRoundRect(104, 344, 60, 34, 17, RGB565(28, 45, 62));
    screen.fillRoundRect(316, 344, 60, 34, 17, RGB565(28, 45, 62));
    uiText(128, 354, "<", transcriptPage ? UI_MINT : UI_MUTED);
    uiText(340, 354, ">", transcriptPage + 1 < pages ? UI_MINT : UI_MUTED);
    uiCentered(354, String(int(transcriptPage + 1)) + " / " + String(int(pages)), UI_MUTED);
  } else {
    uiCentered(354, "Check the words, then search", UI_MUTED);
  }
  screen.fillRoundRect(104, 388, 128, 48, 24, RGB565(59, 42, 49));
  screen.fillRoundRect(248, 388, 128, 48, 24, UI_MINT);
  uiChinese(136, 422, "重录", UI_ORANGE);
  uiChinese(280, 422, "搜索", UI_BG);
  if (!transcriptNotice.isEmpty()) uiCentered(450, transcriptNotice, UI_ORANGE);
  screen.flush();
}

void uiGalleryBase() {
  uiBackdrop(); uiBack();
  uiCentered(98, voiceResults ? "Found notes" : faceResults ? "Same person" : "My photos", UI_INK, true);
  uiPill(120, 134, 240, voiceResults ? voiceResultLabel : "FACE VECTOR RESULTS", UI_MINT, RGB565(21, 57, 58));
  screen.fillRoundRect(65, 162, 350, 244, 18, RGB565(20, 33, 47));
}

void uiGalleryStatus(const String &text) {
  uiGalleryBase();
  uiPhotoArt(222, 222, UI_BLUE);
  uiCentered(285, text, UI_MUTED);
  uiCentered(329, "Tap here to retry", UI_MINT);
  screen.flush();
}

void uiGalleryControls(int index, int count) {
  // Swipe left/right on the photo (or tap < >) to browse; there is no autoplay.
  screen.fillRoundRect(108, 410, 264, 42, 21, RGB565(30, 47, 65));
  uiText(124, 425, "<", UI_MINT);
  uiText(344, 425, ">", UI_MINT);
  uiCentered(425, String(index + 1) + " / " + String(count), UI_INK);
  screen.flush();
}
