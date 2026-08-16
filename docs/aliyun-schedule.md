# 阿里云 ECS 定时启停方案

## 目标

只在交易时段启动 Windows 服务器，节约成本：

| 时段 | 启动时间 | 停止时间 | 运行时长 |
|------|----------|----------|----------|
| 12:00 | 11:55 | 13:05 | ~1.5h |
| 16:00 | 15:55 | 17:05 | ~1.5h |
| 20:00 | 19:55 | 21:05 | ~1.5h |

**每日总运行时间：约 4.5 小时**

---

## 方案一：阿里云定时任务（推荐）

阿里云 ECS 支持定时启停功能，无需额外服务器。

### 步骤

1. **安装阿里云 CLI**

```bash
# macOS/Linux
brew install aliyun-cli

# 或下载
# https://github.com/aliyun/aliyun-cli
```

2. **配置 CLI**

```bash
aliyun configure
# 输入 AccessKey ID 和 Secret
```

3. **获取实例 ID**

```bash
aliyun ecs DescribeInstances --RegionId cn-hongkong
```

4. **创建定时任务**

使用阿里云控制台或 API 创建：

**方式 A：控制台操作**

1. 登录阿里云控制台 → ECS → 实例详情
2. 选择 "定时任务" → "创建定时任务"
3. 设置以下 6 个任务：

| 任务名 | 操作 | 时间 (Cron) |
|--------|------|-------------|
| start-12 | 启动 | `0 55 11 * * *` (UTC 03:55 = 北京 11:55) |
| stop-12 | 停止 | `0 5 13 * * *` (UTC 05:05 = 北京 13:05) |
| start-16 | 启动 | `0 55 15 * * *` (UTC 07:55 = 北京 15:55) |
| stop-16 | 停止 | `0 5 17 * * *` (UTC 09:05 = 北京 17:05) |
| start-20 | 启动 | `0 55 19 * * *` (UTC 11:55 = 北京 19:55) |
| stop-20 | 停止 | `0 5 21 * * *` (UTC 13:05 = 北京 21:05) |

**注意**：Cron 使用 UTC 时间，北京时间 = UTC + 8

**方式 B：使用 OpenAPI**

```bash
# 创建启动任务（12点时段）
aliyun ecs CreateAutoStartStopPolicy \
  --RegionId cn-hongkong \
  --InstanceId i-xxxxxx \
  --TimePoints '[{"StartTime":"03:55:00Z","StopTime":"05:05:00Z","RepeatType":"Daily"}]'

# 创建启动任务（16点时段）
aliyun ecs CreateAutoStartStopPolicy \
  --RegionId cn-hongkong \
  --InstanceId i-xxxxxx \
  --TimePoints '[{"StartTime":"07:55:00Z","StopTime":"09:05:00Z","RepeatType":"Daily"}]'

# 创建启动任务（20点时段）
aliyun ecs CreateAutoStartStopPolicy \
  --RegionId cn-hongkong \
  --InstanceId i-xxxxxx \
  --TimePoints '[{"StartTime":"11:55:00Z","StopTime":"13:05:00Z","RepeatType":"Daily"}]'
```

---

## 方案二：外部触发（备用）

如果你有另一台常驻服务器或本地机器，可以用脚本触发。

### Cron 配置（外部机器）

```bash
# 编辑 crontab
crontab -e

# 添加任务（北京时间）
# 注意：外部机器需要设置正确时区

# 启动服务器
55 11 * * * /path/to/aliyun_start.sh
5  13 * * * /path/to/aliyun_stop.sh
55 15 * * * /path/to/aliyun_start.sh
5  17 * * * /path/to/aliyun_stop.sh
55 19 * * * /path/to/aliyun_start.sh
5  21 * * * /path/to/aliyun_stop.sh
```

---

## 方案三：阿里云函数计算（最省钱）

使用函数计算定时触发，无需常驻服务器。

### 创建函数

```python
# index.py
import json
from aliyunsdkcore.client import AcsClient
from aliyunsdkecs.request.v20140526.StartInstanceRequest import StartInstanceRequest
from aliyunsdkecs.request.v20140526.StopInstanceRequest import StopInstanceRequest

def handler(event, context):
    client = AcsClient(
        '<AccessKeyId>',
        '<AccessKeySecret>',
        'cn-hongkong'
    )

    body = json.loads(event)
    action = body.get('action')
    instance_id = body.get('instance_id', 'i-xxxxxx')

    if action == 'start':
        request = StartInstanceRequest()
        request.set_InstanceId(instance_id)
        client.do_action_with_exception(request)
        return {'status': 'started'}

    elif action == 'stop':
        request = StopInstanceRequest()
        request.set_InstanceId(instance_id)
        request.set_StoppedMode('KeepCharging')
        client.do_action_with_exception(request)
        return {'status': 'stopped'}
```

### 配置定时触发器

| 触发器名 | Cron 表达式 | Payload |
|----------|-------------|---------|
| start-12 | `0 55 3 * * *` | `{"action":"start"}` |
| stop-12 | `0 5 5 * * *` | `{"action":"stop"}` |
| start-16 | `0 55 7 * * *` | `{"action":"start"}` |
| stop-16 | `0 5 9 * * *` | `{"action":"stop"}` |
| start-20 | `0 55 11 * * *` | `{"action":"start"}` |
| stop-20 | `0 5 13 * * *` | `{"action":"stop"}` |

---

## Windows 服务器启动后自动运行 Relay

服务器启动后，Relay 自动运行：

### 方式：Windows 任务计划（系统启动触发）

```powershell
schtasks /create /tn "Relay" /tr "C:\relay\scripts\start_background.bat" /sc onstart /ru SYSTEM
```

这样每次服务器启动，Relay 自动运行。

---

## 成本估算

假设 ECS 配置：2核4G，约 ¥0.5/小时

| 方案 | 每日运行 | 每日成本 | 每月成本 |
|------|----------|----------|----------|
| 全天运行 | 24h | ¥12 | ¥360 |
| 定时启停 | 4.5h | ¥2.25 | ¥67.5 |

**节约约 81% 成本**

---

## 监控验证

```bash
# 查看实例状态
aliyun ecs DescribeInstanceStatus --RegionId cn-hongkong --InstanceId i-xxxxxx

# 查看定时任务
aliyun ecs DescribeAutoStartStopPolicies --RegionId cn-hongkong
```