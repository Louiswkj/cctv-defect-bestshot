#!/usr/bin/env bash
# 宝塔 / 通用 Linux 启动脚本
# 用法：bash start.sh          （默认监听 0.0.0.0:8766）
#       PORT=9000 bash start.sh
set -e
cd "$(dirname "$0")"
PY="./.venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi
exec "$PY" server.py --host "${HOST:-0.0.0.0}" --port "${PORT:-8766}"
