# Build (and optionally flash) one CoScene board. Run scripts\setup_esp.ps1 once first.
#   powershell -ExecutionPolicy Bypass -File scripts\build_esp.ps1 -Board lcd43c
#   powershell -ExecutionPolicy Bypass -File scripts\build_esp.ps1 -Board m5stick -Port COM9 -Upload -Monitor
param(
    [Parameter(Mandatory = $true)][ValidateSet("lcd43c", "amoled216", "m5stick")][string]$Board,
    [string]$Port = "",
    [switch]$Upload,
    [switch]$Monitor
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path $PSScriptRoot -Parent
$Root = Split-Path $Repo -Parent
if ($Root -match "[^\x00-\x7F]") { throw "Use an ASCII-only path, e.g. D:\CoScene (ESP32 linker limitation)." }
if (($Upload -or $Monitor) -and -not $Port) { throw "Specify -Port COMx for upload/monitor." }

$Boards = @{
    lcd43c    = @{ Sketch = "lcd43c";         Fqbn = "esp32:esp32:esp32s3:CDCOnBoot=cdc,PSRAM=opi,FlashSize=16M,PartitionScheme=huge_app,FlashMode=qio" }
    amoled216 = @{ Sketch = "amoled216";      Fqbn = "esp32:esp32:esp32s3:CDCOnBoot=cdc,PSRAM=opi,FlashSize=16M,PartitionScheme=huge_app" }
    m5stick   = @{ Sketch = "m5stick_status"; Fqbn = "m5stack:esp32:m5stack_stickc_plus" }
}
$B = $Boards[$Board]
$Config = Join-Path $Root "esp-env\$Board\arduino-cli.yaml"
if (-not (Test-Path $Config)) { throw "Missing $Config; run scripts\setup_esp.ps1 first." }
$Sketch = Join-Path $Repo "firmware\$($B.Sketch)"
$Libs = Join-Path $Repo "firmware\libraries"
$Out = Join-Path $Root "esp-build\$Board-bin"

arduino-cli --config-file $Config compile --fqbn $B.Fqbn --libraries $Libs `
    --build-path (Join-Path $Root "esp-build\$Board") --output-dir $Out $Sketch
if ($LASTEXITCODE -ne 0) { throw "$Board compile failed (exit $LASTEXITCODE)." }
if ($Upload) {
    arduino-cli --config-file $Config upload --fqbn $B.Fqbn --port $Port --input-dir $Out $Sketch
    if ($LASTEXITCODE -ne 0) { throw "$Board upload failed (exit $LASTEXITCODE)." }
}
if ($Monitor) { arduino-cli --config-file $Config monitor --port $Port --config baudrate=115200 }
