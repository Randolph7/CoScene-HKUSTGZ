# CoScene 固件

三块 ESP32 板子既是**终端**（找我、语音提问、浏览全网照片），也是**照片节点**（TF 卡或固件内置照片）。板子不跑任何模型：照片交给网里的算力节点建索引，向量存回板子，搜索时板子自己做点积并回答 `/api/local/search`。

| 目录 | 板子 | 终端功能 | 照片来源 |
| --- | --- | --- | --- |
| `lcd43c/` | Waveshare ESP32-S3-Touch-LCD-4.3C（800×480 触屏，8 MB PSRAM） | 找我、浏览全网照片、按住说话、快捷提问 | TF 卡 + 可选头像 |
| `amoled216/` | Waveshare ESP32-S3-Touch-AMOLED-2.16（480×480，8 MB PSRAM） | 找我、语音提问，只在看图时左右滑动 | TF 卡 + 可选头像 |
| `m5stick_status/` | M5StickC Plus（无 PSRAM） | A 找我；按住 B 语音提问（最长 4 s） | 固件内置照片 |
| `libraries/CoSceneNode/` | 共享库 | — | TF 卡热插拔、索引工作流、本地检索、`/api/info` `/api/sysstats` |

## CoSceneNode 做什么

- **TF 卡热插拔**：独立任务每 2.5 s 检查一次卡；插卡读取根目录和第一层文件夹里的 JPG，拔卡立即从网中下线这些照片。每次插卡和每次重启都会重新建索引，不往卡上写任何东西。
- **拉取式索引**：为每个算力节点（`helper=true`）开一条工作流，从队列领照片发给它的 `/api/compute/photo`，拿回人脸向量、OCR 文字、BGE 向量和缩略图。按实测耗时（EWMA）判断：慢节点只在快节点来不及清空剩余照片时才领。没有 PSRAM 的 M5Stick 只开一条，流式解析结果。
- **本地检索**：人脸余弦相似度和校准后的文字向量分数；缩略图和原图直接从内存或卡里读。
- **状态行**：先显示 `INDEXING n/N`，完成后显示 `BUILT-IN a | TF CARD b INDEXED`。

## 工具链（Windows）

ESP32 链接器不支持非 ASCII 路径，请把仓库放在纯英文目录，例如 `D:\CoScene\coscene`。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_esp.ps1
```

脚本安装 Arduino CLI，在仓库**上一级**创建 `vendor\`（Waveshare 示例包）和 `esp-env\<board>\`（每块板子独立的库目录：各家的 `lv_conf.h` 和 GFX 版本互不兼容），并：

- 安装 ESP32 core `3.3.11`、M5Stack core、ArduinoJson 7.4.2、JPEGDEC、U8g2、M5Unified；
- 修改 4.3C 的 `lv_conf.h`：打开 SimSun 16 CJK、Montserrat 20/28、`lv_snapshot`，并用系统堆（`LV_MEM_CUSTOM 1`）代替 LVGL 自带的 48 KB 内存池；
- 把 Waveshare 的板级驱动和麦克风驱动复制到 `firmware/lcd43c/src/`（已 git 忽略，不随本仓库分发）。

## 配置与烧录

```powershell
copy firmware\lcd43c\secrets.example.h firmware\lcd43c\secrets.h      # 每块板子各一份，已 git 忽略
powershell -ExecutionPolicy Bypass -File scripts\build_esp.ps1 -Board lcd43c                       # 只编译
powershell -ExecutionPolicy Bypass -File scripts\build_esp.ps1 -Board lcd43c -Port COM4 -Upload -Monitor
```

`-Board` 可选 `lcd43c`、`amoled216`、`m5stick`。`secrets.h` 里填写：

- `WIFI_SSID` / `WIFI_PASS`：ESP32 只能连 **2.4 GHz** WPA2 网络，热点需允许设备互访（关闭客户端隔离）。
- `NODE_URL`：可选，mDNS 发现失败时的备用节点地址。
- `DEEPSEEK_API_KEY`：可选，语音识别用。留空时板子把录音经局域网发给算力节点的 `/api/asr` 转发（节点需设置同名环境变量）。4.3C 先直连、失败再转发；M5Stick 内存放不下 TLS，优先经节点转发；AMOLED 直连。

注意：编译出的固件含 Wi-Fi 密码和密钥，不要公开固件二进制。

## 照片

- **TF 卡**（4.3C、AMOLED）：FAT32，JPG 放在根目录或第一层文件夹，插上即可。演示幻灯片可用 `python scripts/make_sd_photos.py --card a --out <盘符>:/photos` 生成。
- **"找我"用的头像**（4.3C、AMOLED）：从你自己的照片生成 git 忽略的 `my_photo_asset.h`，它同时作为板子的一张内置照片共享到网里：

  ```bash
  python scripts/make_photo_asset.py me.jpg firmware/lcd43c/my_photo_asset.h
  python scripts/make_photo_asset.py me.jpg firmware/amoled216/my_photo_asset.h
  ```

  没有这个文件也能编译，"找我"会提示未内置头像；AMOLED 还会尝试读取 TF 卡上的 `/identity/me.jpg`。
- **M5Stick 内置照片**：仓库自带三张演示幻灯片。想用"找我"，把自己的照片放在第一张重新生成 `photo_data.h`（胸牌搜索第 1 张照片里最大、最居中的人脸）：

  ```bash
  python scripts/make_sd_photos.py --card m --out data/m5
  python firmware/m5stick_status/make_photo.py me.jpg data/m5/m_slide_01.jpg data/m5/m_slide_02.jpg
  ```

## 调试接口

- 4.3C：`GET /api/debug/screen` 返回当前屏幕的 BMP 截图（`?page=home|voice|gallery|results` 先切换页面，`?q=...` 触发一次文字搜索）；`GET /api/debug/asr?seconds=N` 录音并返回语音识别结果与内存情况。
- M5Stick：`GET /api/debug/asr`。
- 所有板子：`GET /api/info`、`GET /api/sysstats`（与 Python 节点相同的格式，`/nodes` 看板可直接显示）。

## 第三方代码

`amoled216/` 中来自 Waveshare 示例和 GFX 库的文件及其许可证见 [amoled216/THIRD_PARTY.md](amoled216/THIRD_PARTY.md)。4.3C 的板级驱动不在本仓库中，由 `setup_esp.ps1` 从 Waveshare 官方仓库获取。
