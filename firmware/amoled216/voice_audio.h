#pragma once
#include <ESP_I2S.h>
#include <atomic>
#include <math.h>
#include "es7210.h"
#include "voice_pcm.h"

constexpr uint32_t VOICE_RATE = 16000;
constexpr size_t VOICE_MAX_SECONDS = 12;
constexpr size_t VOICE_MAX_PCM = VOICE_RATE * 2 * VOICE_MAX_SECONDS;
I2SClass voiceI2s;
bool voiceMicReady = false;
uint8_t *voiceWav = nullptr;
size_t voicePcmBytes = 0;
std::atomic<bool> voiceCapturing{false}, voiceStop{false}, voiceCaptureError{false};
std::atomic<uint32_t> voicePeak{0}, voiceSamples{0};
std::atomic<uint32_t> voiceRms{0};
uint32_t voiceMaxRms = 0;

void wav32(uint8_t *p, uint32_t n) {
  for (int i = 0; i < 4; ++i) p[i] = uint8_t(n >> (8 * i));
}

void voiceWriteHeader() {
  memset(voiceWav, 0, 44);
  memcpy(voiceWav, "RIFF", 4); wav32(voiceWav + 4, 36 + voicePcmBytes);
  memcpy(voiceWav + 8, "WAVEfmt ", 8); wav32(voiceWav + 16, 16);
  voiceWav[20] = 1; voiceWav[22] = 1; // PCM, mono
  wav32(voiceWav + 24, VOICE_RATE); wav32(voiceWav + 28, VOICE_RATE * 2);
  voiceWav[32] = 2; voiceWav[34] = 16;
  memcpy(voiceWav + 36, "data", 4); wav32(voiceWav + 40, voicePcmBytes);
}

bool voiceBeginMic() {
  if (voiceMicReady) return true;
  Wire.beginTransmission(ES7210_ADDR);
  if (Wire.endTransmission() != 0) return false;
  audio_hal_codec_config_t cfg = {};
  cfg.adc_input = AUDIO_HAL_ADC_INPUT_ALL;
  cfg.codec_mode = AUDIO_HAL_CODEC_MODE_ENCODE;
  cfg.i2s_iface.mode = AUDIO_HAL_MODE_SLAVE;
  cfg.i2s_iface.fmt = AUDIO_HAL_I2S_NORMAL;
  cfg.i2s_iface.samples = AUDIO_HAL_16K_SAMPLES;
  cfg.i2s_iface.bits = AUDIO_HAL_BIT_LENGTH_16BITS;
  esp_err_t err = es7210_adc_init(&Wire, &cfg);
  err |= es7210_adc_config_i2s(cfg.codec_mode, &cfg.i2s_iface);
  // Board schematic: microphones feed ADC1/2 -> SDOUT1 (GPIO10).
  // ADC3/4 are speaker-reference inputs; boosting them cannot amplify our mic.
  err |= es7210_adc_set_gain((es7210_input_mics_t)(ES7210_INPUT_MIC1 | ES7210_INPUT_MIC2), GAIN_37_5DB);
  err |= es7210_adc_set_gain((es7210_input_mics_t)(ES7210_INPUT_MIC3 | ES7210_INPUT_MIC4), GAIN_0DB);
  err |= es7210_adc_ctrl_state(cfg.codec_mode, AUDIO_HAL_CTRL_START);
  if (err != ESP_OK) return false;
  voiceI2s.setPins(PIN_ES7210_BCLK, PIN_ES7210_LRCK, -1, PIN_ES7210_DIN, PIN_ES7210_MCLK);
  if (!voiceI2s.begin(I2S_MODE_STD, VOICE_RATE, I2S_DATA_BIT_WIDTH_16BIT,
                     I2S_SLOT_MODE_MONO, I2S_STD_SLOT_LEFT)) return false;
  i2s_channel_disable(voiceI2s.rxChan());
  voiceMicReady = true;
  Serial.println("[voice] ES7210 ready, 16000 Hz / 16-bit / mono / ADC1 gain 37.5 dB");
  return true;
}

