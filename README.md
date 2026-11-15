# CoScene · 一屋子设备，一个相册

> **One mesh. Your moments.** 同一局域网里的电脑、Jetson 和几块 ESP32 小屏自动组成一张网：照片留在各自设备上，大家共享算力给照片建索引，任何一台设备都能"找我出现的照片"或用一句话搜出上课拍的那页 PPT。

![按文字搜索全网照片](docs/images/web-search.jpg)

CoScene 是一个黑客松作品（主题：校园边缘算力网络）。它解决的是一个很小但真实的问题：一堂课、一次活动下来，照片散在每个人的手机、电脑和相机卡里。CoScene 不把照片集中上传，而是让每台设备保管自己的照片，按需借用附近设备的算力：

- **找我**：用一张自拍（或设备内置的头像）搜出全网所有出现你的照片。InsightFace `buffalo_l` 做人脸检测与特征。
- **按内容搜 PPT**：照片里的文字先做 OCR（RapidOCR），再编码成 512 维 BGE 向量（`bge-small-zh-v1.5`），搜"注意力机制""考试安排"就能找到对应的幻灯片照片。
- **语音提问**：在 ESP32 小屏上按住说话，语音转文字后在全网检索。
- **插卡即入网**：ESP32 板子插上 TF 卡就成为照片节点，拔卡即退出；板子自己不跑模型，照片交给空闲算力节点建索引，搜索时板子只做向量点积。
- **谁快谁算**：建索引的任务按"最早完成时间"（EFT）分配到本机或其他节点，慢设备也能分担，而不是全部压给最强的那台。

| 4.3 寸触屏终端 | 语音搜索 | 网格资源看板 `/nodes` |
| --- | --- | --- |
| ![4.3C 首页](docs/images/lcd43c-home.jpg) | ![4.3C 语音](docs/images/lcd43c-voice.jpg) | ![nodes 看板](docs/images/web-nodes.jpg) |

## 设备与角色

| 设备 | 角色 | 代码 |
| --- | --- | --- |
| 有 GPU 的电脑（如 RTX 4060） | 主算力节点：人脸、OCR、BGE；图库网页与看板；为小板子转发语音识别 | `coscene/`（Python） |
| Jetson Nano / 树莓派 | 小算力节点（CPU），自带照片，EFT 下分担索引 | `coscene/` + `scripts/setup_jetson.sh` / `setup_pi.sh` |
| 任意电脑浏览器 | 图库 `/`、搜索、看板 `/nodes` `/monitor` | `coscene/static/` |
| Waveshare ESP32-S3-Touch-LCD-4.3C | 触屏终端（找我 / 浏览 / 语音 / 快捷提问）+ TF 卡照片节点 | `firmware/lcd43c` |
| Waveshare ESP32-S3-Touch-AMOLED-2.16 | 圆屏终端（找我 / 语音）+ TF 卡照片节点 | `firmware/amoled216` |
| M5StickC Plus | 胸牌终端（A 找我，按住 B 语音）+ 内置照片节点 | `firmware/m5stick_status` |

所有设备都只是普通节点，用 mDNS（`_coscene._tcp`）互相发现，没有中心服务器；任何一个 Python 节点的网页都能看到全网照片。

## 架构

```
            ┌──────────── 建索引（重计算，借附近空闲算力）───────────┐
 照片所在设备 ──照片──▶ EFT 选出的算力节点：人脸检测/特征、OCR、BGE ──向量──▶ 照片所在设备保存
            └────────────────────────────────────────────────────────┘

            ┌──────────── 查询（轻计算，每台设备都能做）────────────┐
 任一终端 ──问题──▶ 协调节点把问题编码一次 ──向量──▶ 各设备本地点积 ──▶ 合并、校准、排序
            └────────────────────────────────────────────────────────┘
```

- **数据留在主人设备**：照片和索引保存在来源设备（目录、TF 卡或固件），建索引时照片只临时传给算力节点，算完不保存。
- **建索引与查询分离**：模型只在算力节点上运行；ESP32 用 `firmware/libraries/CoSceneNode` 保存向量并回答 `/api/local/search`，因此跑不动模型的板子也是完整的数据节点。
- **分数统一**：人脸用余弦阈值，文字向量分数按 BGE 的经验区间校准后与关键词命中合并，不同设备的结果可以放在一起排序。

## 调度：谁来算

