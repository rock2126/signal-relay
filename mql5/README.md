# RelayBridge EA（MetaTrader 5 智能交易桥）

## EA 是什么

EA（Expert Advisor，智能交易/专家顾问）是 MetaTrader 平台上用 MQL5 编写的
自动交易程序，挂载到图表后由终端自动运行、自动下单，订单以 magic number
标识来源。

在 signal-relay 中，EA Bridge 是三条执行通道之一：

| 通道 | 原理 | 适用场景 |
| ---- | ---- | ---- |
| ManagerAPIExecutor | HTTP 直连 MT5 Manager API | 无需 MT5 终端，服务器部署 |
| **MT5EAExecutor（本目录）** | EA 共享文件协议 | 任意 broker，本机 MT5 终端（macOS Wine / Windows） |
| MT5Executor | Windows 原生 Python API | 仅 Windows |

RelayBridge 是 v4 文件协议桥：EA 与 relay worker 通过终端 `MQL5/Files/`
目录下的四个共享文件通信。**不走网络、不需要 WebRequest 权限**，因此对
任何 broker 的终端都适用。

## 文件协议

| 文件 | 写入方 | 用途 |
| ---- | ---- | ---- |
| `relay_cmd.json` | relay | 待执行命令（原子写入：tmp → rename，EA 读取后删除） |
| `relay_result.json` | EA | 命令执行结果 |
| `relay_hb.json` | EA | 心跳 + 账户/持仓快照（每 `HeartbeatS` 秒） |
| `relay_evt.jsonl` | EA | 平仓事件追加流（来自 `OnTrade`） |

EA 每 `TimerMs`（默认 200ms）轮询一次命令文件；relay 侧以心跳文件新鲜度
（12 秒 TTL）判断 EA 是否在线。

### 命令的写入时机与生命周期

`relay_cmd.json` 不是定时写入，而是 **relay 每次需要 EA 执行操作时按需写入**
（见 `src/executor/mt5_ea.py`），触发入口有两类：

- **信号执行**（`execute_signal`）：Gateway 推来的喊单信号经风控管线放行后，
  翻译成命令写入（开多/开空 → `order_send`，平仓 → `order_close_all`，
  改止损止盈 → `order_modify`）
- **其他操作**（`_dispatch_cmd`）：挂单、撤单、查挂单、按 ticket 改 SL/TP、
  SL/TP 监控任务查平仓历史（`history_deals_get`）等

一次命令的完整生命周期：

```text
relay: 生成 cmd_id → 写 relay_cmd.json.tmp → rename 为 relay_cmd.json
EA:    每 200ms 轮询发现文件 → 读取内容 → 立即 FileDelete 删除
EA:    执行下单/查询 → 结果写入 relay_result.json
relay: 轮询到 result 且 cmd_id 匹配 → 唤醒等待方，返回结果
```

两个设计要点：

- **为什么 tmp → rename**：EA 是轮询读文件，直接写可能读到写了一半的
  JSON；先写临时文件再 rename 在文件系统层面是原子操作，EA 要么看不到
  文件、要么看到完整文件。
- **同一时刻只有一条命令**：relay 写入前持有命令锁，然后同步等待结果
  （超时 5 秒）。超时会主动删除 `relay_cmd.json`，避免 EA 之后捡起过期
  命令执行。因此该文件平时不存在，只在"命令发出 → EA 读走"的短暂窗口
  内出现。

### 支持的命令（`relay_cmd.json` 的 `action` 字段）

| action | 说明 |
| ---- | ---- |
| `order_send` | 市价开仓（symbol/type/volume/sl/tp/magic/comment/filling） |
| `order_close` | 按 ticket 平仓（可指定部分手数） |
| `order_close_all` | 按品种+方向批量平仓（direction: long/short/all） |
| `order_pending` | 挂单（limit/stop，含价格、SL/TP） |
| `order_cancel` | 撤销挂单 |
| `order_get_pending` | 查询挂单是否存在 |
| `order_modify` | 修改持仓 SL/TP |
| `history_deals_get` | 查询历史成交（时间戳区间） |

## 安装

1. 把两个文件复制到 MT5 的 `MQL5/Experts/` 目录：

   ```bash
   cp mql5/json_helper.mqh "MT5_PATH/MQL5/Experts/"
   cp mql5/RelayBridge.mq5 "MT5_PATH/MQL5/Experts/"
   ```

   macOS（Wine 版）的 `MT5_PATH`：
   `~/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/Program Files/MetaTrader 5`

   Windows：`%APPDATA%\MetaQuotes\Terminal\<实例ID>\MQL5\Experts\`

2. 打开 MetaEditor（MT5 内按 F4），打开 `RelayBridge.mq5`，编译（F7），
   确认 `0 errors`。

3. 把 EA 拖到交易品种的图表上（导航器 > Expert Advisors），确认工具栏
   **Algo Trading（算法交易）按钮为绿色**，并设置输入参数：

   | 参数 | 默认值 | 说明 |
   | ---- | ------ | ---- |
   | TimerMs | 200 | 命令轮询间隔（毫秒） |
   | HeartbeatS | 5 | 心跳写入间隔（秒） |
   | Magic | 234000 | EA 订单 magic number，必须与 `executor.mt5.magic` 一致 |

4. 在 relay worker 配置中设置 `executor.mt5.ea_bridge: true`。
   `ea_bridge_dir` 留空即自动探测（也可用 Config 页面的"自动检测"按钮）。

5. 启动 relay agent（`python main.py --config configs/config.worker.yaml`）。

## 验证

- MT5 的 Experts（智能交易）标签页显示 EA 已启动，图表右上角出现笑脸
- `MQL5/Files/` 下出现 `relay_hb.json`，且时间戳持续刷新
- relay 日志出现 `MT5 EA: connected (heartbeat fresh)`
- 通过管理后台 Chat 页面下一笔测试单，确认执行成功

## 其他文件

- `json_helper.mqh` — EA 使用的轻量 JSON 读写辅助函数
- `RelayBridge_verify.mq5` — 旧版 v3 HTTP 通道的验证 EA（WebRequest 连通性
  自检），当前 v4 文件协议不使用，仅留作排障参考
