# signal-relay Gateway on Cloudflare Workers

> 生产地址：**<https://gw.relaysignal.dev>**（自定义域，绑定在 wrangler.jsonc
> routes；workers.dev 子域同时可用）。下文 `<worker域名>` 均指它。
> 管理后台就在根路径（React SPA，Bearer ADMIN_TOKEN 登录）。

Gateway 的 Cloudflare Python Workers 实现：Webhook 收喊单 → Workers AI
解析 → Durable Object 持久化广播 → WebSocket 毫秒级直推 relay worker。

```text
Telegram setWebhook ─┐
                     ├─▶ 入口 Worker (FastAPI) ─ 验签/解密/白名单
Lark 事件订阅 ───────┘        │ /ingest
                              ▼
                  GatewayBroadcasterDO（单实例 "main"）
                  ├─ Workers AI 解析（LLM 意图 + 正则提参，vendor 同源码）
                  ├─ SQLite: seq/backlog/源管理/规则/Prompt/Worker 注册表
                  ├─ WebSocket 直推（hibernation）◀── worker（wss://，默认）
                  └─ /pull ◀── SSE 桥接（2s 轮询，兼容 https:// 旧客户端）

                  React 管理后台（admin-ui/，Workers assets 同域托管）
```

性能与可靠性（均已实测）：

- WS 直推 webhook→帧 **17-26ms 含规则解析**；LLM 路径 1-2s（llama-fast）
- seq/backlog 落 DO SQLite，重启不丢；worker 断线按 last_seq 补发
- 飞书支持 text 与 **post 富文本**，官方 AES-256-CBC 解密（Workers 侧 WebCrypto）

## 目录

| 位置 | 说明 |
|------|------|
| `src/entry.py` | 入口 Worker：webhook / WS 转发 / SSE 桥接 / 管理 API |
| `src/broadcaster_do.py` | DO 运行时：WS hibernation、解析装配、Workers AI 适配 |
| `src/do_logic.py` | 状态逻辑（纯 Python，tests/ 全覆盖）：seq/注册表/源/规则/KV |
| `src/pipeline.py` | signal_dict schema（与 relay 广播逐字段一致）+ SSE 帧 |
| `src/tg_webhook.py` `src/lark_webhook.py` | 消息提取 / 验签 / 解密 |
| `src/vendor/` | 从 `../src` 同步的解析层（**勿手改**，跑 `./sync_vendor.sh`） |
| `admin-ui/` | React + TypeScript 管理后台（Vite，构建产物由 assets 托管） |

## 部署

```bash
cd cloudflare-gateway
uv run --group dev pytest                    # 单测（无需 Cloudflare 环境）
./e2e_smoke.sh                               # 本地 workerd 全链路 E2E（5 步）

(cd admin-ui && npm install && npm run build)  # 管理后台构建
uv run --group deploy pywrangler deploy

# 密钥（已配好的生产值见 .deploy-secrets.local，gitignored）
uv run --group deploy pywrangler secret put ADMIN_TOKEN
uv run --group deploy pywrangler secret put BROADCAST_SECRET
uv run --group deploy pywrangler secret put LLM_API_KEY            # 仅第三方 API 模式
uv run --group deploy pywrangler secret put TELEGRAM_WEBHOOK_SECRET
uv run --group deploy pywrangler secret put LARK_ENCRYPT_KEY
uv run --group deploy pywrangler secret put LARK_VERIFICATION_TOKEN
```

LLM 默认走 **Workers AI binding**（`LLM_PROVIDER=workers-ai`，模型
`WORKERS_AI_MODEL` 横评后选定 `@cf/meta/llama-3.1-8b-instruct-fast`）；
改回第三方 API：`LLM_PROVIDER=custom` + `LLM_BASE_URL`/`LLM_MODEL`/`LLM_API_KEY`。

### 消息源接入

- **Telegram**：`curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<worker域名>/webhook/telegram&secret_token=<TELEGRAM_WEBHOOK_SECRET>"`
  （回退：`deleteWebhook`）
- **Lark**：开放平台 → 事件与回调 → 先把 Encrypt Key 设进 secret，再把请求地址
  改为 `https://<worker域名>/webhook/lark`（自动应答加密 challenge），订阅
  `im.message.receive_v1`，发版，把应用机器人拉进群
- 群/人白名单：wrangler vars `TELEGRAM_CHAT_IDS` / `TELEGRAM_USER_IDS` / `LARK_CHAT_IDS`

### Worker（客户端）接入

`config.worker.yaml`：`worker.gateway_url: "wss://<worker域名>"`（WS 直推）
或 `https://`（SSE 兼容）+ `api_key`（注册表发放；注册表为空时用 BROADCAST_SECRET）。

## 管理后台（React SPA @ 根路径）

概览信号流 / 源管理（运行时启停）/ 规则（自定义正则热生效 + 测试 + LLM 提取）/
意图 Prompt 在线编辑（热生效）/ 解析测试（支持临时 model 参数横评）/
Worker 注册表 CRUD / 配置只读视图。

## 管理 API（Bearer ADMIN_TOKEN）

| 接口 | 说明 |
|------|------|
| `GET /admin/api/state` | 在线 worker + 信号计数 |
| `GET /admin/api/signals?limit=` | 信号历史（backlog） |
| `GET/POST /admin/api/workers`、`POST .../toggle`、`DELETE .../{id}` | 注册表管理（注册表非空后共享密钥失效；停用即踢线） |
| `GET/POST /admin/api/sources(/toggle)` | 信号源自动发现与启停 |
| `GET/PUT /admin/api/rules`、`POST .../test`、`POST .../extract` | 正则规则（热生效 / 测试 / LLM 提取） |
| `GET/PUT /admin/api/prompt` | 意图 Prompt（热生效，占位符校验） |
| `POST /admin/api/parse-test` | 全链路解析测试（可选 `model` 临时指定） |
| `GET /admin/api/config` | 非敏感 vars + 密钥就位状态（只读） |
| `GET /admin/api/workers/{id}/telemetry` | Worker 遥测快照（MT5/净值/持仓/源规则，WS 上报） |
| `POST /admin/api/workers/{id}/control` | 远程控制：set_source_rule / pause / resume |
| `GET /admin/api/control-result/{cid}` | 控制回执查询 |

## 已知边界

- Python Workers 为 beta；DO SQLite / WS hibernation / ASGI 流式 / Workers AI
  binding 均已在生产验证
- PyPI 的 `cryptography` 在 Pyodide 下 import 即 WASM abort——解密走双后端
  （Workers=WebCrypto FFI，本地测试=cryptography），勿在 Workers 路径顶层导入
- SSE 桥接连接会让 DO 保持活跃计费；WS（hibernation）为推荐传输
- 学习层（trade memory）为 Worker 端能力，Gateway 不涉及
