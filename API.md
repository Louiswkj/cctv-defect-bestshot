# 接口文档 · Best-Shot 去重服务

基于 `server.py` 的 HTTP 服务，托管前端页面并对外提供图片去重接口。默认地址 `http://127.0.0.1:8766`，无鉴权。

> **Swagger UI 在线调试**：服务启动后浏览器打开 `http://127.0.0.1:8766/docs`（`/swagger` 同），可展开接口点「Try it out」直接调试；静态资源已内置，无需外网。请求目标自动使用当前访问主机，部署到服务器后从任意机器访问都正确。
>
> **快速导入 Apifox / Postman**：项目根目录的 `openapi.json` 是 OpenAPI 3.0 规范，Apifox 里选「导入数据 → OpenAPI/Swagger → 粘贴 URL」填 `http://127.0.0.1:8766/openapi.json`（或上传 `openapi.json` 文件），即可一键生成全部接口、参数与示例。

## 端点一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` 或 `/index.html` | 前端上传与结果展示页面 |
| GET | `/demo.html` | 演示页（内嵌一组真实结果渲染效果） |
| GET | `/health` | 健康检查，返回 `{"code": 0, "data": {"status": "ok"}}` |
| GET | `/openapi.json` | OpenAPI 3.0 接口文档，供 Apifox / Postman 一键导入 |
| POST | `/v1/images/dedup` | 图片去重 + Best-Shot 择优 + 错误类型收敛 |
| POST | `/v1/images/filter-urls` | 按图片 URL 列表过滤，只返回保留/剔除地址清单 |

---

## POST /v1/images/dedup

支持两种请求体：`multipart/form-data`（推荐，适合直接传图片文件）和 `application/json`（适合图片已是 base64 或服务端本地路径的场景）。

### 请求参数

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `images` | 文件 / 数组 | 必填 | multipart 下字段名 `images` 可重复上传；JSON 下为数组，每项含 `data_base64`（图片 base64，可带 `data:image/...;base64,` 前缀）或 `path`（服务端已存在的文件路径），可选 `name` |
| `det_json` | 字符串 / 对象 | 无 | 检测信息 JSON，以文件名或像素 MD5 为键，见下文「det_json 结构」 |
| `max_delta_m` | float | `1.2` | 里程链最大里程差（米），相邻帧超过此值不并链 |
| `max_appear` | float | `0.30` | 外观距离阈值（0~1，越小越严格），超过此值不并链 |
| `dedup_mad` | float | `0.6` | 像素级重复帧 MAD 阈值，低于此值判为 `exact_dup` 剔除 |
| `use_osd_mileage` | bool | `true` | 是否从图片左下角 OSD「距离: X.XXM」OCR 识别里程；`false` 则回退帧序号 |
| `no_filter` | bool | `false` | 不过滤直通开关，`true` 时跳过全部识别（OSD OCR 里程、黄框提取、五维评分卡、类型收敛）与去重过滤，每张可读图片直接原样输出 |
| `format` | string | `json` | 响应格式：`json` 返回 JSON；`zip` 返回打包全部代表图的 `best_shots.zip` |

布尔字段在 multipart 中接受 `true/false/1/0/yes/no/on/off`，在 JSON 中接受布尔值或同等含义字符串。

支持的图片后缀：`.jpg`、`.jpeg`、`.png`、`.webp`、`.bmp`。`images` 为空返回 `400`。

### det_json 结构

以文件名为键（也支持图片像素 MD5）：

```json
{
  "frame_001.jpg": {
    "boxes": [[0.3, 0.25, 0.65, 0.55]],
    "defect_types": ["腐蚀"],
    "confidence": 0.86,
    "distance_m": 12.4,
    "timestamp": 1700000000.0
  }
}
```

| 字段 | 说明 |
|---|---|
| `boxes` | 归一化检测框 `[[x1, y1, x2, y2], ...]`，缺省时从黄框导出图自动反提 |
| `defect_types` | 该帧判读类别列表 |
| `confidence` | 置信度，用于粗排与类别投票加权 |
| `distance_m` | 显式里程（米） |
| `timestamp` | 可选时间戳 |

**里程来源优先级**：`det_json` 显式里程 > OSD 左下角「距离: X.XXM」识别（RapidOCR 原分辨率整图识别，一次 OCR 同时拿里程与黄框类别，并对 `21.Q7M` 这类形近字母做纠偏）> 帧序号兜底。无 `det_json` 时仍可从黄框反提 bbox，里程走 OSD 或帧序号。

### 不过滤模式（直通）

