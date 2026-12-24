#!/usr/bin/env bash
# 服务器一键部署脚本（无需 Docker），可重复执行
# 用法：在解压后的项目目录执行  bash deploy.sh
#      指定端口：PORT=9000 bash deploy.sh
set -e
cd "$(dirname "$0")"

PORT="${PORT:-8766}"

echo "==> 停止旧进程"
if [ -f server.pid ]; then
  OLD_PID="$(cat server.pid)"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    kill "$OLD_PID" 2>/dev/null || true
    for _ in $(seq 1 10); do
      kill -0 "$OLD_PID" 2>/dev/null || break
      sleep 1
    done
    kill -9 "$OLD_PID" 2>/dev/null || true
  fi
  rm -f server.pid
fi

echo "==> 检查 Python3"
python3 --version

if [ ! -x .venv/bin/python ]; then
  echo "==> 创建虚拟环境"
  python3 -m venv .venv
fi

echo "==> 安装依赖"
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

echo "==> 启动服务（0.0.0.0:${PORT}）"
nohup .venv/bin/python server.py --host 0.0.0.0 --port "${PORT}" < /dev/null > server.log 2>&1 &
echo $! > server.pid

echo "==> 健康检查"
OK=0
for _ in $(seq 1 15); do
  if curl -fsS -m 2 "http://127.0.0.1:${PORT}/health" > /dev/null 2>&1; then OK=1; break; fi
  sleep 1
done
if [ "$OK" != "1" ]; then
  echo "健康检查失败，最近日志：" >&2
  tail -n 40 server.log >&2 || true
  exit 1
fi
echo "健康检查通过：http://127.0.0.1:${PORT}/health"
echo "服务已启动，外网访问：http://<服务器公网IP>:${PORT}/"
echo "日志：server.log | 停止：kill \$(cat server.pid)"
