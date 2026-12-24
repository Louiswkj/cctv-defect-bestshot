#!/usr/bin/env bash
# 本地一键部署（macOS / Linux），流程参考 xuyi-gis/scripts/deploy.ps1：
#   打包 → 上传安装包与远程脚本 → 远程执行 deploy.sh（建虚拟环境、装依赖、重启、健康检查）
#
# 用法：
#   bash scripts/deploy-test.sh                 # 测试环境
#   bash scripts/deploy-prod.sh                 # 生产环境
#   bash scripts/deploy-remote.sh --target prod --host 1.2.3.4 --user deploy
#   bash scripts/deploy-remote.sh --skip-pack   # 复用上次打好的包
#   bash scripts/deploy-remote.sh --sudo        # 远程目录属 root 时用 sudo 部署
#
# 配置优先级：命令行参数 > deploy/ssh/deploy.local.env > 内置默认值
# 登录方式：SSH 密钥 / ssh-agent 优先；密码登录需 sshpass 或系统 expect（macOS 自带）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
WORK_DIR="$(cd "$PROJECT_DIR/.." && pwd)"
TARBALL="$WORK_DIR/cctv-defect-bestshot.tar.gz"
TARBALL_NAME="$(basename "$TARBALL")"
CONF_FILE="$PROJECT_DIR/deploy/ssh/deploy.local.env"
REMOTE_SCRIPT="/tmp/image-defect-deploy.sh"

TARGET="test"
SKIP_PACK=0
SSH_HOST=""
SSH_USER=""
SSH_PORT=""
SSH_PASSWORD=""
REMOTE_DIR=""
SERVICE_PORT=""
USE_SUDO=0

usage() {
  sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
}
while [ $# -gt 0 ]; do
  case "$1" in
    -t|--target)      TARGET="${2:?--target 需要 test 或 prod}"; shift 2 ;;
    --host)           SSH_HOST="${2:?--host 需要服务器地址}"; shift 2 ;;
    --user)           SSH_USER="${2:?--user 需要登录用户}"; shift 2 ;;
    --ssh-port)       SSH_PORT="${2:?--ssh-port 需要端口}"; shift 2 ;;
    --password)       SSH_PASSWORD="${2:?--password 需要密码}"; shift 2 ;;
    --remote-dir)     REMOTE_DIR="${2:?--remote-dir 需要远程目录}"; shift 2 ;;
    --service-port)   SERVICE_PORT="${2:?--service-port 需要服务端口}"; shift 2 ;;
    --sudo)           USE_SUDO=1; shift ;;
    --skip-pack)      SKIP_PACK=1; shift ;;
    -h|--help)        usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 1 ;;
  esac
done

case "$TARGET" in
  test|prod) ;;
  *) echo "TARGET 只能是 test 或 prod，当前：$TARGET" >&2; exit 1 ;;
esac

# ---------- 读取本地配置 ----------
TEST_SSH_HOST=""; TEST_SSH_USER=""; TEST_SSH_PORT=""; TEST_SSH_PASSWORD=""
TEST_REMOTE_DIR=""; TEST_SERVICE_PORT=""; TEST_SUDO=""
PROD_SSH_HOST=""; PROD_SSH_USER=""; PROD_SSH_PORT=""; PROD_SSH_PASSWORD=""
PROD_REMOTE_DIR=""; PROD_SERVICE_PORT=""; PROD_SUDO=""
if [ ! -f "$CONF_FILE" ] && [ -f "$SCRIPT_DIR/deploy.local.env" ]; then
  CONF_FILE="$SCRIPT_DIR/deploy.local.env"
fi
# shellcheck disable=SC1090
if [ -f "$CONF_FILE" ]; then
  . "$CONF_FILE"
fi

conf() {
  local name="$1" prefix key
  prefix="$(printf '%s' "$TARGET" | tr '[:lower:]' '[:upper:]')"
  key="${prefix}_$name"
  printf '%s' "${!key:-}"
}

[ -n "$SSH_HOST" ]     || SSH_HOST="$(conf SSH_HOST)"
[ -n "$SSH_USER" ]     || SSH_USER="$(conf SSH_USER)"
[ -n "$SSH_PORT" ]     || SSH_PORT="$(conf SSH_PORT)"
[ -n "$SSH_PASSWORD" ] || SSH_PASSWORD="$(conf SSH_PASSWORD)"
[ -n "$REMOTE_DIR" ]   || REMOTE_DIR="$(conf REMOTE_DIR)"
[ -n "$SERVICE_PORT" ] || SERVICE_PORT="$(conf SERVICE_PORT)"
if [ "$USE_SUDO" = "0" ] && [ "$(conf SUDO)" = "1" ]; then
  USE_SUDO=1
fi

SSH_PORT="${SSH_PORT:-22}"
REMOTE_DIR="${REMOTE_DIR:-/opt/image-defect-r}"
SERVICE_PORT="${SERVICE_PORT:-8766}"

