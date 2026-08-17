# Relay 文档索引

## 概述

Relay 是分布式交易信号跟单系统：Cloudflare Gateway（Workers 边缘）收 Telegram/飞书喊单并 LLM 解析，WebSocket 直推各客户 Worker，Worker 经风控管线在 MT5 执行。

## 文档目录

| 文档 | 说明 |
|------|------|
| [架构设计](architecture.md) | Gateway/Worker 分工、Worker 内部模块、接口与扩展 |
| [核心流程](flow.md) | Worker 启动、信号执行管线、SL/TP 监控、Session |
| [算法逻辑](algorithm.md) | 解析策略、SL/TP 校验、频率限制、Hook/Pipeline |
| [Cloudflare Gateway](../cloudflare-gateway/README.md) | Gateway 部署运维、管理后台、消息源接入 |
| [Worker 部署](deploy-guide.md) | 客户机器 Worker 部署（macOS/Windows/Linux） |
| [无终端部署](manager-api-deploy.md) | Manager API 模式：直连自家 MT5 服务器，无需终端 |
| [macOS EA Bridge](macos-deploy-guide.md) | Wine 版 MT5 + RelayBridge EA 文件协议 |
| [Windows 部署](windows-deploy.md) | Windows 原生 MT5 API 部署 |
| [学习层熔断](learning-circuit.md) | 种子保护 + 学习模式熔断机制 |
| [EA 安装](../mql5/README.md) | RelayBridge EA（v4 文件协议）安装与验证 |

## 架构概览

```text
Telegram Webhook ─┐
飞书事件订阅 ─────┼─▶ Cloudflare Gateway（gw.relaysignal.dev）
                  │     Workers AI 解析 + DO 持久化广播 + React 管理后台
                  │
                  │ wss://（毫秒级直推，last_seq 补发）
           ┌──────┼──────┐
           ▼      ▼      ▼
        Worker  Worker  Worker      ← 本仓库（mode: worker）
           │
           ├── source_rules（新源默认 live；可配 test 保守模式）
           ├── 风控：gate / guard / breakeven / learning
           ├── SL/TP 监控 + Session + 通知
           └── MT5 执行：Manager API（无终端）/ EA Bridge / 原生 API
```

## 特性清单

| 特性 | 说明 |
|------|------|
| 消息源 | TG Webhook + 飞书事件订阅（text/post 富文本），白名单过滤 |
| LLM 解析 | Workers AI（llama-fast，1-2s）意图识别 + 正则提参，规则/Prompt 后台在线编辑热生效 |
| 可靠分发 | seq + backlog 落 DO SQLite，断线补发，陈旧回放不执行 |
| 源级开关 | 新源默认 live 真实执行（`default_source_status: test` 可改保守模式），看板一键切换 |
| MT5 校验 | SL/TP 方向校验、stopsLevel 距离、动态成交模式 |
| SL/TP 监控 | 轮询平仓历史，自动推送止损/止盈报告 |
| 风控 | 开仓门控、冲突策略、每日上限、保本损、学习层熔断 |
| 管理后台 | Gateway（React @ gw.relaysignal.dev）；Worker 本地仅 `/admin/api/*` JSON 接口（本机免密） |

## 快速链接

- [README](../README.md)
- [Worker 配置](../configs/config.worker.yaml)
- [环境变量示例](../.env.example)
