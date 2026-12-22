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

multipart 上传 `images`（可重复），可选 `det_json`（字符串）、`max_delta_m`、`max_appear`、`dedup_mad`、`format=json|zip`。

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
- 返回 `summary`（输入数 / 唯一帧 / 缺陷处数 / 压缩率 / 漂移处数）、`defects`（每处缺陷的最终类别、投票、漂移、Best-Shot 及评分卡）、`dropped`（剔除明细）、`images`（代表帧 base64）。

## 命令行

```bash
.venv/bin/python bestshot.py --input <图片目录> --det-json dets.json --out out
# 输出 out/result.json 与 out/best_shots/
```
