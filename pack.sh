#!/usr/bin/env bash
# 仅打包接口服务所需文件（不含前端页面、测试与截图）
# 用法：bash pack.sh  → 生成 ../cctv-defect-bestshot.tar.gz
set -e
cd "$(dirname "$0")"
ROOT="$(cd .. && pwd)"
OUT="${ROOT}/cctv-defect-bestshot.tar.gz"

# COPYFILE_DISABLE + --no-xattrs 避免 macOS 写入 com.apple.provenance 等扩展属性，
# 否则 Linux 解压会报 "忽略未知的扩展头关键字" 警告
export COPYFILE_DISABLE=1
tar --no-xattrs -czf "$OUT" -C "$ROOT" \
  image-defect-r/server.py \
  image-defect-r/bestshot.py \
  image-defect-r/requirements.txt \
  image-defect-r/start.sh \
  image-defect-r/deploy.sh \
  image-defect-r/openapi.json \
  image-defect-r/swagger.html \
  image-defect-r/swagger-ui \
  image-defect-r/API.md \
  image-defect-r/README.md

echo "已打包（仅接口）：$OUT ($(du -h "$OUT" | cut -f1))"
echo "上传：scp $OUT root@<服务器IP>:/opt/"
