#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HTTP 服务：托管前端页面 + 去重接口。

接口：
  GET  /                 前端页面 index.html
  GET  /health           健康检查
  POST /v1/images/dedup  缺陷图片去重 + Best-Shot + 错误类型收敛

入参（multipart 或 JSON）：
  images        多张图片（multipart 字段可重复；JSON 里每项 data_base64/path）
  det_json      可选，检测框/里程/类别 JSON 对象
  max_delta_m   里程链最大里程差（米），默认 1.2
  max_appear    外观距离阈值，默认 0.30
  dedup_mad     像素重复帧阈值，默认 0.6
  format        json（默认）/ zip

统一响应：{"code": 0, "data": ...}；出错 code 为状态码并附 message。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bestshot

HOST = os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
PORT = int(os.environ.get("PORT", "8766"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# multipart 解析（标准库手写）
# ---------------------------------------------------------------------------

def parse_multipart(content_type: str, body: bytes):
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", content_type)
    if not m:
        raise ValueError("multipart boundary 缺失")
    boundary = (m.group(1) or m.group(2)).strip().encode()
    delim = b"--" + boundary
    parts = body.split(delim)
    fields, files = {}, []
    for part in parts:
        if not part or part in (b"--", b"--\r\n"):
            continue
        part = part.lstrip(b"\r\n")
        if part.startswith(b"--"):
            break
        head_sep = part.find(b"\r\n\r\n")
        if head_sep < 0:
            continue
        head = part[:head_sep].decode("utf-8", "ignore")
        data = part[head_sep + 4:]
        if data.endswith(b"\r\n"):
            data = data[:-2]
        name_m = re.search(r'name="([^"]+)"', head)
        if not name_m:
            continue
        name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', head)
        if file_m:
            files.append({"field": name, "name": file_m.group(1) or "image.jpg", "data": data})
        else:
            fields[name] = data.decode("utf-8", "ignore")
    return fields, files


def guess_ct(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".webp": "image/webp"}.get(ext, "application/octet-stream")


def decode_b64(s: str):
    if "," in s and s.strip().lower().startswith("data:"):
        s = s.split(",", 1)[1]
    return base64.b64decode(s)


# ---------------------------------------------------------------------------
# 去重请求
# ---------------------------------------------------------------------------

def run_dedup_request(image_items: list, params: dict) -> dict:
    """image_items: [{"name":..., "data": bytes}]；params: 已经解析好的参数。"""
    with tempfile.TemporaryDirectory(prefix="bestshot_") as tmp:
        in_dir = os.path.join(tmp, "in")
        os.makedirs(in_dir, exist_ok=True)
        used = set()
        for it in image_items:
            name = os.path.basename(it["name"] or "image.jpg")
            if name in used:
                stem, ext = os.path.splitext(name)
                k = 1
                while f"{stem}_{k}{ext}" in used:
                    k += 1
                name = f"{stem}_{k}{ext}"
            used.add(name)
            with open(os.path.join(in_dir, name), "wb") as fh:
                fh.write(it["data"])

        res = bestshot.run_pipeline(
            input_dir=in_dir,
            out_dir=os.path.join(tmp, "out"),
            det_json_obj=params.get("det_json"),
            max_delta_m=params.get("max_delta_m", 1.2),
            max_appear=params.get("max_appear", 0.30),
            dedup_mad=params.get("dedup_mad", 0.6),
            copy_images=True,
            use_osd_mileage=params.get("use_osd_mileage", True),
        )
        return res


def dedup_zip(data: dict) -> bytes:
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for im in data.get("images", []):
            zf.writestr(im["name"], base64.b64decode(im["data_base64"]))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, ct: str, body: bytes, filename: str = ""):
        self.send_response(status)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition",
                             f'attachment; filename*=UTF-8\'\'{urllib.parse.quote(filename)}')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            p = os.path.join(BASE_DIR, "index.html")
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    self._send_bytes(200, "text/html; charset=utf-8", fh.read())
            else:
                self._send_json(404, {"code": 404, "message": "index.html 不存在"})
            return
        # 静态 html（如 demo.html 演示页）
        if path.startswith("/") and path.endswith(".html"):
            p = os.path.join(BASE_DIR, os.path.basename(path))
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    self._send_bytes(200, "text/html; charset=utf-8", fh.read())
                return
        if path == "/health":
            self._send_json(200, {"code": 0, "data": {"status": "ok"}})
            return
        self._send_json(404, {"code": 404, "message": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path != "/v1/images/dedup":
            self._send_json(404, {"code": 404, "message": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            ct = self.headers.get("Content-Type", "")
            image_items, params = [], {}

            if "multipart/form-data" in ct:
                fields, files = parse_multipart(ct, body)
                for f in files:
                    if f["field"] == "images":
                        image_items.append({"name": f["name"], "data": f["data"]})
                for k in ("max_delta_m", "max_appear", "dedup_mad"):
                    if k in fields:
                        params[k] = float(fields[k])
                if "use_osd_mileage" in fields:
                    params["use_osd_mileage"] = str(fields["use_osd_mileage"]).lower() not in ("0", "false", "no")
                if fields.get("det_json"):
                    params["det_json"] = json.loads(fields["det_json"])
                fmt = fields.get("format", "json")
            else:
                payload = json.loads(body.decode("utf-8") or "{}")
                for item in payload.get("images", []):
                    if item.get("data_base64"):
                        image_items.append({"name": item.get("name", "image.jpg"),
                                            "data": decode_b64(item["data_base64"])})
                    elif item.get("path") and os.path.exists(item["path"]):
                        with open(item["path"], "rb") as fh:
                            image_items.append({"name": os.path.basename(item["path"]),
                                                "data": fh.read()})
                for k in ("max_delta_m", "max_appear", "dedup_mad"):
                    if k in payload:
                        params[k] = float(payload[k])
                if "use_osd_mileage" in payload:
                    params["use_osd_mileage"] = bool(payload["use_osd_mileage"])
                if payload.get("det_json"):
                    det = payload["det_json"]
                    params["det_json"] = json.loads(det) if isinstance(det, str) else det
                fmt = payload.get("format", "json")

            if not image_items:
                self._send_json(400, {"code": 400, "message": "images 不能为空"})
                return

            data = run_dedup_request(image_items, params)
            if fmt == "zip":
                self._send_bytes(200, "application/zip", dedup_zip(data), "best_shots.zip")
            else:
                self._send_json(200, {"code": 0, "data": data})
        except Exception as e:
            self._send_json(500, {"code": 500, "message": str(e)})

    def log_message(self, fmt, *args):
        pass


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=HOST, help="监听地址，默认 127.0.0.1；对外提供服务用 0.0.0.0")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"服务已启动: http://{args.host}:{args.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
