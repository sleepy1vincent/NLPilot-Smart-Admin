# NLPilot · 智能商品管理系统

> 用一句中文完成商品管理：本地大模型负责理解与决策，工具负责执行，数据库是唯一事实来源。

**技术栈**：Python 3.12 · Flask 3.1 · MySQL 8.0 · ChromaDB · Angular 22 · Ollama（`qwen2.5:7b` + `bge-m3`）

---

## 1. 核心原则

| 原则 | 落地方式 |
|---|---|
| 副作用只能由工具产生 | 模型不直接写库；`tool_calls` 为空 ⇒ 本轮没有任何数据变化 |
| 事实只能由工具返回 | 价格、库存、销量一律来自工具结果，不靠模型记忆 |
| 派生指标由代码算 | 日均销量、可售天数、折扣候选、补货量都在 Python 里算完再交给模型 |
| 回答要落地 | 工具调完、结果回灌后，模型才能用文字收口；知识类结果直接走收口，不再给工具 |

---

## 2. 架构

### 2.1 分层

```mermaid
flowchart TB
    FE["Angular 前端<br/>对话 / 实际操作 / 商品表"]
    API["Flask 路由层 · /api"]
    RT["router<br/>写操作安全闸 + 意图分类"]
    AG["agent_service<br/>多步循环 · 批量工具 · 取消"]
    NLU["nlu_service<br/>Ollama qwen2.5:7b"]
    TOOLS["tools.py<br/>15 个工具（13 业务 + 2 对话）"]
    KB["kb_service<br/>Chroma kb_v2 + bge-m3"]
    RAG["商品语义检索<br/>Chroma product_v2"]
    DB[("MySQL")]
    OLL[("Ollama :11434")]

    FE -->|POST /api/chat/stream| API
    API --> RT
    RT -->|意图命中| KB
    API --> AG
    AG <--> NLU
    NLU <--> OLL
    AG --> TOOLS
    TOOLS --> DB
    TOOLS --> RAG
    TOOLS --> KB
    API -->|SSE step / done| FE
```

四层职责：

| 层 | 位置 | 负责 | 不负责 |
|---|---|---|---|
| 路由层 | `backend/routes/` | 参数校验、会话、SSE、落库 | 业务判断 |
| 服务层 | `backend/services/` | 决策、执行、检索、防幻觉、计时 | 直接拼 SQL |
| 数据层 | `backend/dao/` | 参数化 SQL、事务 | 决定"该不该做" |
| 前端 | `frontend/src/` | 展示与交互 | 任何业务规则 |

### 2.2 一次请求的完整链路

```
用户输入
  │
  ▼
POST /api/chat/stream
  ├─ 取最近 N 轮历史（conversation_dao）
  ├─ request_id 注册取消句柄（cancel_service）
  └─ router.route(msg)
        ├─ 写操作安全闸命中 ──────────────┐
        ├─ 意图分类偏向"知识题" ──► 检索 kb_v2 ─┤
        └─ 其余 ─────────────────────────┘
                                           │
                                           ▼
                          agent_service.run_loop(msg, history, kb_hits)
                            ├─ kb_hits 注入为系统上下文（资料，不是答案）
                            ├─ recognize：模型返回 0~N 个 tool_calls
                            ├─ 工具逐个执行（写操作一轮最多 1 次）
                            ├─ 结果回灌（assistant tool_calls + tool 结果）
                            └─ 重复直到：模型文字收口 / 触顶 / 需要确认
                                           │
                                           ▼
                            落库（对话 + 动作日志）→ SSE done
```

### 2.3 关键模块

| 模块 | 作用 |
|---|---|
| `services/router.py` | 意图分类：样例问句算中心向量，和"数据类/知识类"比相似度，差距不够就退回工具 |
| `services/nlu_service.py` | 拼 messages、调 Ollama、重试、tool_call 泄漏恢复、收口总结 |
| `services/agent_service.py` | 单步 / 多步循环、批量工具、写预算、结果压缩、取消 |
| `services/product_service.py` | 工具分发、商品名解析（精确 → 模糊 → 多候选反问） |
| `services/tools.py` | 15 个工具：查询、推荐、增删改、销售、进货、知识检索、clarify/refuse |
| `services/kb_service.py` | Markdown → 按 `##` 切块 → bge-m3 向量 → 检索（余弦阈值 0.62） |
| `services/guard_service.py` | 判断"这次有没有真的执行"，不信模型的自述 |
| `services/timing.py` | 分阶段计时：llm / tool / rag / tokens，供 `/api/metrics` |
| `services/logbus.py` | stdout 捕获 + 环形缓冲 + 订阅，供 `/api/logs` 与 SSE |

---

## 3. 关键机制

### 3.1 防幻觉的三道闸

1. **工具闸**：没有 `tool_calls`，模型文字默认丢弃（`FREE_CHAT=0` 时走兜底模板）。
2. **结构闸**：事实只从 `steps` 里取；前端「实际操作」与对话分开渲染，对不上就是没做。
3. **参数闸**：商品名先精确、再模糊；多候选时反问，避免拿错商品去改价/删除。

