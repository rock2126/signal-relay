#!/usr/bin/env bash
# 从 relay 主源码同步纯 Python 解析层到 Workers 项目（保持 import 路径不变）
set -euo pipefail
cd "$(dirname "$0")"
SRC=../src
DST=src/vendor
cp "$SRC/analyzer/__init__.py" "$SRC/analyzer/base.py" "$SRC/analyzer/llm_client.py" \
   "$SRC/analyzer/rule_parser.py" "$SRC/analyzer/signal_parser.py" "$DST/analyzer/"
cp "$SRC/collector/base.py" "$DST/collector/"
cp "$SRC/utils/http_client.py" "$DST/utils/"
touch "$DST/__init__.py" "$DST/collector/__init__.py" "$DST/utils/__init__.py"
echo "vendor synced from $SRC"
