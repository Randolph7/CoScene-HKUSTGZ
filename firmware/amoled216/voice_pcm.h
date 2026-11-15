#pragma once
#include <cmath>
#include <cstddef>
#include <cstdint>

// Remove DC and normalize a completed recording, with a peak limit and a
// bounded boost. This does not detect speech or change sample rate/duration.
inline double voiceNormalizePcm(int16_t *samples, size_t count) {
  if (!count) return 1.0;
  double sum = 0, squares = 0;
  for (size_t i = 0; i < count; ++i) {
    sum += samples[i];
    squares += double(samples[i]) * samples[i];
  }
  const double mean = sum / count;
  const double variance = squares / count - mean * mean;
  const double rms = std::sqrt(variance > 0 ? variance : 0);
  double peak = 0;
  for (size_t i = 0; i < count; ++i) {
    const double magnitude = std::fabs(samples[i] - mean);
    if (magnitude > peak) peak = magnitude;
  }
  double gain = 1.0;
  if (rms >= 8.0 && peak > 0) {
    gain = 2000.0 / rms;
    if (gain > 8.0) gain = 8.0;
    if (gain * peak > 26000.0) gain = 26000.0 / peak;
  }
  for (size_t i = 0; i < count; ++i) {
    double sample = (samples[i] - mean) * gain;
    if (sample > 32767) sample = 32767;
    if (sample < -32768) sample = -32768;
    samples[i] = int16_t(std::lround(sample));
  }
  return gain;
}
