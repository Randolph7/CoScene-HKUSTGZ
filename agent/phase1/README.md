# 掌机记忆助手 · Phase 1

在 CardputerZero 登录后运行 `cd ~/agent && ./run-memory.sh --stats`，输入 `/quit` 退出。脚本读取已有的 `~/.agent/env`，需要 `AGENT_API_KEY`，可配置 `AGENT_API_BASE`、`AGENT_MODEL`、`AGENT_MAX_TOKENS`。使用支持流式工具调用的 OpenAI 兼容接口。可用 `bash run-memory.sh` 从新克隆的目录启动。

## 验证一次跨进程记忆

```bash
cd ~/agent
trial=$(mktemp -d)
./run-memory.sh --db "$trial/test.db" --stats '请用工作记忆工具记住虚构相册名 BluePine73。'
./run-memory.sh --db "$trial/test.db" --stats '请把相册名从 BluePine73 改成 GoldLeaf28。'
./run-memory.sh --db "$trial/test.db" --stats '请调用 recall_search 查 BluePine73 的最早记录，再说出当前相册名。'
```

正式数据默认写入 `~/.agent/phase1.db`，同一路径对应同一个人的会话。多人试用请分配独立数据库。原有 `./run.sh` 与 `~/.agent/memory.db` 保留。Phase 1 只启用记忆工具，原照片检索仍由 `run.sh` 提供。云端会收到当轮上下文、相关历史片段和摘要输入，客户端不传持久会话 ID，服务商的日志留存策略需另行核实。数据库为本地明文。

| 位置 | 责任 |
| --- | --- |
| `__main__.py` | 复用 `../llm.py`，限制 Linux 进程地址空间至 180 MiB，使用文件锁限制单写者。统计值为本进程峰值 RSS，单位 KiB。 |
| `runtime.py` | 系统提示和工具定义固定。工作记忆上限 1024 字符。FIFO 首位由持久化摘要生成，后接活跃记录。 |
| `recall.py` | WAL、2 MiB SQLite 页缓存目标、UTC 时间索引，完整保存消息与工具调用。FTS5 对中日韩统一表意文字逐字切分，按短语和 BM25 查找此前对话，每页 5 条、每条最多 192 字符。 |

`--window-bytes` 默认 24000，按工具定义与消息紧凑 JSON 的 UTF-8 字节估算输入，和服务商的 token 计数有差异。需给模型输出和独立摘要请求留余量。达到 70% 时插入一次预警。达到 100% 时选择最接近一半的完整消息组边界，保留最新一组。摘要成功后一起更新摘要和游标，旧原文仍可检索。单次输入超过预算三分之一时提示分段。单组工具结果太大时可增大窗口后重试。

`request_heartbeat=true` 让模型继续读取结果，工具报错按原文回写。false 停止，缺失或非法参数默认要求纠错。多个工具中任一请求继续即继续，显式 `yield` 优先结束。每轮最多 8 次主模型调用，摘要另计。

## 用 Tailscale 发现局域网地址

掌机完成与 Jetson 同一 tailnet 的授权后，先用 `tailscale status` 确认对端设备名。以下变量用于原照片检索入口，替换示例设备名和节点 ID。节点 ID 取自可信 Jetson 的 `/api/mesh` 中 `self=true` 的记录，也可从其本地数据目录核对。

```bash
cd ~/agent
export AGENT_NODE_PEER='实际的 Jetson 设备名或稳定节点 ID'
export AGENT_NODE_ID='实际的 CoScene 节点 ID'
export AGENT_LAN_CIDR='10.4.0.0/16'
export AGENT_LAN_IFACES='wlan0'
python3 lan_peer.py "$AGENT_NODE_PEER" --cidr "$AGENT_LAN_CIDR" --interfaces "$AGENT_LAN_IFACES" --node-id "$AGENT_NODE_ID"
./run.sh
```

确认通过后可将这四个变量放入掌机 `~/.agent/env`。未设置 `AGENT_NODE_PEER` 时沿用原有地址设置。启用后每次请求重新解析，失败时停止，不回退到旧地址或中继。客户端仅允许指定网段内的本地源地址、目标 IPv4 和指定网卡，关闭代理与 HTTP 跳转。这里只约束掌机到检索节点的一跳。HTTP 节点 ID 校验可以防止 IP 复用误连，无法抵抗冒充，限可信内网。校内两个 /22 之间经网关路由，示例 /16 是显式的允许范围，换网络需调整。

已登录同一 tailnet 的开发机从仓库根目录查找掌机可运行 `python agent/lan_peer.py coscene1 --cidr 10.4.0.0/16 --interfaces WLAN`。Linux 改用实际的物理网卡名。只返回候选 IP，SSH 仍需核对主机密钥。Tailscale 协调与探测可能访问外网，业务检索使用筛选出的局域网地址。掌机启用 shields-up 后仍可从校园网走普通 SSH。重新获取登录链接可在掌机运行 `sudo tailscale up --accept-dns=false --accept-routes=false --shields-up`。

## 测试

在仓库根目录执行以下命令。离线测试使用模拟模型与模拟 Tailscale 状态，不需要密钥或 GPU。

```bash
python -B -m unittest discover -s tests -p test_phase1.py
python -B -m unittest discover -s tests -p test_lan_peer.py
```
