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
           │ wss://（WS 直推，兼容 SSE）+ last_seq 断线补发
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

```bash
# 安装（Python >= 3.11）
pip install -e ".[web-ui]"          # 或 uv sync

# 配置连接凭证（configs/.env.worker，随配置文件自动加载）
cat > configs/.env.worker << 'EOF'
GATEWAY_URL=wss://gw.relaysignal.dev
WORKER_API_KEY=<服务商发放的 api_key>
WORKER_ID=客户标识
EOF

# 启动
python main.py --config configs/config.worker.yaml
```

日志出现 `Gateway WebSocket connected` 即接入成功。执行器按 `configs/config.worker.yaml` 的 `executor.mt5` 选择通道（`manager_api` / `ea_bridge` / 原生）。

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

**Worker 本地后台**：`http://localhost:8080/admin/dashboard`
本机免密登录（远程用密码 / Magic Link）；MT5 状态、持仓、成交时间线、每源 test/live 开关、配置热重载、喊单模拟测试。初始密码在首启生成的 `configs/admin_initial_password.txt`。

## Worker API 接口

| 接口 | 方法 | 鉴权 | 说明 |
|------|------|------|------|
| `/health` | GET | 无 | 健康检查 |
| `/state` `/pause` `/resume` `/stop` | GET/POST | admin session | Agent 状态与生命周期 |
| `/admin/*` | - | admin session | 管理后台页面与 API |

（消息源 Webhook 由 Cloudflare Gateway 承接，Worker 不再暴露 `/webhook/*`。）

## 文档

- [文档索引](docs/index.md)
- [架构设计](docs/architecture.md) / [核心流程](docs/flow.md) / [算法逻辑](docs/algorithm.md)
- [Cloudflare Gateway 部署与运维](cloudflare-gateway/README.md)
- [Worker 部署](docs/deploy-guide.md) / [无终端部署（Manager API）](docs/manager-api-deploy.md)
- [macOS EA Bridge](docs/macos-deploy-guide.md) / [Windows 部署](docs/windows-deploy.md)

## License

MIT
