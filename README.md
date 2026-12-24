# 管网 CCTV 缺陷图片去重 · Best-Shot

针对检测报告里的 **“一病多报”**（同一处物理缺陷被导出成多张、甚至被判成多种类别）问题，用三件事解决：

1. **里程链式跟踪**：按里程排序，把跨帧的同一处缺陷串成一条链（track），一条链 = 一处缺陷。
2. **每处缺陷只留一张 Best-Shot**：每条链严格只输出一张代表帧，评分分两阶段：
   - 粗排（借鉴 scamroad）：`quality × confidence × area`；
   - 精排评分卡（借鉴 PixCull）：清晰度 / 框贴合 / 完整度 / 曝光 / 位置五维加权，并给出可解释理由。
3. **错误类型收敛**：一条链内跨帧类别会漂移（如 `腐蚀 → 接口材料脱落 → 变形`），轨迹结束后用“多数投票 + 置信度加权”收敛成唯一最终类别，漂移历史留痕。

## 借鉴来源

| 来源 | 借鉴点 |
|---|---|
| [Priya-Ranjan-0201/Potholes-detector](https://github.com/Priya-Ranjan-0201/Potholes-detector)（ScamRoad SPEC B5） | `best frame by (quality × confidence × area)`、track → physical defect 的“一处一记录”保证 |
| [ChrisChen667788/pixcull](https://github.com/ChrisChen667788/pixcull) | 多轴质量评分卡、按位置聚类后“每处挑一张”、可解释的剔除理由 |

GitHub 上没有专门针对管道 CCTV 的这种去重工具（检测端和 CJJ181 评分端都有，中间“一病一报”环节是空白），因此本实现是借鉴上述跨领域方案落地。

## 文件

- `bestshot.py`：核心算法（里程链跟踪 + 两阶段择优 + 类型收敛），仅依赖 `opencv-python / numpy / pillow`。
- `server.py`：HTTP 服务，托管 `index.html` 页面 + `POST /v1/images/dedup` 接口。
- `index.html`：前端页面，沿用 image-defect 的橙色风格，新增“一处一卡 + 评分卡”结果展示。
- `API.md`：完整接口文档（请求参数、响应字段、错误码与调用示例）。
- `openapi.json`：OpenAPI 3.0 规范文件，可直接导入 Apifox / Postman；服务也提供 `GET /openapi.json`。
- `swagger.html` + `swagger-ui/`：内置的 Swagger UI 在线调试页，服务启动后访问 `/docs`（离线可用，无需外网 CDN）。

## 启动

首次运行请先创建虚拟环境并安装依赖（系统 python3 可能缺 numpy/cv2）：

```bash
cd /Users/liuliang/workspace/sjy/work/image-defect-r
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py --port 8766
```

- 页面：`http://127.0.0.1:8766/`
- 演示页（带一组真实结果的渲染效果）：`http://127.0.0.1:8766/demo.html`
- 健康检查：`http://127.0.0.1:8766/health`
- 接口：`POST http://127.0.0.1:8766/v1/images/dedup`
- 按图片 URL 过滤：`POST http://127.0.0.1:8766/v1/images/filter-urls`（返回保留/剔除地址清单）
- Swagger UI 文档：`http://127.0.0.1:8766/docs`（可直接在线调试全部接口）

## 界面截图

### 1. 上传连续帧与参数配置

支持多选 / 拖拽 / `Ctrl/⌘ + V` 粘贴截图；默认开启从图片左下角 OSD 识别里程，可调里程差阈值 `max_delta_m`、外观阈值 `max_appear` 与重复阈值 `dedup_mad`。

![上传连续帧与参数配置](docs/screenshot-upload.png)

### 2. 去重结果总览、评分卡与剔除明细

每处缺陷严格只保留一张 Best-Shot，卡片展示最终类别、代表帧、里程来源、粗排分与五维评分卡；下方折叠面板列出被剔除图片及原因（像素重复 / 链内合并 / 读取失败），便于追溯。

![去重结果与剔除明细](docs/screenshot-result.png)

### 3. 错误类型收敛与漂移留痕

跨帧类别漂移的链在轨迹结束后用「多数投票 + 置信度加权」收敛为唯一类别，卡片上以「含漂移 · 已收敛」标签和投票占比保留漂移历史。

![类别收敛与评分卡细节](docs/screenshot-scorecard.png)

### 4. 批量真实数据效果

129 张连续帧 → 65 个唯一画面 → 14 处缺陷，压缩率 89.1%，其中 8 处存在类别漂移并完成收敛。

![批量去重结果概览](docs/screenshot-batch.png)

## 接口

> 完整请求/响应字段、错误码与调用示例见 [API.md](API.md)。

multipart 上传 `images`（可重复），可选 `det_json`（字符串）、`max_delta_m`、`max_appear`、`dedup_mad`、`use_osd_mileage`、`no_filter`、`format=json|zip`。

`det_json` 以文件名为键：

```json
{
  "frame_001.jpg": {
    "boxes": [[0.3, 0.25, 0.65, 0.55]],
    "defect_types": ["腐蚀"],
    "confidence": 0.86,
    "distance_m": 12.4
  }
}
```

- **里程来源优先级**：`det_json` 显式里程 > 图片 OSD 左下角“距离: X.XXM”（RapidOCR 原分辨率整图识别，一次 OCR 同时拿里程和黄框类别；对 `21.Q7M` 这类数字被读成形近字母的情况做纠偏）> 帧序号兜底。OSD 里程让同一处缺陷在机器人前进过程中的远近两拍能正确并链（解决“一病多报”）；当两帧真实里程接近时会放宽外观门，避免镜头移动造成的误拆。可用 `use_osd_mileage=false`（JSON）关闭 OSD 识别。
- 无 `det_json` 时：从黄框导出图反提 bbox，里程走 OSD 或帧序号，仍可工作。
- **不过滤模式**：传 `no_filter=true`（前端勾选「不过滤（直接返回原图）」，命令行 `--no-filter`），不跑任何识别（OSD 里程 OCR、黄框提取、五维评分卡、类型收敛），也不做像素重复剔除与里程链合并，每张可读图片直接原样输出；`summary.no_filter` 标记为 `true`，`defects` 的类别为 `未分类`、评分为 0，`dropped` 仅保留读图失败项。用于需要保留全部原图、快速导出或对比去重的场景。
- 返回 `summary`（输入数 / 唯一帧 / 缺陷处数 / 压缩率 / 漂移处数 / 是否不过滤）、`defects`（每处缺陷的最终类别、投票、漂移、Best-Shot 及评分卡）、`dropped`（剔除明细）、`images`（代表帧 base64）。
- **按 URL 过滤**（`POST /v1/images/filter-urls`）：传 `{"urls": ["https://...", ...]}` 及相同的过滤参数，服务端下载后按同一规则过滤，只返回 `kept`（保留地址 + 类别/评分）与 `dropped`（剔除地址 + 原因 + 对应保留地址），不回传图片字节；详见 [API.md](API.md)。

## 命令行

```bash
.venv/bin/python bestshot.py --input <图片目录> --det-json dets.json --out out
# 输出 out/result.json 与 out/best_shots/
```

## 自动部署

本机（macOS / Linux）一条命令完成：**打包 → 上传 → 远程解压 → 建虚拟环境装依赖 → 重启服务 → 健康检查**，流程与 `xuyi-gis/scripts` 一致，远程侧复用 [deploy.sh](deploy.sh)。

1. 复制配置模板并填写服务器信息（`deploy/ssh/deploy.local.env` 已 gitignore）：

   ```bash
   cp deploy/ssh/deploy.local.env.example deploy/ssh/deploy.local.env
   ```

   ```bash
   TEST_SSH_HOST="10.23.67.145"
   TEST_SSH_USER="linkcloud"
   TEST_REMOTE_DIR="/home/linkcloud/image-defect-r"
   TEST_SERVICE_PORT="8766"
   ```

2. 执行部署：

   ```bash
   bash scripts/deploy-test.sh                       # 测试环境
   bash scripts/deploy-prod.sh                       # 生产环境
   bash scripts/deploy-remote.sh --target prod --host 1.2.3.4 --user deploy --skip-pack
   ```

- 登录方式：推荐 SSH 密钥（`ssh-copy-id` 装好公钥即免密）；填了 `*_SSH_PASSWORD` 时优先用 `sshpass`，没有则用系统自带 `expect`（`scripts/ssh-pass.exp`）走密码登录。
- 远程目录属 root（如 `/home/xxx`、`/opt` 下的已有部署）时，配置 `*_SUDO=1` 或命令行加 `--sudo`，脚本会用同一密码执行 `sudo` 解压并启动。
- 安装包由 [pack.sh](pack.sh) 生成（仅接口所需文件），远程目录末级名必须是 `image-defect-r`，服务端口默认 `8766`。
- 重复执行会自动停掉 `server.pid` 里的旧进程再启动，健康检查失败时打印 `server.log` 末尾日志并以非 0 退出。

