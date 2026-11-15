#include <cassert>
#include <string>
#include "transcript_layout.h"

static void check(const std::string &s) {
  auto lines = transcriptWrap(s.data(), s.size());
  size_t consumed = 0;
  for (auto line : lines) {
    // A line break may consume a literal newline, but never a partial scalar.
    if (line.begin != consumed) { assert(s[consumed] == '\n'); ++consumed; }
    assert(line.begin == consumed);
    int width = 0;
    for (size_t at = line.begin; at < line.end;) {
      auto g = transcriptGlyph(s.data(), s.size(), at);
      assert(g.bytes && at + g.bytes <= line.end);
      width += g.codepoint == '\r' ? 0 : transcriptGlyphWidth(g.codepoint);
      at += g.bytes;
    }
    assert(width <= 320);
    consumed = line.end;
  }
  assert(consumed == s.size());
}

int main() {
  check("");
  std::string chinese = u8"帮我找海边的照片";
  auto lines = transcriptWrap(chinese.data(), chinese.size());
  assert(lines.size() == 1 && lines[0].end == chinese.size());
  check(u8"请找去年夏天在海边的照片，包含 sunset、沙滩和朋友。\n第二行\r\n");
  check(std::string(2048, 'a'));
  std::string longText;
  while (longText.size() < 2040) longText += u8"海";
  check(longText);
  check(u8"海🌊边");
  check(std::string("\xf0\x9f\x8c", 3)); // truncated supplementary character
  check(std::string("\xe0\x80\x80\xed\xa0\x80\xff", 7)); // overlong, surrogate, invalid
  auto emoji = transcriptGlyph(u8"🌊", 4, 0);
  assert(emoji.bytes == 4 && emoji.codepoint == 0x1f30a);
}
