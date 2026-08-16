# Relay 文档索引

## 概述

Relay 是一个分布式交易信号跟单系统：Gateway（云端）接收 Telegram/Lark 喊单并用 LLM 解析，SSE 广播给多个 Worker（客户本地），各自在本地 MT5 执行。

## 文档目录

| 文档 | 说明 |
|------|------|
| [架构设计](architecture.md) | 分层架构、接口设计、注册表、扩展开发 |
| [核心流程](flow.md) | 启动流程、消息处理、AppState、Hook、Pipeline、SL/TP 监控 |
| [算法逻辑](algorithm.md) | 解析策略、SL/TP 校验、频率限制、Hook 生命周期 |
| [Gateway/Worker 部署](deploy-guide.md) | 云端 Gateway + 客户 Worker 完整部署 |
| [macOS 部署](macos-deploy-guide.md) | EA Bridge 文件协议方案（Wine 版 MT5） |
| [Windows 部署](windows-deploy.md) | Windows 服务器部署（原生 MT5 API） |
| [无终端部署](manager-api-deploy.md) | Manager API 模式：直连自家 MT5 服务器，无需终端 |
| [学习层熔断](learning-circuit.md) | 种子保护 + 学习模式熔断机制 |
| [EA 安装](../mql5/README.md) | RelayBridge EA（v4 文件协议）安装与验证 |
| [Cloudflare Gateway](../cloudflare-gateway/README.md) | Gateway 的 Workers 版（Python Workers + DO） |

## 架构概览

```
Gateway（云端, mode: gateway）
  Telegram / Lark 收集 → LLM 解析（Rule 降级）→ SSE 广播
        │ /worker/stream
        ▼
Worker（客户本地, mode: worker）
  source_rules(disabled/test/live) → 风控管线（gate/guard/breakeven）
        → MT5 执行（EA Bridge 文件协议 / Windows 原生 API）
        → SL/TP 监控 + Lark 通知 + 学习层
```

## 快速链接

- [README](../README.md)
- [Gateway 配置](../configs/config.gateway.yaml) / [Worker 配置](../configs/config.worker.yaml)