传 `no_filter=true` 时进入最快直通路径：
- **不执行任何识别**：跳过 OSD 里程 OCR、黄框提取、`coarse_score` / `score_card` 评分、类型收敛，也不做像素重复剔除与里程链合并
- 每张可读图片各成一条单帧链、原样输出一张代表图，里程用帧序号兜底（`mileage_source="seq"`）
- `summary.no_filter` 为 `true`，`summary.compression_rate` 为 `0.0`
- `defects[].final_type` 为 `"未分类"`、`type_votes` / `drift` 为空、`best_shot` 的 `coarse_score` / `card_score` 为 `0`、`card` 各维为 `0`
- `dropped` 仅保留读图失败项（`read_error`）

返回结构与其他模式完全一致，前端与下游无需改动；适用于需要保留全部原图、快速导出或对比去重的场景。

---

## 响应结构

### format=json

外层统一为 `{"code": 0, "data": {...}}`；出错时 `code` 为 HTTP 状态码并附 `message`。

```json
{
  "code": 0,
  "data": {
    "summary": { ... },
    "defects": [ ... ],
    "dropped": [ ... ],
    "images": [ ... ]
  }
}
```

#### summary

| 字段 | 说明 |
|---|---|
| `total_images` | 输入图片总数 |
| `unique_frames` | 通过像素重复剔除后的唯一帧数 |
| `defects` | 最终缺陷处数（= 输出的代表图数） |
| `exact_duplicates` | 像素重复帧剔除数 |
| `chain_merged` | 里程链内合并数 |
| `read_error` | 读取失败数 |
| `compression_rate` | 压缩率百分比，`(1 - defects / total_images) * 100`，保留 1 位小数 |
| `drift_defects` | 存在类别漂移的缺陷处数 |
| `no_filter` | 是否处于不过滤模式 |
| `elapsed_seconds` | 处理耗时（秒），保留 2 位小数 |

#### defects[]

一处缺陷（一条里程链）对应一条记录；不过滤模式下每张图一条。

| 字段 | 说明 |
|---|---|
| `defect_id` | 缺陷编号，从 1 递增 |
| `final_type` | 收敛后的最终类别（多数投票 + 置信度加权）；无类别时为 `"未分类"` |
| `type_votes` | 类别投票占比，如 `{"变形": 0.77, "腐蚀": 0.23}` |
| `drift` | 漂移历史，每项 `{"name", "distance_m", "types"}` |
| `mileage_start` / `mileage_end` / `mileage_span` | 链起始/结束里程及跨度（米） |
| `mileage_source` | 里程来源：`det_json` / `osd` / `seq` |
| `frame_count` | 该链包含的帧数 |
| `best_shot` | 代表帧信息，见下表 |

#### best_shot

| 字段 | 说明 |
|---|---|
| `name` | 代表帧原文件名 |
| `distance_m` | 代表帧里程（米） |
| `coarse_score` | 粗排分 `quality × confidence × area` |
| `card_score` | 精排评分卡总分（0~1，五维加权） |
| `card` | 五维评分明细，键为 `sharpness`（清晰度，权重 0.30）、`box_fit`（框贴合，0.25）、`completeness`（完整度，0.20）、`exposure`（曝光，0.15）、`position`（位置，0.10），各 0~1 |
| `card_reasons` | 各维度评分的可解释理由 |

#### dropped[]

被剔除图片明细，按原输入顺序排列。

| 字段 | 说明 |
|---|---|
| `name` | 文件名 |
| `reason` | 剔除原因：`exact_dup`（像素重复帧）、`chain_merged(Dxx)`（归入链 Dxx 的代表帧）、`read_error`（图片无法解码） |
| `kept_ref` | 保留下来的对应代表帧文件名 |
| `distance_m` | 该帧里程（米） |

#### images[]

代表帧图片内容，与 `defects` 一一对应。

| 字段 | 说明 |
|---|---|
| `defect_id` | 对应缺陷编号 |
| `name` | 输出文件名 `defect_{id:02d}_{final_type}{ext}` |
| `content_type` | `image/jpeg` 或 `image/png` |
| `size` | 图片字节数 |
| `data_base64` | 图片内容的 base64 编码 |

### format=zip

返回 `application/zip` 二进制流，文件名 `best_shots.zip`，内含全部 `images[].name` 对应的代表帧图片，可直接下载。

### 错误响应

| HTTP 状态码 | 场景 |
|---|---|
| `400` | `images` 为空，提示 `images 不能为空` |
| `404` | 路径不存在 |
| `500` | 参数解析或处理异常，`message` 为异常详情 |

---

## 调用示例

### multipart（curl）

