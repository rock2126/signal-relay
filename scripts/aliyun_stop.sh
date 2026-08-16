#!/bin/bash
# 阿里云 ECS 定时停止脚本
# 交易时段结束后停止服务器

# 配置
INSTANCE_ID="i-xxxxxx"  # 替换为你的 ECS 实例 ID
REGION="cn-hongkong"    # 替换为你的区域

# 阿里云 CLI 命令停止实例
aliyun ecs StopInstance --InstanceId $INSTANCE_ID --RegionId $REGION --StoppedMode KeepCharging

echo "ECS instance $INSTANCE_ID stopped at $(date)"