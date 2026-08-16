# Relay - 多源信号跟单系统

分布式交易信号跟单系统：云端 Gateway 接收喊单并用 LLM 解析，SSE 广播给多个客户本地的 Worker，各自在本地 MT5 执行。

## 系统架构

```
┌─────────────────────────────────────────────────────┐
│  Gateway（云端服务器, mode: gateway）                 │
│  ├─ Telegram / Lark 收集喊单消息                      │
│  ├─ LLM 解析信号（只解析一次，Rule 正则降级）           │
│  └─ SSE 广播给所有在线 Worker（seq + backlog 补发）    │
└──────────┬──────────────────────────────────────────┘
           │ GET /worker/stream (SSE, api_key 鉴权)
    ┌──────┼──────┐
    ▼      ▼      ▼
 Worker  Worker  Worker   （客户机器, mode: worker）
    │
    ├─ source_rules 按信号源控制 disabled / test / live
    ├─ 风控管线：门控(gate) / 频率限制(guard) / 保本损(breakeven)
    └─ MT5 执行（EA Bridge 文件协议 或 Windows 原生 API）
```

| 模式 | 说明 | 配置文件 |
|------|------|----------|
| `gateway` | 收信号 + 解析 + 广播，不执行交易 | `configs/config.gateway.yaml` |
| `worker` | 连 Gateway 收信号 + 本地 MT5 执行（默认模式） | `configs/config.worker.yaml` |

## 功能特性

| 特性 | 说明 |
|------|------|
| 多消息源 | Telegram（Long Polling）、飞书/Lark（WebSocket），列表式配置多群，每源独立控制 |
| LLM 解析 | 意图识别 + 正则提参，带历史上下文；失败自动降级正则规则 |
| MT5 执行 | Windows 原生 API 或跨平台 EA Bridge（共享文件协议，见 [mql5/](mql5/)） |
| 风控 | 开仓门控、每日单数上限、重复信号去重、SL/TP 方向与距离校验、保本损 |
| 学习层 | 交易结果反馈学习 + 种子保护 + 按模式熔断（见 [docs/learning-circuit.md](docs/learning-circuit.md)） |
| SL/TP 监控 | 轮询平仓历史，止损/止盈触发自动推送 Lark 通知 |
| Web 后台 | Dashboard 实时看板（SSE）、配置热重载、喊单解析测试、正则规则管理、Worker 注册管理 |

## 快速开始

```bash
# 安装（Python >= 3.11）
pip install -e ".[web-ui]"          # 或 uv sync

# Gateway 模式
python main.py --config configs/config.gateway.yaml

# Worker 模式（默认）
python main.py --config configs/config.worker.yaml
```

凭证通过环境变量注入（配置文件中 `${VAR}` / `${VAR:default}` 占位符），随配置文件自动加载同名 env 文件（`configs/.env.gateway` / `configs/.env.worker`）。

## Web 管理后台

启动后访问 `http://localhost:8080/admin/dashboard`。

- **鉴权**：本机（127.0.0.1）访问免登录；远程访问用密码登录，或在本机看板生成一次性 Magic Link（5 分钟有效、单次使用）
- **初始密码**：首次启动自动生成，写入 `configs/admin_initial_password.txt`（0600 权限）
- **改密码**：后台 Config 页，或 `python -c "from src.web.auth import update_password; update_password('newpass')"`

| 页面 | Gateway | Worker |
|------|---------|--------|
| Dashboard | 收集器状态、在线 Worker、信号日志 | MT5 状态、持仓、成交、信号时间线 |
| Config | 编辑配置 + 热重载 + Worker 注册管理 | 编辑配置 + EA Bridge 目录检测 + 每源 test/live 开关 |
| Chat / Rules | 喊单解析测试、正则规则管理 + LLM 智能提取 | 喊单解析测试（Mock 执行） |

## API 接口

| 接口 | 方法 | 鉴权 | 说明 |
|------|------|------|------|
| `/health` | GET | 无 | 健康检查 |
| `/webhook/telegram` `/webhook/lark` | POST | 签名 | 消息源 Webhook |
| `/worker/stream` | GET | api_key | Worker SSE 订阅（Gateway 模式） |
| `/state` `/pause` `/resume` `/stop` | GET/POST | admin session | Agent 状态与生命周期 |
| `/admin/*` | - | admin session | 管理后台页面与 API |

## 文档

- [文档索引](docs/index.md)
- [架构设计](docs/architecture.md) / [核心流程](docs/flow.md) / [算法逻辑](docs/algorithm.md)
- [Gateway/Worker 部署](docs/deploy-guide.md)
- [macOS EA Bridge 部署](docs/macos-deploy-guide.md) / [Windows 部署](docs/windows-deploy.md)

## License

MIT
