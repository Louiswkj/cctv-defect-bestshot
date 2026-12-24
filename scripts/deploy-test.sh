#!/usr/bin/env bash
# 一键部署到测试环境。额外参数会透传给 deploy-remote.sh（如 --skip-pack）。
exec bash "$(cd "$(dirname "$0")" && pwd)/deploy-remote.sh" --target test "$@"