### 3.2 分流：先判意图，再决定要不要检索

```
写操作 + 推荐 → 工具通道
像知识题      → 检索一次；有命中就把资料注入上下文
其余          → 工具通道
```

意图分类不写关键词表，用样例问句（`services/route_seeds.py`）算中心向量：

```python
s_data, s_kb = router.intent("清库存怎么定价")   # 0.658 / 0.762
```

差距小于 `ROUTE_MARGIN` 就退回工具——宁可让模型自己调 `search_knowledge`，也不硬判。

**检索只是备料，不再独占一条通道**：资料注入后仍然进同一个循环，所以「查库存 + 按规则定价」这种题可以一边调 `query_products`，一边用资料判档位。

### 3.3 多步与多工具

- 一次响应里可以带多个 `tool_calls`，**按顺序执行**，一轮最多 4 个；
- 同一批只放行第一个写操作，其余标「本轮已执行过写操作」；
- 同名同参的调用会被去重，标「重复调用」；
- 任意结果 `need_confirm` / `need_clarify` ⇒ 立刻交前端，本批剩余不执行；
- 任意结果是知识类（`internal`）⇒ 直接收口总结，不再给工具。

### 3.4 `message` 与 `hint` 的分工

| 字段 | 给谁 | 内容 |
|---|---|---|
| `message` | 用户 | 只写事实/结论/失败原因；禁止"请用 X 工具"这类操作指令 |
| `hint` | 模型 | 参数错在哪、下一步怎么改；用户看不到 |

回灌时，**查询类结果（带 `data`/`first`）不把 `message` 给模型**，只给数据 + `count` + `hint`，避免模型把文案原样转述给用户。变更类没有数据，`message` 仍保留——那是它唯一的结果说明。

### 3.5 上下文窗口

Ollama 默认 `num_ctx=2048`。15 个工具的 schema + 系统提示词 + 工具结果很容易超，超了不会报错，而是**静默截断**——模型看不到工具结果，只会回"请问你要查什么"。

所以所有 `ollama.chat` 显式带 `num_ctx=8192`（`OLLAMA_NUM_CTX` 可调），并把 `keep_alive` 设为 `30m`，避免频繁切模型导致重载。

### 3.6 流式、取消、可观测

- **SSE**：每执行一步推一个 `event: step`，结束推 `event: done`；`fetch` + `ReadableStream`（EventSource 不能 POST）；
- **取消**：前端带 `request_id` 调 `/api/chat/cancel`，后端在线程里检查 `threading.Event`；
- **计时**：`llm_ms / tool_ms / rag_ms / prompt_tokens / eval_tokens`，`GET /api/metrics` 聚合最近若干次；
- **日志**：stdout 被 tee 进环形缓冲，`GET /api/logs` 拉取，`GET /api/logs/stream` 订阅。

---

## 4. 目录结构

```
NLPilot - Smart Admin/
├─ backend/
│  ├─ app.py                 # Flask 入口、日志、启动预热
│  ├─ config.py              # 全部环境变量
│  ├─ db.py                  # 连接池、事务
│  ├─ dao/                   # 商品、销售、进货、会话
│  ├─ routes/                # chat / products / sales / purchases / asr / logs
│  ├─ services/              # agent / nlu / router / product / kb / guard / timing / logbus
│  ├─ prompts/system_prompt.py
│  ├─ knowledge/             # 运营知识（定价、补货、促销、退货、品类）
│  ├─ rag_store/             # Chroma 持久化（product_v2 / kb_v2）
│  └─ tests/                 # 冒烟测试 + 评测集（evalkit）
├─ frontend/                 # Angular 22（zoneless）
├─ database/init.sql
├─ docs/
└─ run.py
```

---

## 5. 快速开始

### 5.1 环境

- Python 3.12、Node.js 18+、MySQL 8.0
- Ollama，并拉取两个模型：

```bash
ollama pull qwen2.5:7b
ollama pull bge-m3
ollama serve
```

### 5.2 数据库

```bash
mysql -u root -p -e "CREATE DATABASE nlpilot CHARACTER SET utf8mb4;"
mysql -u root -p nlpilot < database/init.sql
copy backend\.env.example backend\.env    # 至少改 DB_PASSWORD
```

### 5.3 依赖