void voiceCaptureTask(void *) {
  int16_t block[320];
  size_t received = 0;
  uint32_t lastData = millis(), warmup = millis();
  uint32_t logAt = millis(), totalPeak = 0, clipped = 0;
  uint64_t sumSquares = 0;
  int64_t sampleSum = 0;
  while (!voiceStop.load() && voicePcmBytes < VOICE_MAX_PCM) {
    // A wall-clock bound also ends capture if DMA delivers samples too slowly.
    if (millis() - warmup >= VOICE_MAX_SECONDS * 1000 + 500) break;
    esp_err_t err = i2s_channel_read(voiceI2s.rxChan(), block, sizeof(block), &received, 100);
    if (err != ESP_OK || received == 0) {
      if (millis() - lastData > 1500) {
        Serial.printf("[voice] I2S stalled: error=%d, no samples for %lu ms\n", int(err), (unsigned long)(millis() - lastData));
        voiceCaptureError.store(true); break;
      }
      continue;
    }
    lastData = millis();
    if (millis() - warmup < 100) continue; // Let the ADC settle; omit startup clicks.
    received = min(received & ~size_t(1), VOICE_MAX_PCM - voicePcmBytes);
    if (!received) continue;
    uint32_t peak = 0;
    uint64_t blockSquares = 0;
    int64_t blockSum = 0;
    for (size_t i = 0; i < received / 2; ++i) {
      int32_t sample = block[i];
      uint32_t magnitude = abs(sample);
      peak = max(peak, magnitude);
      blockSquares += int64_t(sample) * sample;
      blockSum += sample;
      if (magnitude >= 32760) ++clipped;
    }
    double mean = double(blockSum) / (received / 2);
    uint32_t rms = uint32_t(sqrt(max(0.0, double(blockSquares) / (received / 2) - mean * mean)));
    voiceRms.store(rms);
    voiceMaxRms = max(voiceMaxRms, rms);
    totalPeak = max(totalPeak, peak);
    sumSquares += blockSquares;
    sampleSum += blockSum;
    memcpy(voiceWav + 44 + voicePcmBytes, block, received);
    voicePcmBytes += received;
    voicePeak.store(peak);
    voiceSamples.store(voicePcmBytes / 2);
    if (millis() - logAt >= 1000) {
      logAt = millis();
      Serial.printf("[voice] elapsed=%lu ms, audio=%lu ms, rms=%lu peak=%lu\n",
                    (unsigned long)(millis() - warmup), (unsigned long)(voicePcmBytes * 500 / VOICE_RATE),
                    (unsigned long)rms, (unsigned long)peak);
    }
    delay(1); // Let the UI run even when DMA has a backlog ready to read.
  }
  i2s_channel_disable(voiceI2s.rxChan());
  voiceWriteHeader();
  if (voicePcmBytes) {
    double n = voicePcmBytes / 2, mean = double(sampleSum) / n;
    double rms = sqrt(max(0.0, double(sumSquares) / n - mean * mean));
    Serial.printf("[voice] audio rms=%.0f peak=%lu max-frame-rms=%lu clipped=%.2f%% dc=%.0f\n",
                  rms, (unsigned long)totalPeak, (unsigned long)voiceMaxRms, 100.0 * clipped / n, mean);
  }
  // Release makes the completed PCM and header visible to the UI/network task.
  voiceCapturing.store(false);
  vTaskDelete(nullptr);
}

bool voiceStartCapture() {
  if (voiceCapturing.load() || !voiceBeginMic()) return false;
  if (!voiceWav) voiceWav = static_cast<uint8_t *>(ps_malloc(44 + VOICE_MAX_PCM));
  if (!voiceWav) return false;
  voicePcmBytes = 0;
  voiceSamples.store(0); voicePeak.store(0);
  voiceRms.store(0); voiceMaxRms = 0;
  voiceStop.store(false); voiceCaptureError.store(false);
  if (i2s_channel_enable(voiceI2s.rxChan()) != ESP_OK) return false;
  voiceCapturing.store(true);
  if (xTaskCreate(voiceCaptureTask, "voice-capture", 4096, nullptr, 4, nullptr) != pdPASS) {
    i2s_channel_disable(voiceI2s.rxChan());
    voiceCapturing.store(false);
    return false;
  }
  Serial.println("[voice] recording started");
  return true;
}

void voiceReleaseAudio() {
  if (!voiceCapturing.load()) { free(voiceWav); voiceWav = nullptr; }
}