```bash
curl -X POST http://127.0.0.1:8766/v1/images/dedup \
  -F "images=@frame_001.jpg" \
  -F "images=@frame_002.jpg" \
  -F "images=@frame_003.jpg" \
  -F "max_delta_m=1.2" \
  -F "max_appear=0.30" \
  -F "dedup_mad=0.6" \
  -F "use_osd_mileage=true" \
  -F "no_filter=false" \
  -F "format=json" \
  -o result.json
```

带 `det_json` 与下载 ZIP：

```bash
curl -X POST http://127.0.0.1:8766/v1/images/dedup \
  -F "images=@frame_001.jpg" \
  -F "images=@frame_002.jpg" \
  -F 'det_json={"frame_001.jpg":{"boxes":[[0.3,0.25,0.65,0.55]],"defect_types":["腐蚀"],"confidence":0.86,"distance_m":12.4}}' \
  -F "format=zip" -o best_shots.zip
```

### JSON（Python）

```python
import base64, json, urllib.request

def b64(path):
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()

body = {
    "images": [
        {"name": "frame_001.jpg", "data_base64": b64("frame_001.jpg")},
        {"name": "frame_002.jpg", "data_base64": b64("frame_002.jpg")},
    ],
    "max_delta_m": 1.2,
    "max_appear": 0.30,
    "dedup_mad": 0.6,
    "use_osd_mileage": True,
    "no_filter": False,
    "format": "json",
}
req = urllib.request.Request(
    "http://127.0.0.1:8766/v1/images/dedup",
    data=json.dumps(body).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
resp = json.loads(urllib.request.urlopen(req, timeout=120).read())
print(resp["code"], resp["data"]["summary"])
```

JSON 里也可以用服务端本地路径代替 base64：`{"images": [{"path": "/data/frame_001.jpg"}]}`。

### 不过滤模式（保留全部图片）

在请求中增加 `no_filter=true`（multipart）或 `"no_filter": true`（JSON），即可跳过全部过滤、逐张输出代表图。

---

## POST /v1/images/filter-urls

按图片 HTTP(S) URL 列表过滤：服务端下载图片，沿用与 `/v1/images/dedup` 相同的去重规则，但**只返回保留 / 剔除的地址清单**，不回传图片字节，适合批量整理远程图片链接。

### 请求参数（JSON）

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `urls` | string[] | 必填 | 图片 http(s) 地址列表，为空返回 `400` |
| `det_json` | 对象 | 无 | 可选，键可为完整 URL 或文件名，结构同 `/v1/images/dedup` |
| `max_delta_m` / `max_appear` / `dedup_mad` / `use_osd_mileage` / `no_filter` | 同前 | 同前 | 过滤参数与开关完全一致 |

单张下载超时 30 秒、失败重试 1 次、上限 30MB；支持直接传 GitHub / Gitee 的 blob 网页链接，服务端会自动转换为 raw 图片直链（GitHub → `raw.githubusercontent.com`，Gitee → 同域名 `/raw/`），并校验响应类型（非 `image/*` 会提示改用图片直链）。下载失败或图片无法解码不计入 `kept`，而在 `dropped` 中以 `download_error(...)` / `read_error` 标记。

### 响应结构

```json
{
  "code": 0,
  "data": {
    "summary": { ... },
    "kept": [
      {"url": "https://.../frame_001.jpg", "name": "frame_001.jpg", "defect_id": 1,
       "final_type": "腐蚀", "distance_m": 12.4, "coarse_score": 0.8,
       "card_score": 0.86, "frame_count": 3}
    ],
    "dropped": [
      {"url": "https://.../frame_002.jpg", "name": "frame_002.jpg",
       "reason": "chain_merged(D01)", "kept_url": "https://.../frame_001.jpg"}
    ]
  }
}
```

- `kept`：每处缺陷保留的一张代表图，`url` 为原始地址，`defect_id` / `final_type` / `distance_m` / 评分等与去重结果一致
- `dropped`：被剔除的地址，`reason` 为 `exact_dup`、`chain_merged(Dxx)`、`read_error`、`download_error(...)`；`kept_url` 为对应保留图的地址（下载失败时为空）
- `summary`：在常规统计基础上增加 `input_urls`（输入地址数）、`download_errors`（下载失败数）、`kept`（保留数）、`dropped`（剔除数）

### 调用示例

```python
import json, urllib.request

body = {
    "urls": [
        "https://example.com/frame_001.jpg",
        "https://example.com/frame_002.jpg",
    ],
    "max_delta_m": 1.2,
    "no_filter": False,
}
req = urllib.request.Request(
    "http://127.0.0.1:8766/v1/images/filter-urls",
    data=json.dumps(body).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
data = json.loads(urllib.request.urlopen(req, timeout=120).read())["data"]
kept_urls = [k["url"] for k in data["kept"]]
print("保留", len(kept_urls), "剔除", len(data["dropped"]))
```
