# Relay - 多源信号跟单系统

分布式交易信号跟单系统：**Cloudflare Gateway**（Workers 边缘）接收 Telegram/飞书喊单并用 LLM 解析，WebSocket 毫秒级直推给各客户的 **Worker**（本仓库主体），Worker 经风控管线在 MT5 执行。

## 系统架构

```
Telegram setWebhook ─┐
                     ├─▶ Cloudflare Gateway（gw.relaysignal.dev）
飞书事件订阅 ────────┘    cloudflare-gateway/ 子项目
                          ├─ Workers AI 解析（LLM 意图 + 正则提参）
                          ├─ Durable Object：seq/backlog 持久化、源管理、规则、Prompt
                          └─ React 管理后台（同域根路径）
           │ wss://（WS 直推）+ last_seq 断线补发
    ┌──────┼──────┐
    ▼      ▼      ▼
 Worker  Worker  Worker    ← 本仓库（mode: worker，唯一模式）
    │
    ├─ source_rules 按信号源控制 disabled / test / live（新源默认 live，可配 default_source_status: test 保守模式）
    ├─ 风控管线：门控(gate) / 频率限制(guard) / 保本损(breakeven) / 学习熔断(learning)
    ├─ SL/TP 监控、pending 同步、Session 管理
    └─ MT5 执行（三通道，见下）
```

> 历史说明：VM 版 Gateway（自建服务器收信号+SSE 广播）已整体退役并从本仓库移除，
> 由 [cloudflare-gateway/](cloudflare-gateway/) 取代；`mode: gateway` 启动会直接报错。

## MT5 执行通道

| 通道 | 适用 | 原理 |
|------|------|------|
| **Manager API**（推荐） | 自家 bifu MT5 服务器上的账户 | HTTP 直连 mt5-manager-api，**无需 MT5 终端**，Worker 可跑任意环境（[部署指南](docs/manager-api-deploy.md)） |
| EA Bridge | 任意 broker，macOS/Windows | [RelayBridge.mq5](mql5/RelayBridge.mq5) 共享文件协议，需本机 MT5 终端 |
| 原生 API | 任意 broker，仅 Windows | `MetaTrader5` 包直连本机终端 |

## 快速开始（Worker）

使用 Python 3.11+ 和 uv，克隆私有仓库前请先确认 GitHub 账号有读取权限。

```bash
git clone https://github.com/rock2126/signal-relay.git
cd signal-relay
uv sync
cp -n .env.example configs/.env.worker
```

在 `configs/.env.worker` 中填写 `GATEWAY_URL`、`WORKER_API_KEY`、`WORKER_ID` 和所选通道的凭证。默认配置使用 [Manager API](docs/manager-api-deploy.md)。其他通道见 [macOS EA Bridge](docs/macos-deploy-guide.md) 和 [Windows 原生 API](docs/windows-deploy.md)。

> **首次启动前请检查 `configs/config.worker.yaml`。** 默认配置会真实下单。仅做模拟时，将 `worker.default_source_status` 和 `source_rules` 中各已有源的 `status` 都设为 `test`。

```bash
uv run python main.py --config configs/config.worker.yaml
```

日志出现 `Gateway WebSocket connected` 表示 Worker 已连接 Gateway。

## 功能特性

| 特性 | 位置 | 说明 |
|------|------|------|
| 多消息源 | Gateway | Telegram Webhook、飞书事件订阅（支持 text 与 post 富文本），群/人白名单 |
| LLM 解析 | Gateway | Workers AI（默认 `@cf/meta/llama-3.1-8b-instruct-fast`，1-2s）+ 正则规则降级，规则/Prompt 可在管理后台在线编辑热生效 |
| 可靠分发 | Gateway | 信号 seq + backlog 落 Durable Object SQLite，Worker 断线重连按 last_seq 补发；陈旧回放（>90s）只推进游标不执行 |
| 源级开关 | Worker | 新信号源自动注册（默认 live 真实执行；`worker.default_source_status: test` 可改保守模式），看板每源一键切换 |
| 风控 | Worker | 开仓门控、持仓冲突策略、每日单数上限、SL/TP 方向校验、保本损、缺损单告警 |
| 学习层 | Worker | 交易结果反馈学习 + 种子保护 + 按模式熔断（[详解](docs/learning-circuit.md)） |
| SL/TP 监控 | Worker | 轮询平仓历史，止损/止盈触发自动推送飞书通知 |
| 遥测与远程控制 | 双向 | Worker 经 WS 每 30s 上报 MT5 状态/净值/持仓/源规则；CF 后台可远程切每源 test/live、暂停/恢复 |

## 管理后台

**Gateway 后台**：<https://gw.relaysignal.dev/>（Bearer ADMIN_TOKEN 登录）
概览信号流、源管理（启停热生效）、正则规则 + LLM 智能提取、意图 Prompt 在线编辑、喊单解析测试、Worker 注册表管理。

Worker 无本地管理页面。请在 Gateway 后台查看 MT5 状态、持仓和信号源，或在 Worker 所在机器上访问 `http://127.0.0.1:8080/health` 检查服务状态。

## Worker API 接口

| 接口 | 方法 | 鉴权 | 说明 |
|------|------|------|------|
| `/health` | GET | 无 | 健康检查 |
| `/state` `/pause` `/resume` `/stop` | GET/POST | admin session | Agent 状态与生命周期 |
| `/admin/api/*` | GET/POST/PUT | 本机免密 | 状态、配置、信号源管理和模拟测试 |

（消息源 Webhook 由 Cloudflare Gateway 承接，Worker 不再暴露 `/webhook/*`。）

## 文档

- [文档索引](docs/index.md)
- [架构设计](docs/architecture.md) / [核心流程](docs/flow.md) / [算法逻辑](docs/algorithm.md)
- [Cloudflare Gateway 部署与运维](cloudflare-gateway/README.md)
- [Worker 部署](docs/deploy-guide.md) / [无终端部署（Manager API）](docs/manager-api-deploy.md)
- [macOS EA Bridge](docs/macos-deploy-guide.md) / [Windows 部署](docs/windows-deploy.md)

## 许可证

本项目采用 [MIT + NO CLAUDE（MITNC-1.0）](LICENSE)。许可证允许符合条件的使用者复制、修改、分发和商用，明确排除 Anthropic 及第 2 条列出的相关主体。再分发时须保留版权声明、许可声明和第 2 条限制。

第三方依赖遵循各自的许可证。
