#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HTTP 服务：托管前端页面 + 去重接口。

接口：
  GET  /                     前端页面 index.html
  GET  /health               健康检查
  GET  /openapi.json         OpenAPI 3.0 接口文档（供 Apifox / Swagger 导入）
  GET  /docs                 Swagger UI 在线调试页面（/swagger、/swagger.html 同）
  POST /v1/images/dedup      缺陷图片去重 + Best-Shot + 错误类型收敛
  POST /v1/images/filter-urls 按图片 URL 列表过滤，返回保留/剔除地址清单

入参（multipart 或 JSON）：
  images        多张图片（multipart 字段可重复；JSON 里每项 data_base64/path）
  det_json      可选，检测框/里程/类别 JSON 对象
  max_delta_m   里程链最大里程差（米），默认 1.2
  max_appear    外观距离阈值，默认 0.30
  dedup_mad     像素重复帧阈值，默认 0.6
  use_osd_mileage  是否从 OSD 识别里程，默认 true
  no_filter     不过滤图片开关，默认 false；为 true 时跳过识别与去重，每张图原样直接输出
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
import urllib.request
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

def _as_bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(v)


def _parse_params(src: dict) -> dict:
    """从 multipart fields 或 JSON payload 中解析去重参数。"""
    params: dict = {}
    for k in ("max_delta_m", "max_appear", "dedup_mad"):
        if k in src:
            params[k] = float(src[k])
    if "use_osd_mileage" in src:
        params["use_osd_mileage"] = _as_bool(src["use_osd_mileage"])
    if "no_filter" in src:
        params["no_filter"] = _as_bool(src["no_filter"])
    if src.get("det_json"):
        det = src["det_json"]
        params["det_json"] = json.loads(det) if isinstance(det, str) else det
    return params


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
            no_filter=params.get("no_filter", False),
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
# 按图片 URL 过滤（只返回保留/剔除地址清单，不回传图片字节）
# ---------------------------------------------------------------------------

URL_TIMEOUT = 30          # 单张下载超时（秒）
URL_RETRIES = 1           # 网络类失败重试次数
URL_MAX_BYTES = 30 * 1024 * 1024  # 单张最大 30MB


def normalize_image_url(url: str) -> str:
    """把 GitHub / Gitee 的 blob 网页链接转成 raw 图片直链。"""
    p = urllib.parse.urlparse(url)
    host = p.netloc.lower()
    parts = p.path.strip("/").split("/")
    # github.com/<owner>/<repo>/blob/<branch>/<path...> -> raw.githubusercontent.com/<owner>/<repo>/<branch>/<path...>
    if host == "github.com" and len(parts) >= 5 and parts[2] == "blob":
        return urllib.parse.urlunparse(p._replace(
            netloc="raw.githubusercontent.com",
            path="/".join([parts[0], parts[1]] + parts[3:]),
        ))
    # gitee.com/<owner>/<repo>/blob/<branch>/<path...> -> gitee.com/<owner>/<repo>/raw/<branch>/<path...>
    if host == "gitee.com" and len(parts) >= 5 and parts[2] == "blob":
        return urllib.parse.urlunparse(p._replace(
            path="/".join(parts[:2] + ["raw"] + parts[3:]),
        ))
    return url


def download_url(url: str) -> bytes:
    """下载 http(s) 图片，校验 scheme、类型与大小。"""
    url = normalize_image_url(url)
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError("仅支持 http(s) 图片地址")
    req = urllib.request.Request(url, headers={"User-Agent": "bestshot-filter/1.0"})
    last_err = None
    for attempt in range(URL_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=URL_TIMEOUT) as resp:
                ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ct and not (ct.startswith("image/") or ct == "application/octet-stream"):
                    raise ValueError(f"返回的是 {ct} 而非图片，请提供图片直链（GitHub / Gitee 请用 raw 链接）")
                data = resp.read(URL_MAX_BYTES + 1)
            if len(data) > URL_MAX_BYTES:
                raise ValueError(f"图片超过 {URL_MAX_BYTES // (1024 * 1024)}MB 限制")
            return data
        except ValueError:
            raise  # 校验类错误不重试
        except Exception as e:
            last_err = e
    raise last_err


