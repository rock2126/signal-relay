# 无终端部署（Manager API 模式）

> 替代「aliyun Windows ECS + MT5 终端 + 定时启停」的部署方式：Worker 经
> mt5-manager-api HTTP 服务直连自家 bifu MT5 服务器下单，不需要任何 MT5
> 终端，Worker 进程可以跑在任意 Linux/macOS/容器环境。

## 为什么原来需要一台 Windows ECS

老架构里执行链路依赖一个**运行中的 MT5 终端**（`MetaTrader5` Python 包
或 EA Bridge 都要和 terminal64 通信），终端只能跑在 Windows（或 Wine），
于是需要一台 ECS，为省成本再配定时启停。Manager API 模式把执行改为
服务器侧直连，这台机器和它的全部运维（定时任务、自启脚本、自动登录
配置）整体作废。

## 架构

```
CF Gateway ──WS/SSE──▶ Worker (任意环境)
                    │ ManagerAPIExecutor (HTTP/REST)
                    ▼
              mt5-manager-api (K8s, Wine 容器)
                    │ Manager 权限
                    ▼
              bifu MT5 服务器
```

## 前提

1. **mt5-manager-api 已部署包含 UpdateOrder HTTP 修复的版本**
   （commit `fb8d302`，修复前 REST 改挂单/改持仓 SL/TP 均不生效——
   relay 的止损止盈修改信号依赖它）
2. 跟单账户在自家 bifu MT5 服务器上（Manager 账号权限范围内）；
   **别家 broker 的账户不适用**，仍走 EA Bridge / Windows 原生 API

## 配置

`configs/config.worker.yaml`：

```yaml
executor:
  default_exchange: mt5
  mt5:
    enabled: true
    manager_api: true                       # ← 开启后 ea_bridge 等其他通道被忽略
    manager_api_url: ${MANAGER_API_URL:}    # 如 http://mt-manager-api:8080
    manager_api_token: ${MANAGER_API_TOKEN:}  # 服务端 AUTH_ENABLED 时必填 (X-Internal-Token)
    login: ${MT5_LOGIN:0}                   # 交易账户
    symbol: XAUUSD
    default_amount: 0.01
    magic: 234000
```

`configs/.env.worker`：

```bash
MANAGER_API_URL=http://mt-manager-api:8080
MANAGER_API_TOKEN=your_internal_token
MT5_LOGIN=50009647
```

## 与终端模式的行为差异

| 方面 | 终端模式（EA Bridge / 原生 API） | Manager API 模式 |
|------|------|------|
| 依赖进程 | MT5 终端必须运行 | 无终端；依赖 mt5-manager-api 服务可用 |
| 订单 magic | EA magic 标记 | Manager 通道 ExpertID=0；relay 自身平仓靠执行器本地 `_recent_closed` 记录去重 |
| SL/TP 触发识别 | deal reason 常量 | deal comment 标记（`[sl ..]` / `[tp ..]`），券商侧固定写入 |
| SL/TP 监控 | 轮询终端平仓历史 | 轮询 `GET /api/v1/query/deals/{login}`（monitor 逻辑不变） |
| 券商最小止损距离 | 本地 stops_level 预校验 | 交给服务端拒单（方向校验仍在本地） |

## 迁移 checklist（退役 Windows ECS）

1. dev 环境 E2E：喊单 → 开仓 → 改止损 → 止盈触发通知，全链路验证一遍
2. Worker 配置切到 `manager_api: true`，在新环境（K8s / 任意 Linux）启动
3. Dashboard 确认 MT5 状态绿灯、下一个交易时段观察实际成交
4. 删除 ECS 上的任务计划（MT5 自启、Relay 自启）
5. 停用/释放 ECS 实例，删除阿里云控制台的 6 个定时启停任务

## 相关代码

- 执行器：`src/executor/manager_api.py`（实现 `MT5LikeExecutor` 完整协议）
- 测试：`tests/test_manager_api.py`
- 服务端：mt5-manager-api 仓库（gRPC + HTTP 双协议，K8s Wine 容器）
