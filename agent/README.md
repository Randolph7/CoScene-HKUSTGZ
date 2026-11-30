# CoScene Agent（设备端对话终端）

跑在 CardputerZero（Raspberry Pi CM0，Debian 13，352 MB 内存）上的随身助手。
算力全部走云端 API，本地只负责交互、记忆和编排。

## 为什么单独一套

`coscene/` 是算力节点，要装 onnxruntime、opencv、rapidocr、models —— CM0 上跑不动。
`agent/` 反过来：**只用 Python 标准库**，不装任何第三方包，专门负责"跟人打交道"。

两者通过 HTTP 协作：agent 调节点的 `/api/search`，节点回结果，agent 用人话讲给用户。

## 文件

| 文件 | 作用 |
|---|---|
| `agent.py` | 主循环、命令、上下文拼装、工具循环 |
| `llm.py` | OpenAI 兼容流式客户端（`urllib` + SSE），支持 function calling |
| `memory.py` | 滚动摘要 + 结构化事实 + 上下文注入 |
| `tools.py` | 工具注册与调度，目前接 `search_photos` |
| `PLAN.md` | 路线图与设计取舍 |

## 部署

```bash
# 设备上
mkdir -p ~/agent ~/.agent
# 把本目录三个 .py 拷到 ~/agent

echo 'AGENT_API_KEY=sk-xxxx'  > ~/.agent/env
echo 'AGENT_MODEL=deepseek-chat' >> ~/.agent/env
chmod 600 ~/.agent/env

cat > ~/agent/run.sh <<'EOF'
#!/bin/bash
set -e
ENV_FILE="$HOME/.agent/env"
[ -f "$ENV_FILE" ] && set -a && . "$ENV_FILE" && set +a
cd "$(dirname "$0")"
exec python3 agent.py "$@"
EOF
chmod 755 ~/agent/run.sh
```

**Key 只放在 `~/.agent/env`（600 权限）**，不进命令行参数、不进仓库。

## 使用

```bash
~/agent/run.sh              # 进入对话
~/agent/run.sh --memory     # 看它记住了什么
~/agent/run.sh --stats      # 记忆统计
~/agent/run.sh --clear      # 清空记忆
~/agent/run.sh --offline    # 不联网的回声模式，验证交互链路
AGENT_TIMING=1 ~/agent/run.sh   # 显示首字延迟与 token 用量
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENT_API_KEY` | — | 也接受 `DEEPSEEK_API_KEY` / `COSCENE_API_KEY` |
| `AGENT_API_BASE` | `https://api.deepseek.com` | 任何 OpenAI 兼容端点 |
| `AGENT_MODEL` | `deepseek-chat` | |
| `AGENT_MAX_TOKENS` | `800` | 控制回复长度与成本 |
| `AGENT_TIMING` | 空 | 非空则打印延迟统计 |

## 记忆机制

```
每轮对话 → turns 表
累计 6 条  → 抽事实（key=value）→ facts 表
累计 10 条 → 压缩摘要 → summaries 表

请求时拼装：
  系统提示 + facts + 最近摘要 + 最近 12 轮原文 + 本轮输入
```

事实最多 30 条、摘要 200 字，超出自动淘汰，避免无限膨胀。

## 状态

- ✅ P0 骨架 / P1 流式对话 / P2 短期记忆 / P3 摘要与事实
- ✅ P4 工具调用（`search_photos` → 节点的 `POST /api/search`）
- ⬜ P3 后半：FTS 历史召回
- ⬜ P5 语音

## 和节点的配合

`search_photos` 把问题转发给 `AGENT_NODE_URL`（默认 `http://127.0.0.1:8765`）指向的 CoScene 节点。

**注意接口是表单编码**，不是 JSON：

```
POST /api/search
Content-Type: application/x-www-form-urlencoded

q=注意力机制
```

发 JSON 会被解析成空查询，静默退化为按时间排序——看起来像查到了，其实什么都没匹配。
