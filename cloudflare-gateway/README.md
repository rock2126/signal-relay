# signal-relay Gateway on Cloudflare Workers

> 生产地址：**https://gw.relaysignal.dev**（自定义域，绑定在 wrangler.jsonc
> routes；workers.dev 子域同时可用）。下文 `<worker域名>` 均指它。

VM 版 Gateway 的 Cloudflare Python Workers 实现：Webhook 收喊单 →
LLM/规则解析 → Durable Object 持久化广播。**对 Worker 的 SSE 协议与
VM 版逐帧兼容**——客户机器上现有的 `gateway_client.py` 把 `gateway_url`
指过来即可，不需要升级。

```
Telegram setWebhook ─┐
                     ├─▶ 入口 Worker (FastAPI)
Lark 事件订阅 ───────┘        │ /ingest
                              ▼
                  GatewayBroadcasterDO（单实例 "main"）
                  ├─ vendor 的 LLM+规则解析（同 VM 版逐字节相同代码）
                  ├─ SQLite: seq / 信号 backlog / worker 注册表 / 消息历史
                  └─ /pull ◀── 入口 Worker SSE 桥接（2s 轮询）◀── relay worker
```

对比 VM 版的行为差异只有两点：

1. 信号推送延迟 +≤2s（SSE 桥接轮询间隔；喊单场景可忽略）
2. backlog/seq 落 DO SQLite，**重启不再丢**（VM 版是进程内存）

## 目录

| 文件 | 说明 |
|------|------|
| `src/entry.py` | 入口 Worker：webhook / SSE 桥接 / 管理 API |
| `src/broadcaster_do.py` | Durable Object 运行时胶水 |
| `src/do_logic.py` | 广播器状态逻辑（纯 Python，`tests/` 全覆盖） |
| `src/pipeline.py` | signal_dict schema（与 relay core.py 广播逐字段一致）+ SSE 帧 |
| `src/tg_webhook.py` `src/lark_webhook.py` | 消息提取 / 验签 / AES-GCM 解密 |
| `src/vendor/` | 从 `../src` 同步的解析层（**勿手改**，跑 `./sync_vendor.sh`） |

## 部署

```bash
cd cloudflare-gateway
uv run --group dev pytest            # 单测（27 个，无需 Cloudflare 环境）

# 本地全链路 E2E（需要 node + 项目内 wrangler；首次会下载 workerd）
# webhook 喊单 → 解析 → DO 广播 → SSE 收帧，已验证与 VM 版协议一致
./e2e_smoke.sh

# 或手动起 dev
uv run --group deploy pywrangler dev

# 配置密钥
uv run --group deploy pywrangler secret put LLM_API_KEY
uv run --group deploy pywrangler secret put BROADCAST_SECRET
uv run --group deploy pywrangler secret put ADMIN_TOKEN
uv run --group deploy pywrangler secret put TELEGRAM_WEBHOOK_SECRET   # 可选
uv run --group deploy pywrangler secret put LARK_ENCRYPT_KEY          # 或 LARK_VERIFICATION_TOKEN

# 非敏感配置在 wrangler.jsonc 的 vars 里改：
#   TELEGRAM_CHAT_IDS / TELEGRAM_USER_IDS / LARK_CHAT_IDS / SYMBOL / LLM_MODEL...

uv run --group deploy pywrangler deploy
```

### 消息源切换（一次性）

- **Telegram**：`curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<worker域名>/webhook/telegram&secret_token=<TELEGRAM_WEBHOOK_SECRET>"`
- **Lark**：开放平台 → 事件订阅 → 请求网址改为 `https://<worker域名>/webhook/lark`（自动回 url_verification challenge）

### Worker（客户端）切换

`config.worker.yaml` 里 `worker.gateway_url` 改为 `https://<worker域名>`，其余不动。

### Phase 1：AI Gateway

在 Cloudflare 控制台建一个 AI Gateway，把 `LLM_BASE_URL` 设为
`https://gateway.ai.cloudflare.com/v1/<ACCOUNT_ID>/<GATEWAY>/compat`
（OpenAI 兼容端点）。VM 版 relay 同样适用——`.env` 里改 `LLM_BASE_URL`
一行即可，代码零改动。

## 管理 API

`Authorization: Bearer <ADMIN_TOKEN>`：

| 接口 | 说明 |
|------|------|
| `GET /admin/api/state` | 在线 worker + 信号计数 |
| `GET /admin/api/workers` | 注册表（api_key 掩码） |
| `POST /admin/api/workers` | `{"worker_id": "客户A", "api_key": "gwk_..."}` |
| `POST /admin/api/workers/toggle` | 启停（停用即踢线） |
| `DELETE /admin/api/workers/{id}` | 删除 |

## 已知边界（v1）

- Python Workers 为 beta；DO SQLite / stub fetch / ASGI 流式已通过
  `e2e_smoke.sh` 在本地 workerd 实测（health / TG webhook / 规则解析 /
  SSE 回放全通）；LLM 出站调用需部署后验证
- **飞书加密模式已实现双后端**：Workers 上走 WebCrypto FFI（PyPI 的
  `cryptography` wheel 在 Pyodide 下 import 即 WASM abort，绝不能在该
  环境导入），本地/测试走 cryptography；`lark_probe.py` 已在 workerd
  里验证加密事件解密 + 验签拒绝（本地密钥放 `.dev.vars`，勿提交真实密钥）
- Worker 长连接走 SSE 桥接；DO 原生 WebSocket 直推（hibernation）留作
  后续优化——relay 客户端已支持 `wss://` 传输（`gateway_client.py`），
  服务端补上即可切换
- 管理后台只有 API 没有页面；规则/Prompt 在线编辑不在 v1 范围
- 学习层（trade memory）为 Worker 端能力，Gateway 不涉及
