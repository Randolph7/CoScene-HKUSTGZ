# Third-party assets

`FreeSansBold10pt7b.h` is copied unchanged from `examples/HelloWorldGfxfont/FreeSansBold10pt7b.h` in the Waveshare-bundled GFX Library for Arduino 1.6.4, from `waveshareteam/ESP32-S3-Touch-AMOLED-2.16` at commit `225a62bff11b5d0a0b607873860d39485a9a9685`. The bundled library license is preserved in `GFX-LICENSE.txt`.

All UI shapes and icons in `ui.h` are drawn directly with GFX primitives.
The transcript screen references `u8g2_font_unifont_h_chinese` from the bundled Arduino_GFX library, enabled by U8g2 2.36.17. The font header retains GNU Unifont contributor attribution and its SIL Open Font License 1.1 / GPLv2+ with GNU Font Embedding Exception notice. U8g2 retains its BSD license in the installed library. The 16-pixel font is displayed at 2x size; no font data is copied into this repository.
CoSceneSans13.h is a 1.3x bitmap-scaled derivative of FreeSansBold10pt7b.h, retaining its source attribution and license.

`es7210.cpp`, `es7210.h`, and `audio_hal.h` come from `examples/arduino/06_ES7210/` in the same Waveshare repository/commit. Their Espressif MIT notices are retained in each source. The local ADC initialization returns the accumulated I2C error instead of an unconditional success.

`deepseek_ca.h` contains the public DigiCert Global Root G2 trust anchor, verified against the HTTPS certificate chain for api.deepseek.com. It contains no private key. HTTPS verifies the server chain and hostname; the firmware synchronizes UTC using SNTP before calling ASR.
