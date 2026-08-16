#!/bin/bash
# 阿里云 ECS 定时启动脚本
# 交易时段：北京时间 12:00, 16:00, 20:00

# 配置
INSTANCE_ID="i-xxxxxx"  # 替换为你的 ECS 实例 ID
REGION="cn-hongkong"    # 替换为你的区域

# 阿里云 CLI 命令启动实例
aliyun ecs StartInstance --InstanceId $INSTANCE_ID --RegionId $REGION

echo "ECS instance $INSTANCE_ID started at $(date)"