def run_filter_urls_request(urls: list, params: dict) -> dict:
    """下载 URL 图片并按现有规则过滤，把结果映射回原始 URL。
    copy_images=False 以避免 base64 编码开销；返回 kept / dropped 地址清单。
    """
    with tempfile.TemporaryDirectory(prefix="bestshot_url_") as tmp:
        in_dir = os.path.join(tmp, "in")
        os.makedirs(in_dir, exist_ok=True)
        name_to_url: dict = {}
        download_errors: list = []
        used = set()

        for idx, url in enumerate(urls, 1):
            url = str(url).strip()
            # 用 URL 路径末段做文件名，重复时加序号，保证唯一
            tail = os.path.basename(urllib.parse.urlparse(url).path) or f"image_{idx}.jpg"
            tail = re.sub(r"[^\w.\-]", "_", tail)
            stem, ext = os.path.splitext(tail)
            if ext.lower() not in bestshot.IMG_EXTS:
                ext = ".jpg"
            name = f"{stem}{ext}"
            k = 1
            while name in used:
                name = f"{stem}_{k}{ext}"
                k += 1
            used.add(name)
            try:
                raw = download_url(url)
            except Exception as e:
                download_errors.append({"url": url, "name": name, "reason": f"download_error({e})"})
                continue
            with open(os.path.join(in_dir, name), "wb") as fh:
                fh.write(raw)
            name_to_url[name] = url

        # det_json 支持以 URL 为键：映射成该 URL 对应的本地文件名
        det_obj = params.get("det_json")
        if det_obj:
            mapped = dict(det_obj)
            url_to_name = {u: n for n, u in name_to_url.items()}
            for k, v in det_obj.items():
                if k in url_to_name:
                    mapped[url_to_name[k]] = v
            det_obj = mapped

        res = bestshot.run_pipeline(
            input_dir=in_dir,
            out_dir=os.path.join(tmp, "out"),
            det_json_obj=det_obj,
            max_delta_m=params.get("max_delta_m", 1.2),
            max_appear=params.get("max_appear", 0.30),
            dedup_mad=params.get("dedup_mad", 0.6),
            copy_images=False,
            use_osd_mileage=params.get("use_osd_mileage", True),
            no_filter=params.get("no_filter", False),
        )

        kept = []
        for d in res.get("defects", []):
            bs = d.get("best_shot", {})
            name = bs.get("name", "")
            kept.append({
                "url": name_to_url.get(name, ""),
                "name": name,
                "defect_id": d.get("defect_id"),
                "final_type": d.get("final_type"),
                "distance_m": bs.get("distance_m"),
                "coarse_score": bs.get("coarse_score"),
                "card_score": bs.get("card_score"),
                "frame_count": d.get("frame_count"),
            })
        kept_url = {k["name"]: k["url"] for k in kept}
        dropped = [
            {"url": name_to_url.get(row["name"], ""), "name": row["name"],
             "reason": row["reason"], "kept_url": kept_url.get(row.get("kept_ref", ""), "")}
            for row in res.get("dropped", [])
        ]
        for e in download_errors:
            dropped.append({"url": e["url"], "name": e["name"],
                            "reason": e["reason"], "kept_url": ""})

        summary = dict(res.get("summary", {}))
        summary["input_urls"] = len(urls)
        summary["download_errors"] = len(download_errors)
        summary["kept"] = len(kept)
        summary["dropped"] = len(dropped)
        return {"summary": summary, "kept": kept, "dropped": dropped}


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
                self._send_json(200, {"code": 0, "data": {
                    "status": "api-only",
                    "endpoints": ["/health", "/docs", "/openapi.json", "/v1/images/dedup", "/v1/images/filter-urls"],
                    "docs": "/docs",
                }})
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
        if path in ("/docs", "/swagger", "/swagger.html"):
            p = os.path.join(BASE_DIR, "swagger.html")
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    self._send_bytes(200, "text/html; charset=utf-8", fh.read())
                return
        if path.startswith("/swagger-ui/"):
            fname = os.path.basename(path)
            p = os.path.join(BASE_DIR, "swagger-ui", fname)
            if os.path.isfile(p):
                ct = {".js": "application/javascript; charset=utf-8",
                      ".css": "text/css; charset=utf-8"}.get(os.path.splitext(fname)[1],
                                                            "application/octet-stream")
                with open(p, "rb") as fh:
                    self._send_bytes(200, ct, fh.read())
                return
        if path == "/openapi.json":
            p = os.path.join(BASE_DIR, "openapi.json")
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    self._send_bytes(200, "application/json; charset=utf-8", fh.read())
                return
        self._send_json(404, {"code": 404, "message": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path not in ("/v1/images/dedup", "/v1/images/filter-urls"):
            self._send_json(404, {"code": 404, "message": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            ct = self.headers.get("Content-Type", "")
            image_items, params, urls = [], {}, []
            fmt = "json"

            if "multipart/form-data" in ct:
                fields, files = parse_multipart(ct, body)
                for f in files:
                    if f["field"] == "images":
                        image_items.append({"name": f["name"], "data": f["data"]})
                params = _parse_params(fields)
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
                params = _parse_params(payload)
                fmt = payload.get("format", "json")
                raw_urls = payload.get("urls") or []
                urls = [str(u) for u in raw_urls if isinstance(u, (str, int))]

            if path == "/v1/images/filter-urls":
                if not urls:
                    self._send_json(400, {"code": 400, "message": "urls 不能为空"})
                    return
                data = run_filter_urls_request(urls, params)
                self._send_json(200, {"code": 0, "data": data})
                return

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
