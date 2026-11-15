#pragma once
#include <cstddef>
#include <cstdint>
#include <vector>

struct TranscriptGlyph { uint32_t codepoint; size_t bytes; };
struct TranscriptLine { size_t begin, end; };

// Decode one scalar without ever splitting a UTF-8 character at a page edge.
// Invalid bytes display as '?' while the original query remains untouched.
inline TranscriptGlyph transcriptGlyph(const char *text, size_t length, size_t at) {
  if (at >= length) return {0, 0};
  uint8_t lead = uint8_t(text[at]);
  if (lead < 0x80) return {lead, 1};
  size_t n = lead >= 0xc2 && lead <= 0xdf ? 2 :
             lead >= 0xe0 && lead <= 0xef ? 3 :
             lead >= 0xf0 && lead <= 0xf4 ? 4 : 0;
  if (!n || n > length - at) return {'?', 1};
  uint32_t cp = lead & (0x7f >> n);
  for (size_t i = 1; i < n; ++i) {
    uint8_t b = uint8_t(text[at + i]);
    if ((b & 0xc0) != 0x80) return {'?', 1};
    cp = (cp << 6) | (b & 0x3f);
  }
  if ((n == 2 && cp < 0x80) || (n == 3 && cp < 0x800) ||
      (n == 4 && cp < 0x10000) || cp > 0x10ffff ||
      (cp >= 0xd800 && cp <= 0xdfff)) return {'?', 1};
  return {cp, n};
}

inline int transcriptGlyphWidth(uint32_t cp) {
  return cp < 0x80 ? 16 : 32; // 2x Unifont, with conservative non-ASCII spacing.
}

inline std::vector<TranscriptLine> transcriptWrap(const char *text, size_t length, int width = 320) {
  std::vector<TranscriptLine> lines;
  size_t begin = 0, at = 0;
  int used = 0;
  while (at < length) {
    auto glyph = transcriptGlyph(text, length, at);
    if (glyph.codepoint == '\n') {
      lines.push_back({begin, at});
      at += glyph.bytes; begin = at; used = 0;
      continue;
    }
    int advance = glyph.codepoint == '\r' ? 0 : transcriptGlyphWidth(glyph.codepoint);
    if (used && used + advance > width) {
      lines.push_back({begin, at});
      begin = at; used = 0;
    }
    used += advance;
    at += glyph.bytes;
  }
  lines.push_back({begin, at});
  return lines;
}