| 工作 | 决策者 | 规则 |
| --- | --- | --- |
| 节点目录里照片的人脸 | 照片所在节点的 EFT coordinator（`coordinator.py` + `scheduler.py`） | 对本机和每个兼容节点报价 `max(就绪, 上传) + 服务 + 回传 + 余量`，选最早完成；服务时间启动时用校准图实测；先预留再上传、限额准入、幂等提交，失败换节点 |
| 节点目录里照片的 OCR + BGE | `text_dispatch.py` | 同一个 `scheduler.rank()`；服务时间取实测 EWMA（指数加权平均），每个目标同时在途一张，快节点排队时慢节点分担 |
| TF 卡与固件内置照片 | 板子上的 `CoSceneNode` | 每个算力节点一条拉取式工作流，谁空闲谁领；慢节点只在快节点来不及清空剩余照片时才领，避免拖尾 |

调度规则本身是经典的：最早完成时间选择即 HEFT（Topcuoglu 等，IEEE TPDS 2002）的处理器选择步骤，用于独立任务时对应在线 MCT 启发式（Maheswaran 等，JPDC 1999；Braun 等，JPDC 2001）；"本地算还是交给更强设备"在 MAUI（MobiSys 2010）、CloneCloud（EuroSys 2011）、Neurosurgeon（ASPLOS 2017）中已有研究。CoScene 不声称新的调度理论，做的是把它落到设备随时进出的临时局域网里：实测画像代替硬件参数，掉线节点跳过 30 s 以免拖垮报价，没有 GPU 也没有 PSRAM 的板子也能参与。

实测示例（Jetson 上 6 张人脸照片）：EFT 分配为本地 4 / 远端 2，单张平均 4.8 s，纯本地为 6.5 s。

## 快速开始：Python 节点

已验证环境：Windows x64 / Linux，Python 3.12（Jetson 用 JetPack 自带的 Python 3.8，见 `scripts/setup_jetson.sh`）。

```bash
git clone https://github.com/Randolph7/CoScene-HKUSTGZ.git
cd CoScene-HKUSTGZ
python -m venv .venv
.venv/Scripts/activate          # Linux / macOS: source .venv/bin/activate
pip install -r requirements-text.txt
python scripts/prepare_text_models.py
```

`prepare_text_models.py` 下载固定版本的 BGE ONNX 与 tokenizer 并校验 SHA-256，放到 `data/models/text/`。OCR 权重随 RapidOCR 包安装；人脸模型首次启动时自动下载到 `~/.coscene/models/buffalo_l/`。

**启动一个节点**（把照片目录、名称、IP 和网段换成自己的）：

```bash
python -m coscene --name laptop --media ~/Pictures --data data/laptop \
    --ip 192.168.1.20 --text-subnet 192.168.1.0/24 --text-model-dir data/models/text \
    --face insightface --clip off --captions off --llm off
```

打开终端打印的 `http://<ip>:8765/`。同一网段再起一个节点，几秒后两边的网页就能互相看到对方的照片。

- **NVIDIA GPU**：`pip uninstall -y onnxruntime && pip install "onnxruntime-gpu[cuda,cudnn]==1.21.1"`，启动参数加 `--text-cuda`。启动日志里应出现 `CUDAExecutionProvider`。Windows 上若 CUDA 库不在 PATH，可用 `python scripts/run_eft_node.py --cuda-lib-dir <目录> ...`。
- **EFT 调度**：所有节点加 `--scheduler eft --calibration-image <一张有人脸的照片>`；各节点需使用同一份代码和模型权重。
- **为小板子转发语音**：设置环境变量 `DEEPSEEK_API_KEY`，节点就提供 `/api/asr`（只转发一句录音，不上传照片）。
- **只要人脸**：`pip install -r requirements-ml.txt`，去掉 `--text-*` 参数。
- **不装模型，只看界面和协议**：`pip install -r requirements.txt`，用 `--face fake --clip off --captions fake --llm off`。`fake` 向量没有识别能力，仅供开发。
- **Jetson / 树莓派开机自启**：`bash scripts/setup_jetson.sh --service` 或 `bash scripts/setup_pi.sh --service`（systemd，经 `scripts/run_node.sh` 等 Wi-Fi 拿到地址后再广播）。

**没有设备也能看调度**：`python scripts/demo_v1.py --keep-running` 在本机起两个合成节点（端口 8871/8872），演示分工、拥堵改选、离线回退和唯一提交。

### 常用参数

