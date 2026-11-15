# CoScene firmware toolchain (Windows PowerShell). Run from the repo root:
#   powershell -ExecutionPolicy Bypass -File scripts\setup_esp.ps1
#
# Creates ..\esp-env\<board>\ with an arduino-cli config + that board's pinned libraries.
# Each board gets its own library folder because the vendor packages pin different
# LVGL configs (lv_conf.h) and GFX versions.
#
# Then build and flash with:  scripts\build_esp.ps1 -Board lcd43c|amoled216|m5stick [-Port COMx -Upload]
$ErrorActionPreference = "Stop"
$Repo   = Split-Path $PSScriptRoot -Parent
$Root   = Split-Path $Repo -Parent
$Env    = Join-Path $Root "esp-env"
$Vendor = Join-Path $Root "vendor"

if (-not (Get-Command arduino-cli -ErrorAction SilentlyContinue)) {
    winget install --id ArduinoSA.CLI -e --accept-source-agreements --accept-package-agreements
    $env:Path += ";C:\Program Files\Arduino CLI"
}

# Waveshare example packages: they carry the exact library versions their drivers were tested with
New-Item -ItemType Directory -Force $Vendor | Out-Null
if (-not (Test-Path "$Vendor\lcd43c"))    { git clone --depth 1 https://github.com/waveshareteam/ESP32-S3-Touch-LCD-4.3C.git "$Vendor\lcd43c" }
if (-not (Test-Path "$Vendor\amoled216")) { git clone --depth 1 https://github.com/waveshareteam/ESP32-S3-Touch-AMOLED-2.16.git "$Vendor\amoled216" }

foreach ($b in "lcd43c", "amoled216", "m5stick") {
    $d = Join-Path $Env $b
    New-Item -ItemType Directory -Force "$d\libraries" | Out-Null
    $user = $d -replace '\\', '/'
@"
board_manager:
  additional_urls:
    - https://espressif.github.io/arduino-esp32/package_esp32_index.json
    - https://static-cdn.m5stack.com/resource/arduino/package_m5stack_index.json
directories:
  user: $user
library:
  enable_unsafe_install: true
"@ | Set-Content -Encoding utf8 "$d\arduino-cli.yaml"
}

$cfg = { param($b) @("--config-file", (Join-Path $Env "$b\arduino-cli.yaml")) }

arduino-cli @(& $cfg lcd43c) core update-index
arduino-cli @(& $cfg lcd43c) core install esp32:esp32@3.3.11       # Waveshare boards (AMOLED repo is tested on 3.3.11; its GFX 1.6.4 fails on 3.3.5)
arduino-cli @(& $cfg m5stick) core install m5stack:esp32            # M5StickC Plus
arduino-cli @(& $cfg lcd43c) lib update-index

Copy-Item -Recurse -Force "$Vendor\lcd43c\examples\arduino\libraries\*"    "$Env\lcd43c\libraries\"
Copy-Item -Recurse -Force "$Vendor\amoled216\examples\arduino\libraries\*" "$Env\amoled216\libraries\"
foreach ($b in "lcd43c", "amoled216", "m5stick") { arduino-cli @(& $cfg $b) lib install ArduinoJson@7.4.2 }
arduino-cli @(& $cfg amoled216) lib install U8g2@2.36.17
arduino-cli @(& $cfg amoled216) lib install JPEGDEC@1.8.2
arduino-cli @(& $cfg m5stick) lib install M5Unified

# The vendor lv_conf.h ships with every image decoder off and no CJK font, so the 4.3C
# terminal cannot draw a JPEG thumbnail or a Chinese caption out of the box. JPEGDEC
# decodes straight to RGB565 on-device (coscene/server.py stays untouched), and the
# SimSun subset covers the Chinese in photo names and captions.
$lvconf = Join-Path $Env "lcd43c\libraries\lv_conf.h"
if (Test-Path $lvconf) {
    $cfgText = Get-Content $lvconf -Raw
    $cfgText = $cfgText -replace '#define LV_FONT_SIMSUN_16_CJK\s+0', '#define LV_FONT_SIMSUN_16_CJK            1'
    $cfgText = $cfgText -replace '#define LV_FONT_FMT_TXT_LARGE 0', '#define LV_FONT_FMT_TXT_LARGE 1'
    # Home-screen type scale, and lv_snapshot for the /api/debug/screen capture.
    # LVGL's own 48 KB pool runs out on the richer screens and then halts in while(1);
    # use the system heap (internal RAM + 8 MB PSRAM) instead.
    $cfgText = $cfgText -replace '#define LV_MEM_CUSTOM 0', '#define LV_MEM_CUSTOM 1'
    foreach ($opt in "LV_FONT_MONTSERRAT_20", "LV_FONT_MONTSERRAT_28", "LV_USE_SNAPSHOT") {
        $cfgText = $cfgText -replace "#define $opt\s+0", "#define $opt 1"
    }
    Set-Content -Encoding utf8 $lvconf $cfgText
}
arduino-cli @(& $cfg lcd43c) lib install JPEGDEC

# The terminal sketch is self-contained: it includes the vendor's board drivers from its
# own src/ folder, the same way each Waveshare example does. They are git-ignored.
$drv = "$Vendor\lcd43c\examples\arduino\12_lvgl_transplant\src"
if (Test-Path $drv) { Copy-Item -Recurse -Force $drv "$Repo\firmware\lcd43c\" }
# Voice search needs the codec/microphone driver from the speaker example as well.
$mic = "$Vendor\lcd43c\examples\arduino\11_speaker_microphone\src\speaker_microphone"
if (Test-Path $mic) { Copy-Item -Recurse -Force $mic "$Repo\firmware\lcd43c\src\" }

Write-Host "Done. Build with: scripts\build_esp.ps1 -Board lcd43c|amoled216|m5stick"