虚拟环境在项目根目录：

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r backend\requirements.txt
```

语音识别（可选）：

```bash
pip install -r backend\requirements-asr.txt
set HF_ENDPOINT=https://hf-mirror.com
```

### 5.4 启动

```bash
python run.py           # 或双击 启动.bat
```

浏览器打开 **http://127.0.0.1:5001**。生产可用 waitress：

```bash
scripts\serve.bat
```

### 5.5 前端

改过 Angular 代码要重新构建，Flask 直接托管 `dist`：

```bash
cd frontend
npm install
npm run build
```

### 5.6 验证

```bash
curl http://127.0.0.1:5001/api/health
```

返回 `products`、`with_description`、`rag.vectors` 即正常（商品数、已富化数、向量数）。

---

## 6. 配置项

写在 `backend/.env`：

| 变量 | 默认 | 说明 |
|---|---|---|
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_PASSWORD` / `DB_NAME` | 127.0.0.1 / 3306 / root / 空 / nlpilot | MySQL |
| `OLLAMA_HOST` | http://127.0.0.1:11434 | Ollama 地址 |
| `OLLAMA_MODEL` | qwen2.5:7b | 决策模型 |
| `OLLAMA_NUM_CTX` | 8192 | 上下文窗口；低于 4096 工具一多就会截断 |
| `FLASK_PORT` | 5001 | 端口 |
| `CHAT_LOOP` | 0 | 1 = 开启多步循环（评测需要） |
| `CHAT_MAX_STEPS` | 3 | 循环上限 |
| `CHAT_HISTORY_TURNS` | 3 | 带多少轮历史 |
| `FREE_CHAT` | 1 | 1 = 模型不调工具时直接返回它的文字（观察期开关） |
| `KB_ROUTE` | 1 | 1 = 开启预检索 |
| `KB_ROUTE_THRESHOLD` | 0.6 | 知识检索命中阈值 |
| `ROUTE_MARGIN` | 0.02 | 意图相似度差小于它就退回工具 |
| `LOG_TEE` / `LOG_CONSOLE` | 1 / 1 | stdout 捕获与终端输出 |
| `ASR_ENABLED` / `ASR_MODEL` / `ASR_DEVICE` / `ASR_COMPUTE` | 1 / 本地路径 / cpu / int8 | 语音识别 |
| `ASR_MAX_SECONDS` / `ASR_VAD` / `ASR_MAX_MB` | 30 / 1 / 6 | 录音上限、静音裁剪、上传大小 |

---

## 7. API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 商品数、向量数、ASR 状态 |
| POST | `/api/chat` | 一轮对话（非流式） |
| POST | `/api/chat/stream` | 一轮对话（SSE：step / done / error） |
| POST | `/api/chat/cancel` | 按 `request_id` 中断本轮 |
| POST | `/api/chat/confirm` | 确认删除 / 打折 |
| GET | `/api/conversations` | 会话列表 |
| GET/DELETE | `/api/conversations/<id>` | 历史与删除 |
| GET/POST | `/api/products` | 列表（分页）/ 新增 |
| PUT/DELETE | `/api/products/<name>` | 修改 / 删除 |
| GET/POST | `/api/sales` | 销售记录 / 记录销售 |
| GET | `/api/sales/summary` | 销量聚合 |
| GET | `/api/purchases` | 进货记录 |
| GET | `/api/metrics` | 最近 N 次耗时聚合 |
| GET | `/api/logs` | 日志快照 |
| GET | `/api/logs/stream` | 日志 SSE |
| GET | `/api/asr/health` | 语音模型是否就绪 |
| POST | `/api/asr` | 上传音频 → 文本 |

---

## 8. 评测

```bash
cd backend
python tests/agent_eval.py
```

- 用例在 `tests/evalkit/cases.py`，判分在 `tests/evalkit/judge.py`；
- 检查维度：工具是否命中、参数、结果是否非空、executed、步数、回答是否含真实商品/数字、引用是否标注；
- 写操作用 dry-run，不会真的改库；
- 结果落 `tests/eval_failures.jsonl`，便于逐条复盘。

---

## 9. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `Can't connect to MySQL server` | MySQL 没起 | 启动 MySQL80 服务 |
| 对话没反应 / AI 服务不可用 | Ollama 没起或模型没拉 | `ollama serve`、`ollama pull qwen2.5:7b` |
| 模型答非所问、"请问你要查什么" | `num_ctx` 太小，工具结果被截断 | 调大 `OLLAMA_NUM_CTX` |
| 明明查到了却说"没有" | 工具静默失败被当成空结果 | 看日志里 `tool_ms=0` 和 steps 的 `ok` |
| 页面还是旧界面 | 前端没构建 / 浏览器缓存 | `npm run build` 后 Ctrl+F5 |
| 语音按钮提示未就绪 | 没装 faster-whisper 或模型路径不对 | 见 5.3，检查 `ASR_MODEL` |

---

## 10. 已知限制

- **7B 的能力边界**：多步推理不稳定，靠提示词约束和结构兜底，不保证 100%；
- **`FREE_CHAT=1` 是观察期开关**：模型不调工具时的文字会被返回，数据类问题仍有幻觉风险；稳定后建议关掉；
- **知识库是示例内容**：`backend/knowledge/*.md` 里的折扣、补货、退货数字是演示值，上线前要换成真实政策；
- **阈值未校准**：`KB_ROUTE_THRESHOLD` 与 `ROUTE_MARGIN` 是经验值，换模型或语料后需要重测；
- **单进程**：默认 waitress 单进程，会话取消句柄与计时都在进程内。

---

更多历史细节见 [docs/README-full.md](docs/README-full.md)。