| 参数 | 用途 |
| --- | --- |
| `--name` `--ip` `--port` | 节点名称、广播的局域网 IP（VPN/多网卡时务必指定）、端口（默认 8765） |
| `--media` `--data` | 照片目录（可重复）、本节点的数据库与缩略图目录；每个实例用独立 `--data` |
| `--peer http://ip:port` | mDNS 不通时显式指定对端，可重复 |
| `--offload auto/never`、`--no-helper` | 是否把本机任务交给别人、是否替别人计算 |
| `--scheduler legacy/eft`、`--calibration-image` | 调度器；EFT 需要校准图 |
| `--text-model-dir` `--text-subnet` `--text-cuda` | OCR + BGE；文本算力接口只接受回环地址和该私有网段 |
| `--captions` `--llm` | 可选的云端描述/问答；默认是 `deepseek`，纯本地运行请设为 `off` |

完整列表：`python -m coscene --help`。

### 主要接口

| 入口 | 作用 |
| --- | --- |
| `GET /`、`/nodes`、`/monitor` | 图库与搜索、网格资源看板、算力任务看板 |
| `GET /api/info`、`/api/mesh`、`/api/sysstats` | 本节点信息与索引进度、在线设备、CPU/内存/GPU 采样 |
| `POST /api/search` | 文字（`q`）、自拍（`selfie`）或已有人脸（`face_node` + `face_id`）检索全网 |
| `POST /api/local/search` | 只查本机索引（向量由协调节点发来） |
| `POST /api/compute/photo`、`/api/compute/text` | 给其他设备（含 ESP32）提供人脸 / OCR / BGE 计算 |
| `POST /api/asr` | 语音转文字转发（需要 `DEEPSEEK_API_KEY`） |
| `GET /api/v2/*` | EFT 画像、负载、任务落点（仅 `--scheduler eft`） |
| `GET /docs` | FastAPI 自动生成的接口文档 |

这是受信局域网里的演示系统：没有用户认证和 TLS，CORS 开放，请勿暴露到公网。

## 固件：ESP32 终端与照片节点

三块板子共用 `firmware/libraries/CoSceneNode`（TF 卡热插拔、索引工作流、本地向量检索、`/api/sysstats`）。工具链、烧录、TF 卡和头像的说明见 [firmware/README.md](firmware/README.md)，简要流程：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_esp.ps1                 # 一次性：Arduino CLI + 各板依赖
copy firmware\lcd43c\secrets.example.h firmware\lcd43c\secrets.h                # 填 Wi-Fi（和可选的 ASR 密钥）
powershell -ExecutionPolicy Bypass -File scripts\build_esp.ps1 -Board lcd43c -Port COM4 -Upload
```

## 演示数据

仓库不含任何真人照片。`scripts/make_sd_photos.py` 生成 AI / 神经网络主题的演示幻灯片（模拟从座位上拍的效果），每套内容不同，可以分别放进不同设备：

```bash
python scripts/make_sd_photos.py --card a --out F:/photos      # 一块板子的 TF 卡
python scripts/make_sd_photos.py --card b --out ~/media         # 另一个节点的照片目录
```

![示例幻灯片](docs/images/sample-slide.jpg)

想试"找我"，把你自己（或获得同意的朋友）的照片放进任一节点的照片目录或 TF 卡；ESP32 终端的内置头像用 `scripts/make_photo_asset.py` 生成，该文件已被 git 忽略。

## 测试

```bash
python -m unittest discover -s tests -v
```

覆盖调度排序、并发准入、取消与租约、幂等提交、离线列表、文字索引和看板标签。`tests/*.cpp` 是 AMOLED 语音分页与 PCM 处理的主机端测试（`g++ -std=c++17 -I firmware/amoled216 tests/test_voice_pcm.cpp && ./a.out`）。

## 目录

```
coscene/            Python 节点：mesh、索引、EFT 调度、检索、Web 界面（static/）
firmware/           ESP32 固件：lcd43c、amoled216、m5stick_status，共享库 libraries/CoSceneNode
scripts/            安装、启动、模型下载、演示数据与固件构建脚本
tests/              单元测试
docs/images/        README 用图
```

## 致谢

团队成员：Randolph、Zhengyan Duan、jiong、xiaoke-8。

用到的开源项目与模型：FastAPI、python-zeroconf、ONNX Runtime、InsightFace `buffalo_l`、RapidOCR（PP-OCRv4）、BAAI `bge-small-zh-v1.5`（Xenova ONNX 导出）、LVGL、Arduino-ESP32、ArduinoJson、JPEGDEC、M5Unified，以及 Waveshare 的板级示例（AMOLED 部分的第三方声明见 `firmware/amoled216/THIRD_PARTY.md`）。语音识别使用 DeepSeek 的 ASR 接口（需自备密钥）。

代码以 MIT 发布；运行时下载的模型遵循各自许可，其中 InsightFace 的 `buffalo_l` 仅限非商业研究使用。

## License

[MIT](LICENSE)