if [ -z "$SSH_HOST" ] || [ -z "$SSH_USER" ]; then
  echo "缺少服务器地址或登录用户：请填写 ${CONF_FILE}（参考同目录 deploy.local.env.example），或传 --host / --user" >&2
  exit 1
fi
case "$SERVICE_PORT" in
  ''|*[!0-9]*) echo "服务端口必须是数字：$SERVICE_PORT" >&2; exit 1 ;;
esac
if [ "$(basename "$REMOTE_DIR")" != "image-defect-r" ]; then
  echo "远程目录必须以 image-defect-r 结尾（安装包内目录名固定）：$REMOTE_DIR" >&2
  exit 1
fi

# ---------- 组装 ssh / scp 命令 ----------
SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -o ServerAliveInterval=30)
# sudo 需要 tty 才能弹出提示符并由 expect 应答；-tt 只给 ssh 用（scp 的 -t 是内部参数）
SSH_TTY=()
if [ "$USE_SUDO" = "1" ]; then
  if [ -z "$SSH_PASSWORD" ]; then
    echo "启用 sudo 时需要 SSH 密码（用于 sudo -S 鉴权），请在配置里填 *_SSH_PASSWORD" >&2
    exit 1
  fi
  SSH_TTY=(-tt)
fi
if [ -z "$SSH_PASSWORD" ]; then
  SSH=(ssh "${SSH_OPTS[@]}" "${SSH_TTY[@]}" -p "$SSH_PORT")
  SCP=(scp -P "$SSH_PORT" "${SSH_OPTS[@]}")
elif command -v sshpass > /dev/null 2>&1; then
  export SSHPASS="$SSH_PASSWORD"
  SSH=(sshpass -e ssh "${SSH_OPTS[@]}" "${SSH_TTY[@]}" -p "$SSH_PORT")
  SCP=(sshpass -e scp -P "$SSH_PORT" "${SSH_OPTS[@]}")
elif [ -x "$SCRIPT_DIR/ssh-pass.exp" ] && command -v expect > /dev/null 2>&1; then
  export SSH_PASS="$SSH_PASSWORD"
  SSH=("$SCRIPT_DIR/ssh-pass.exp" ssh "${SSH_OPTS[@]}" "${SSH_TTY[@]}" -p "$SSH_PORT")
  SCP=("$SCRIPT_DIR/ssh-pass.exp" scp -P "$SSH_PORT" "${SSH_OPTS[@]}")
else
  echo "需要密码登录，但本机既没有 sshpass 也没有 expect：请安装其一，或改用 SSH 密钥" >&2
  exit 1
fi
DEST="$SSH_USER@$SSH_HOST"

echo "==> 目标：$TARGET  $DEST:$SSH_PORT  远程目录 $REMOTE_DIR  服务端口 $SERVICE_PORT"

# ---------- 1. 打包 ----------
if [ "$SKIP_PACK" = "1" ]; then
  echo "==> [1/4] 跳过打包，复用 $TARBALL"
else
  echo "==> [1/4] 打包"
  bash "$PROJECT_DIR/pack.sh"
fi
if [ ! -f "$TARBALL" ]; then
  echo "安装包不存在：$TARBALL" >&2
  exit 1
fi

# ---------- 2. 上传安装包与远程脚本 ----------
echo "==> [2/4] 上传安装包"
"${SCP[@]}" "$TARBALL" "$DEST:/tmp/$TARBALL_NAME"

TMP_LOCAL="$(mktemp -t image-defect-deploy)"
trap 'rm -f "$TMP_LOCAL"' EXIT
cat > "$TMP_LOCAL" <<EOF
set -euo pipefail
REMOTE_DIR=$(printf '%q' "$REMOTE_DIR")
SERVICE_PORT=$(printf '%q' "$SERVICE_PORT")
TARBALL=/tmp/$(printf '%q' "$TARBALL_NAME")
USE_SUDO=$(printf '%q' "$USE_SUDO")
if [ "\$USE_SUDO" = "1" ]; then
  # 先用 SSH 密码通过 sudo 校验（提示符固定为 SUDO:，由本地 expect 应答），之后复用 sudo 时间戳
  sudo -S -p 'SUDO:' -v
  run_root() { sudo -n "\$@"; }
else
  run_root() { "\$@"; }
fi
run_root mkdir -p "\$(dirname "\$REMOTE_DIR")"
run_root tar -xzf "\$TARBALL" -C "\$(dirname "\$REMOTE_DIR")"
cd "\$REMOTE_DIR"
run_root env PORT="\$SERVICE_PORT" bash deploy.sh
EOF
echo "==> [3/4] 上传部署脚本"
"${SCP[@]}" "$TMP_LOCAL" "$DEST:$REMOTE_SCRIPT"

# ---------- 3. 远程部署 ----------
echo "==> [4/4] 远程部署（装依赖 + 重启 + 健康检查）"
"${SSH[@]}" "$DEST" "bash $REMOTE_SCRIPT; rc=\$?; rm -f $REMOTE_SCRIPT; exit \$rc"

echo ""
echo "部署完成：http://$SSH_HOST:$SERVICE_PORT/"
echo "日志：$REMOTE_DIR/server.log"
