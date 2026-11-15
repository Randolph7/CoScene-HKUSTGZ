#include "voice_pcm.h"
#include <cassert>
#include <cstdio>
#include <vector>

int main() {
  assert(voiceNormalizePcm(nullptr, 0) == 1.0);
  std::vector<int16_t> silence(16000, 1000);
  assert(voiceNormalizePcm(silence.data(), silence.size()) == 1.0);
  for (auto v : silence) assert(v == 0);

  std::vector<int16_t> quiet(16000);
  for (size_t i = 0; i < quiet.size(); ++i)
    quiet[i] = int16_t(1000 + 100 * std::sin(2 * 3.141592653589793 * 440 * i / 16000));
  assert(voiceNormalizePcm(quiet.data(), quiet.size()) == 8.0);
  double mean = 0, squares = 0;
  for (auto v : quiet) { mean += v; squares += double(v) * v; assert(std::abs(int(v)) < 820); }
  assert(std::fabs(mean / quiet.size()) < 1);
  assert(std::sqrt(squares / quiet.size()) > 550);

  // A brief impulse must not wrap or clip when quiet content is boosted.
  std::vector<int16_t> impulse(16000, 0);
  impulse[100] = 32767;
  voiceNormalizePcm(impulse.data(), impulse.size());
  for (auto v : impulse) assert(std::abs(int(v)) <= 26001);

  std::vector<int16_t> loud(16000);
  for (size_t i = 0; i < loud.size(); ++i)
    loud[i] = int16_t(30000 * std::sin(2 * 3.141592653589793 * 440 * i / 16000));
  double gain = voiceNormalizePcm(loud.data(), loud.size());
  assert(gain > 0 && gain < 1);
  squares = 0;
  for (auto v : loud) squares += double(v) * v;
  assert(std::fabs(std::sqrt(squares / loud.size()) - 2000) < 2);
  puts("PCM tests passed: silence/DC, quiet speech, impulse, loud input");
}
