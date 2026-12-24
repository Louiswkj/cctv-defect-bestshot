#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
管道 CCTV 缺陷图片去重与 Best-Shot 筛选 —— 核心算法

针对报告里的“一病多报”问题，用三件事解决：
  1. 里程链式跟踪 (mileage chain tracking)：按里程排序，把跨帧的同一处物理缺陷
     串成一条“链”(track)，一条链 = 一处缺陷。
  2. 每处缺陷只留一张 Best-Shot：每条链严格只输出一张最佳代表帧。评分分两阶段：
     - 粗排 (coarse, 借鉴 scamroad)：quality × confidence × area；
     - 精排评分卡 (card, 借鉴 PixCull)：清晰度 / 曝光 / 框贴合 / 位置 / 完整度
       五个维度加权，并给出可解释理由。
  3. 错误类型收敛 (error type convergence)：一条链内跨帧类别会漂移，轨迹结束后
     用“多数投票 + 置信度加权”收敛成唯一最终类别，漂移历史留痕。

设计原则：
  - 类别无关 (class-agnostic) 跟踪：不要求同一缺陷每帧标签一致，避免标签漂移导致断链。
  - 里程优先：有里程用里程，无里程退化为序号/时间戳伪里程，仍可工作。
  - 不解析文件名业务语义：元数据从显式入参 (det_json / manifest) 进入。

仅依赖 opencv-python / numpy / pillow。

用法：
  python3 bestshot.py --input <图片目录> --out <输出目录>
  python3 bestshot.py --input <目录> --det-json dets.json --out out
"""

from __future__ import annotations

import argparse
import base64
import csv
import glob
import hashlib
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

# 多轴评分卡权重（借鉴 PixCull 的加权思路，针对管道 CCTV 场景调权）
CARD_WEIGHTS = {
    "sharpness": 0.30,   # 清晰度：管道判读最重要
    "box_fit": 0.25,     # 框贴合：缺陷在黄金环带、面积适中
    "completeness": 0.20,  # 完整度：缺陷未被画面裁切、框未被 OSD 遮挡
    "exposure": 0.15,    # 曝光：亮度适中、不过曝不死黑
    "position": 0.10,    # 位置：缺陷远离消失点/OCR 区
}

# 里程链跟踪阈值
DEFAULT_MAX_DELTA_M = 1.2      # 相邻帧里程差超过它，不并链（米）
DEFAULT_MAX_APPEARANCE = 0.30  # 视觉特征距离超过它，不并链（0~1，越小越像）
DEFAULT_DEDUP_MAD = 0.6        # 像素级重复帧 MAD 阈值

# 图片后缀
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class Observation:
    """一帧观测。"""
    idx: int
    name: str
    path: str
    md5: str = ""
    distance_m: Optional[float] = None
    mileage_source: str = ""     # "det_json" / "osd" / "seq"（帧序号兜底）
    timestamp: Optional[float] = None
    boxes: List[List[float]] = field(default_factory=list)   # 归一化 [x1,y1,x2,y2]
    defect_types: List[str] = field(default_factory=list)
    confidences: List[float] = field(default_factory=list)
    ref_type: str = ""            # 判读给出的“本帧类别”（可能漂移）
    gray_small: Optional[np.ndarray] = None
    # 图像质量中间量
    sharpness: float = 0.0        # Laplacian 方差
    exposure: float = 0.0         # 曝光质量 0~1
    main_box: Optional[List[float]] = None
    box_area: float = 0.0
    box_conf: float = 0.0
    # 评分
    coarse_score: float = 0.0
    card: Dict[str, float] = field(default_factory=dict)
    card_reasons: Dict[str, str] = field(default_factory=dict)
    card_score: float = 0.0
    # 归属
    chain_id: int = -1
    is_best: bool = False
    drop_reason: str = ""
    dup_of: str = ""


@dataclass
class DefectChain:
    """一条缺陷链 = 一处物理缺陷。"""
    chain_id: int
    observations: List[Observation] = field(default_factory=list)
    best: Optional[Observation] = None
    final_type: str = ""
    type_votes: Dict[str, float] = field(default_factory=dict)
    drift: List[Dict[str, Any]] = field(default_factory=list)
    start_m: Optional[float] = None
    end_m: Optional[float] = None

    @property
    def mileage_span(self) -> float:
        if self.start_m is None or self.end_m is None:
            return 0.0
        return abs(self.end_m - self.start_m)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def content_md5(img_bgr: np.ndarray) -> str:
    h, w = img_bgr.shape[:2]
    return hashlib.md5(f"{h}x{w}|".encode() + img_bgr.tobytes()).hexdigest()


def roi_mad(a: np.ndarray, b: np.ndarray) -> float:
    """中央管道区域平均绝对像素差（剔除上下 OSD 文字带）。"""
    if a is None or b is None or a.shape != b.shape:
        return 1e9
    h = a.shape[0]
    y1, y2 = int(h * 0.19), int(h * 0.86)
    aa = a[y1:y2, :].astype(np.float32)
    bb = b[y1:y2, :].astype(np.float32)
    return float(np.mean(np.abs(aa - bb)))


def box_area(b: List[float]) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def box_center(b: List[float]) -> Tuple[float, float]:
    return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)


def clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def compat_float(v: Any) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# OSD 里程读取（左下角“距离: X.XXM”）
# ---------------------------------------------------------------------------

_OSD_OCR = None          # RapidOCR 单例缓存（模型加载较重）
_OSD_OCR_TRIED = False   # 是否已尝试初始化（避免每次都重试失败的依赖）
# 容忍 OCR 把数字读成形近字母（如 106 帧的“21.Q7M”）：解析前统一纠偏
_OCR_DIGIT_FIX = str.maketrans({
    "O": "0", "o": "0", "Q": "0", "D": "0",
    "I": "1", "l": "1", "L": "1", "|": "1", "i": "1",
    "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2",
    "g": "9", "q": "9",
})
# 分隔符与小数点都可能被 OCR 读成 : . , 等；单位 M 偶尔漏读
_OSD_RE = re.compile(
    r"(?:距离|里程)\s*[:：.。,，;；\s]*"
    r"([0-9OoQDIlL|iSsBZzgq]{1,6}(?:\s*[.,:：;；]\s*[0-9OoQDIlL|iSsBZzgq]{1,3})?)\s*[Mm米]?"
)


def _parse_osd_number(raw: str) -> Optional[float]:
    """把 OCR 数字串解析成米数，修复形近字母/小数点丢失/冒号当小数点等常见误读。"""
    raw = raw.replace(" ", "")
    parts = [p.translate(_OCR_DIGIT_FIX) for p in re.split(r"[.,:：;；]", raw)]
    if not parts or not all(p.isdigit() for p in parts):
        return None
    if len(parts) >= 2:
        return float(parts[0] + "." + parts[1])
    digits = parts[0]
    # OSD 固定两位小数：小数点被漏读时按 X.XX 还原（147→1.47，1632→16.32，618→6.18）
    if len(digits) >= 3:
        return float(digits) / 100.0
    return float(digits)

# CJJ 181 结构性/功能性缺陷类别词（黄框标签上会出现），用于从 OCR 文本中识别类别
_DEFECT_VOCAB = [
    "破裂", "变形", "错口", "起伏", "脱节", "接口材料脱落", "支管暗接", "异物穿入", "渗漏", "腐蚀",
    "结垢", "障碍物", "树根", "浮渣", "沉积", "淤积", "堵塞", "残墙坝根", "套管", "反光",
]


def _get_osd_ocr():
    """惰性加载 RapidOCR；不可用时返回 None，优雅降级到帧序号。"""
    global _OSD_OCR, _OSD_OCR_TRIED
    if _OSD_OCR_TRIED:
        return _OSD_OCR
    _OSD_OCR_TRIED = True
    try:
        from rapidocr_onnxruntime import RapidOCR
        _OSD_OCR = RapidOCR()
    except Exception:
        _OSD_OCR = None
    return _OSD_OCR


def _parse_osd_texts(texts: List[str]) -> Tuple[Optional[float], List[str]]:
    """从 OCR 文本行中提取 (里程, 缺陷类别)。"""
    mileage, types = None, []
    for text in texts:
        m = _OSD_RE.search(text)
        if m:
            val = _parse_osd_number(m.group(1))
            if val is not None and 0 <= val <= 200:
                mileage = val
                break
    joined = " ".join(texts)
    for vocab in _DEFECT_VOCAB:
        if vocab in joined:
            types.append(vocab)
    return mileage, types


def _ocr_texts(ocr, img: np.ndarray) -> List[str]:
    res, _ = ocr(img)
    return [str(l[1]) for l in (res or []) if len(l) > 1]


def read_osd_meta(img_bgr: np.ndarray) -> Tuple[Optional[float], List[str]]:
    """
    一次 OCR 读取图片 OSD，返回 (里程米数, 缺陷类别列表)。
    - 原分辨率整图一次 OCR：小字里程与黄框标签都能准确识别（缩小会导致里程漏读/误读）。
    - 小图（如 889×501 的截图导出 PNG）原分辨率字号太小，里程读不出时按 ~1333px 宽放大 1.5~2 倍重试。
    - 里程：OSD 文本匹配“距离/里程: X.XXM”，0~200 米合理性校验。
    - 类别：OCR 文本匹配 CJJ 缺陷词表。
    失败返回 None / 空列表，优雅降级。
    """
    ocr = _get_osd_ocr()
    if ocr is None:
        return None, []
    mileage, types = None, []
    try:
        texts = _ocr_texts(ocr, img_bgr)
        mileage, types = _parse_osd_texts(texts)
        # 小图回退：放大到约 1333px 宽再 OCR 一次（只在小图且未读到里程/类别时触发）
        w = img_bgr.shape[1]
        if w < 1200 and (mileage is None or not types):
            scale = max(1.5, min(2.0, 1333.0 / max(1, w)))
            up = cv2.resize(img_bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
            m2, t2 = _parse_osd_texts(_ocr_texts(ocr, up))
            if mileage is None:
                mileage = m2
            if not types:
                types = t2
    except Exception:
        pass
    return mileage, types


def read_osd_mileage(img_bgr: np.ndarray) -> Optional[float]:
    """兼容旧调用：只返回 OSD 里程。"""
    return read_osd_meta(img_bgr)[0]


# ---------------------------------------------------------------------------
# 阶段 A：图像质量特征 + 框提取
# ---------------------------------------------------------------------------

def extract_yellow_boxes(img_bgr: np.ndarray) -> List[List[float]]:
    """从已画黄框的导出图近似提取归一化 bbox。"""
    h, w = img_bgr.shape[:2]
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([15, 120, 140]), np.array([38, 255, 255]))
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    raw = []
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        if bw < 60 or bh < 60 or (bw * bh) < 0.004 * w * h:
            continue
        roi = mask[y:y + bh, x:x + bw]
        edges = [
            float(np.mean(roi[:6, :] > 0)), float(np.mean(roi[-6:, :] > 0)),
            float(np.mean(roi[:, :6] > 0)), float(np.mean(roi[:, -6:] > 0)),
        ]
        if min(edges) > 0.30:
            raw.append([x, y, x + bw, y + bh])
    raw.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    dedup = []
    for b in raw:
        if any(abs(b[0] - d[0]) < 18 and abs(b[1] - d[1]) < 18
               and abs(b[2] - d[2]) < 18 and abs(b[3] - d[3]) < 18 for d in dedup):
            continue
        dedup.append(b)
    return [[b[0] / w, b[1] / h, b[2] / w, b[3] / h] for b in dedup]


def clean_boxes(boxes: List[List[float]]) -> List[List[float]]:
    """类别无关单帧清洗：去掉超大框、消失点极小框、被大框包裹的嵌套框。"""
    kept = []
    for b in boxes:
        a = box_area(b)
        if a < 0.008 or a > 0.45:
            continue
        cx, cy = box_center(b)
        r = math.hypot(cx - 0.5, cy - 0.5)
        if r < 0.14 and a < 0.03:
            continue
        kept.append(b)
    if len(kept) <= 1:
        return kept
    drop = set()
    for i in range(len(kept)):
        for j in range(i + 1, len(kept)):
            si, sj = box_area(kept[i]), box_area(kept[j])
            small, big = (i, j) if si < sj else (j, i)
            sb, bb = kept[small], kept[big]
            ix1, iy1 = max(sb[0], bb[0]), max(sb[1], bb[1])
            ix2, iy2 = min(sb[2], bb[2]), min(sb[3], bb[3])
            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
            if box_area(sb) > 0 and inter / box_area(sb) >= 0.80:
                drop.add(big)
    return [b for i, b in enumerate(kept) if i not in drop]


def compute_quality(img_bgr: np.ndarray) -> Tuple[float, float, np.ndarray]:
    """返回 (sharpness, exposure, gray_small)。"""
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape[:2]
    core = gray[int(h * 0.18):int(h * 0.88), :]
    sharp = float(cv2.Laplacian(core, cv2.CV_64F).var())
    # 曝光：亮度均值落在 90~170 视为佳，偏离越大越差；同时惩罚高对比死黑/过曝
    mean = float(np.mean(gray))
    exposure = clamp01(1.0 - abs(mean - 130.0) / 110.0)
    dark = float(np.mean(gray < 20))
    bright = float(np.mean(gray > 245))
    exposure *= (1.0 - 0.5 * min(1.0, dark + bright))
    small = cv2.resize(gray, (320, 180))
    return sharp, exposure, small


# ---------------------------------------------------------------------------
# 阶段 B：里程链跟踪
# ---------------------------------------------------------------------------

def appearance_distance(a: Observation, b: Observation) -> float:
    """两帧外观距离 0~1（越小越像）。基于中央管道区域缩略图 MAD 归一化。"""
    mad = roi_mad(a.gray_small, b.gray_small)
    return clamp01(mad / 60.0)


def box_geometry_distance(a: Observation, b: Observation) -> float:
    """主框几何距离 0~1。都没有框时返回 0（不提供区分力）。"""
    if a.main_box is None or b.main_box is None:
        return 0.0
    ca, cb = box_center(a.main_box), box_center(b.main_box)
    d = math.hypot(ca[0] - cb[0], ca[1] - cb[1])
    return clamp01(d / 0.5)


def chain_cost(obs: Observation, chain: DefectChain,
               max_delta_m: float, max_appear: float,
               mileage_guide: bool = True) -> float:
    """把 obs 归入 chain 的代价；返回 inf 表示不可并链。

    mileage_guide（里程引导）：当两帧都有真实里程且里程差在一个“缺陷物理跨度”
    内时，同一处缺陷会因机器人前进/镜头移动而外观变化较大，此时按里程 proximity
    放宽外观门；里程差越大外观门越严，避免把不同缺陷误并。
    """
    last = chain.observations[-1]
    first = chain.observations[0]
    # 里程门：只有相邻两帧都是“同类真实里程”时数值才可比；
    # 帧序号(seq)兜底与真实里程(osd/det_json)混合时数值体系不同，里程门失效，靠外观严格判断。
    both_real = (obs.mileage_source in ("det_json", "osd")
                 and last.mileage_source in ("det_json", "osd"))
    if obs.distance_m is not None and last.distance_m is not None and both_real:
        dm = abs(obs.distance_m - last.distance_m)
        if dm > max_delta_m:
            return float("inf")
        # 链首里程约束：防止 A~B~C 链式漂移把不同缺陷串起来。
        # 同类缺陷链可放宽（同一处缺陷可能跨 1~2 米被连续拍到）。
        if first.mileage_source in ("det_json", "osd"):
            span = abs(obs.distance_m - first.distance_m)
            same_type_chain = bool(set(obs.defect_types) & set(first.defect_types))
            span_limit = max_delta_m * 2.0 if same_type_chain else max_delta_m * 1.2
            if span > span_limit:
                return float("inf")
        mileage_term = dm / max_delta_m
    else:
        dm = None
        mileage_term = 0.5  # 无里程/里程不可比时给中性值，靠外观判断
        # 纯帧序号兜底时，限制链内序号跨度，防止外观相似把相隔很远的帧串起来
        if obs.mileage_source == "seq" and last.mileage_source == "seq":
            if abs(obs.distance_m - first.distance_m) > 3:  # 无里程时相邻缺陷一般不超过 3 帧
                return float("inf")

    appear = appearance_distance(obs, last)
    # 里程引导：真实里程很近时放宽外观门（同一处缺陷远近两拍，镜头移动会放大外观差）
    # dm<=0.8m 放宽到 0.55；dm 接近 max_delta_m 时回到严格门，避免误并不同缺陷。
    effective_appear_limit = max_appear
    if mileage_guide and dm is not None and dm <= max_delta_m:
        close_band = 0.8  # 视为“同一处缺陷连续拍”的里程跨度
        if dm <= close_band:
            effective_appear_limit = max(effective_appear_limit, 0.55)
        else:
            t = (dm - close_band) / max(1e-6, max_delta_m - close_band)
            effective_appear_limit = max_appear + (0.55 - max_appear) * (1.0 - min(1.0, t))
    # 同类缺陷强信号：当前帧类别与“整条链历史类别”有交集 + 真实里程很近(<=1.0M)时，
    # 视为同一处缺陷的强证据，外观门放宽到 1.0（镜头旋转会让整图 MAD 很大）。
    # 与历史链比较而非仅末帧，容忍链内类别漂移（树根→接口材料脱落→树根）。
    chain_types = set()
    for o in chain.observations:
        chain_types.update(o.defect_types)
    same_type = bool(set(obs.defect_types) & chain_types)
    # 同一里程点（dm<=0.3m）基本就是同一处缺陷，即使检测器给出的类别不同（如 错口/接口材料脱落）
    # 也视为同一处，避免同一位置被拆成两条“一病多报”。
    if mileage_guide and dm is not None and (dm <= 0.3 or (same_type and dm <= 1.0)):
        effective_appear_limit = 1.0
    if appear > effective_appear_limit:
        return float("inf")
    geom = box_geometry_distance(obs, last)
    # 类别不一致只轻微加价（类无关跟踪，容忍漂移），不直接拒绝
    type_pen = 0.0
    if obs.ref_type and chain.observations and any(o.ref_type == obs.ref_type for o in chain.observations[-3:]):
        type_pen = -0.02
    return 0.45 * appear + 0.35 * geom + 0.20 * mileage_term + type_pen


def build_chains(obs_list: List[Observation], max_delta_m: float,
                 max_appear: float, mileage_guide: bool = True) -> List[DefectChain]:
    """按里程升序做多链并行跟踪，返回每条链（一处缺陷）。"""
    ordered = sorted(
        obs_list,
        key=lambda o: (o.distance_m if o.distance_m is not None else 1e12, o.idx),
    )
    chains: List[DefectChain] = []
    active: List[DefectChain] = []
    for obs in ordered:
        best_chain, best_cost = None, float("inf")
        for ch in active:
            if not ch.observations:
                continue
            c = chain_cost(obs, ch, max_delta_m, max_appear, mileage_guide=mileage_guide)
            if c < best_cost:
                best_chain, best_cost = ch, c
        if best_chain is None:
            best_chain = DefectChain(chain_id=len(chains) + 1)
            chains.append(best_chain)
        best_chain.observations.append(obs)
        obs.chain_id = best_chain.chain_id
        # 保留最近若干条活跃链，支持里程交错的多处缺陷
        if best_chain not in active:
            active.append(best_chain)
            active = active[-4:]
        ds = [o.distance_m for o in best_chain.observations if o.distance_m is not None]
        best_chain.start_m = min(ds) if ds else None
        best_chain.end_m = max(ds) if ds else None
    return chains


# ---------------------------------------------------------------------------
# 阶段 C：两阶段 Best-Shot 评分
# ---------------------------------------------------------------------------

def coarse_score(obs: Observation) -> float:
    """
    粗排（借鉴 scamroad）：quality × confidence × area。
    - quality: 清晰度归一
    - confidence: 判读/检测置信度
    - area: 主框面积（越大越近，但封顶）
    """
    q = clamp01(obs.sharpness / 300.0)
    conf = obs.box_conf if obs.box_conf > 0 else 0.8
    area = clamp01(obs.box_area / 0.25) if obs.box_area > 0 else 0.3
    if obs.box_area > 0.25:
        area = max(0.7, 1.0 - (obs.box_area - 0.25))
    return q * conf * area


def score_card(obs: Observation) -> Tuple[Dict[str, float], Dict[str, str], float]:
    """
    精排评分卡（借鉴 PixCull）：五个维度各 0~1，加权求和，并给出理由。
    """
    scores: Dict[str, float] = {}
    reasons: Dict[str, str] = {}

    # 1) 清晰度
    s = clamp01(obs.sharpness / 350.0)
    scores["sharpness"] = s
    reasons["sharpness"] = f"Laplacian 方差 {obs.sharpness:.0f} → {s:.2f}"

    # 2) 框贴合：面积适中 (0.03~0.25 最佳)、不过大贴脸
    a = obs.box_area
    if a <= 0:
        fit = 0.2
    elif 0.03 <= a <= 0.25:
        fit = 1.0
    elif a < 0.03:
        fit = 0.3 + a / 0.03 * 0.7
    else:
        fit = max(0.55, 1.0 - (a - 0.25) * 1.2)
    scores["box_fit"] = fit
    reasons["box_fit"] = f"主框面积 {a:.3f} → {fit:.2f}"

    # 3) 完整度：框四边离画面边缘的距离（越居中越完整）；顶部 OSD 区惩罚
    if obs.main_box:
        x1, y1, x2, y2 = obs.main_box
        margin = min(x1, y1, 1 - x2, 1 - y2)
        complete = clamp01(margin / 0.08)
        if y1 < 0.12:  # 顶部 OSD 水印区
            complete *= 0.6
    else:
        complete = 0.35
    scores["completeness"] = complete
    reasons["completeness"] = f"框边距/OSD 遮挡 → {complete:.2f}"

    # 4) 曝光
    scores["exposure"] = obs.exposure
    reasons["exposure"] = f"亮度适中度 {obs.exposure:.2f}"

    # 5) 位置：缺陷中心在黄金环带 (0.18~0.42 半径) 最佳，远离消失点和边缘
    if obs.main_box:
        cx, cy = box_center(obs.main_box)
        r = math.hypot(cx - 0.5, cy - 0.5)
        if 0.18 <= r <= 0.42:
            pos = 1.0
        elif r < 0.18:
            pos = 0.4 + r / 0.18 * 0.6
        else:
            pos = max(0.4, 1.0 - (r - 0.42) * 1.5)
    else:
        pos = 0.4
    scores["position"] = pos
    reasons["position"] = f"径向位置 {pos:.2f}"

    total = sum(CARD_WEIGHTS[k] * scores[k] for k in CARD_WEIGHTS)
    return scores, reasons, total


def pick_best(chain: DefectChain) -> Observation:
    """两阶段择优：先粗排取前 N，再在候选里用评分卡定最终代表帧。"""
    ranked = sorted(chain.observations, key=lambda o: o.coarse_score, reverse=True)
    candidates = ranked[: min(5, len(ranked))]
    best = max(candidates, key=lambda o: o.card_score)
    best.is_best = True
    return best


# ---------------------------------------------------------------------------
# 阶段 D：错误类型收敛
# ---------------------------------------------------------------------------

def converge_type(chain: DefectChain) -> Tuple[str, Dict[str, float], List[Dict[str, Any]]]:
    """
    一条链内跨帧类别漂移 → 收敛为唯一最终类别。
    - 多数投票：出现次数
    - 置信度加权：每次出现的置信度累加
    - 最终类别 = 票数最高（并列时置信度和更高者）
    """
    votes: Counter = Counter()
    conf_sum: Dict[str, float] = defaultdict(float)
    for o in chain.observations:
        labels = o.defect_types or ([o.ref_type] if o.ref_type else [])
        conf = o.box_conf if o.box_conf > 0 else 1.0
        for lb in labels:
            votes[lb] += 1
            conf_sum[lb] += conf
    if not votes:
        return "未分类", {}, []
    final = sorted(votes.keys(), key=lambda k: (votes[k], conf_sum[k]), reverse=True)[0]
    weights = {k: round(votes[k] / sum(votes.values()), 3) for k in votes}
    drift = [{"name": o.name, "distance_m": o.distance_m, "types": o.defect_types or [o.ref_type]}
             for o in chain.observations if (o.defect_types or o.ref_type)]
    return final, weights, drift


# ---------------------------------------------------------------------------
# 主流水线
# ---------------------------------------------------------------------------

def load_det_json(path: Optional[str]) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def normalize_det(det: Any) -> Dict[str, Any]:
    """把 det_json 的单条记录规整为统一字段。"""
    out = {"boxes": [], "types": [], "conf": 0.0, "distance": None, "timestamp": None}
    if isinstance(det, dict):
        out["boxes"] = det.get("boxes") or det.get("bbox") or []
        out["types"] = det.get("defect_types") or ([det.get("type")] if det.get("type") else [])
        out["conf"] = compat_float(det.get("confidence")) or 0.0
        out["distance"] = compat_float(det.get("distance_m") or det.get("distance"))
        out["timestamp"] = compat_float(det.get("timestamp"))
        # boxes 若为单个框则包一层
        if out["boxes"] and isinstance(out["boxes"][0], (int, float)):
            out["boxes"] = [out["boxes"]]
    elif isinstance(det, list):
        out["boxes"] = det
    return out


def run_pipeline(
    input_dir: str,
    out_dir: str,
    det_json_path: Optional[str] = None,
    det_json_obj: Optional[dict] = None,
    max_delta_m: float = DEFAULT_MAX_DELTA_M,
    max_appear: float = DEFAULT_MAX_APPEARANCE,
    dedup_mad: float = DEFAULT_DEDUP_MAD,
    copy_images: bool = True,
    use_osd_mileage: bool = True,
    no_filter: bool = False,
) -> dict:
    """运行完整去重流水线，返回结果 dict。
    里程来源优先级：det_json 显式里程 > OSD OCR 里程 > 帧序号兜底。
    no_filter=True 时直通模式：不跑任何识别（OCR 里程、黄框提取、评分卡、
    类型收敛），跳过像素重复剔除与链合并，每张可读图片原样输出，返回结构不变。
    """
    started = time.perf_counter()
    det_map = (det_json_obj if det_json_obj is not None else load_det_json(det_json_path)) if not no_filter else {}

    paths = sorted(
        p for p in glob.glob(os.path.join(input_dir, "*"))
        if os.path.splitext(p)[1].lower() in IMG_EXTS
    )
    os.makedirs(out_dir, exist_ok=True)
    best_dir = os.path.join(out_dir, "best_shots")
    if copy_images:
        if os.path.isdir(best_dir):
            import shutil
            shutil.rmtree(best_dir)
        os.makedirs(best_dir, exist_ok=True)

    obs_all: List[Observation] = []
    dropped: List[Observation] = []
    prev_gray: Optional[np.ndarray] = None
    prev_name = ""

    for idx, p in enumerate(paths, 1):
        name = os.path.basename(p)
        img = cv2.imread(p)
        if img is None:
            d = Observation(idx=idx, name=name, path=p)
            d.drop_reason = "read_error"
            dropped.append(d)
            continue
        if no_filter:
            # 直通模式：不做 OCR / 黄框 / 评分卡，里程用帧序号兜底，原样保留
            obs = Observation(idx=idx, name=name, path=p,
                              distance_m=float(idx), mileage_source="seq")
            obs_all.append(obs)
            continue
        md5 = content_md5(img)
        sharp, exposure, gray_small = compute_quality(img)

        # 像素级重复帧剔除（不过滤模式下跳过）
        if not no_filter and prev_gray is not None and roi_mad(gray_small, prev_gray) < dedup_mad:
            d = Observation(idx=idx, name=name, path=p, md5=md5,
                            gray_small=gray_small, sharpness=sharp)
            d.drop_reason = f"exact_dup"
            d.dup_of = prev_name
            dropped.append(d)
            continue
        prev_gray, prev_name = gray_small, name

        det = normalize_det(det_map.get(md5) or det_map.get(name) or {})
        boxes = clean_boxes(det["boxes"] or extract_yellow_boxes(img))
        main = max(boxes, key=box_area) if boxes else None
        # 里程与类别：det_json 优先；否则 OSD OCR（一次读里程+类别）；再否则帧序号兜底
        osd_mileage, osd_types = (None, [])
        if use_osd_mileage and (det["distance"] is None or not det["types"]):
            osd_mileage, osd_types = read_osd_meta(img)
        final_types = det["types"] or osd_types
        obs = Observation(
            idx=idx, name=name, path=p, md5=md5,
            distance_m=det["distance"], timestamp=det["timestamp"],
            boxes=boxes, defect_types=final_types,
            confidences=[det["conf"]] if det["conf"] else [],
            ref_type=final_types[0] if final_types else "",
            gray_small=gray_small, sharpness=sharp, exposure=exposure,
            main_box=main, box_area=box_area(main) if main else 0.0,
            box_conf=det["conf"],
        )
        if obs.distance_m is not None:
            obs.mileage_source = "det_json"
        elif osd_mileage is not None:
            obs.distance_m = osd_mileage
            obs.mileage_source = "osd"
        else:
            obs.distance_m = float(idx)
            obs.mileage_source = "seq"
        obs.coarse_score = coarse_score(obs)
        obs.card, obs.card_reasons, obs.card_score = score_card(obs)
        obs_all.append(obs)

    if not obs_all:
        return {
            "summary": {
                "total_images": len(paths), "unique_frames": 0, "defects": 0,
                "exact_duplicates": 0, "chain_merged": 0,
                "read_error": sum(1 for d in dropped if d.drop_reason == "read_error"),
                "compression_rate": 0.0, "drift_defects": 0, "no_filter": no_filter,
                "elapsed_seconds": round(time.perf_counter() - started, 2),
            },
            "defects": [],
            "dropped": [{"name": d.name, "reason": d.drop_reason,
                         "kept_ref": d.dup_of, "distance_m": d.distance_m}
                        for d in sorted(dropped, key=lambda x: x.idx)],
            "images": [],
        }

    if no_filter:
        # 不过滤模式：每帧自成一链，跳过里程链合并与择优丢弃
        chains = []
        for o in obs_all:
            ch = DefectChain(chain_id=len(chains) + 1, observations=[o],
                             start_m=o.distance_m, end_m=o.distance_m)
            o.chain_id = ch.chain_id
            chains.append(ch)
    else:
        # 只有相当比例帧拿到真实里程（OSD/det_json）时才启用里程引导，
        # 全靠帧序号兜底时里程无物理意义，不能据此放宽外观门。
        real_mileage_cnt = sum(1 for o in obs_all if o.mileage_source in ("det_json", "osd"))
        mileage_guide = real_mileage_cnt >= max(1, len(obs_all) // 2)
        chains = build_chains(obs_all, max_delta_m, max_appear, mileage_guide=mileage_guide)

    defects: List[Dict[str, Any]] = []
    images: List[Dict[str, Any]] = []
    for ch in chains:
        if no_filter:
            best = ch.observations[0]
            final_type, weights, drift = "未分类", {}, []
        else:
            best = pick_best(ch)
            for o in ch.observations:
                if o is not best:
                    o.drop_reason = f"chain_merged(D{ch.chain_id:02d})"
                    o.dup_of = best.name
                    dropped.append(o)
            final_type, weights, drift = converge_type(ch)
        ch.best, ch.final_type, ch.type_votes, ch.drift = best, final_type, weights, drift

        if copy_images:
            import shutil
            ext = os.path.splitext(best.name)[1]
            dst = f"defect_{ch.chain_id:02d}_{final_type}{ext}"
            shutil.copy2(best.path, os.path.join(best_dir, dst))
            with open(best.path, "rb") as fh:
                raw = fh.read()
            images.append({
                "defect_id": ch.chain_id, "name": dst,
                "content_type": "image/jpeg" if ext.lower() in {".jpg", ".jpeg"} else "image/png",
                "size": len(raw),
                "data_base64": base64.b64encode(raw).decode("ascii"),
            })

        defects.append({
            "defect_id": ch.chain_id,
            "final_type": final_type,
            "type_votes": weights,
            "drift": drift,
            "mileage_start": ch.start_m,
            "mileage_end": ch.end_m,
            "mileage_span": round(ch.mileage_span, 2),
            "mileage_source": ch.observations[0].mileage_source if ch.observations else "",
            "frame_count": len(ch.observations),
            "best_shot": {
                "name": best.name,
                "distance_m": best.distance_m,
                "coarse_score": round(best.coarse_score, 4),
                "card_score": round(best.card_score, 4),
                "card": {k: round(v, 3) for k, v in best.card.items()},
                "card_reasons": best.card_reasons,
            },
        })

    total = len(paths)
    n_defects = len(defects)
    summary = {
        "total_images": total,
        "unique_frames": len(obs_all),
        "defects": n_defects,
        "exact_duplicates": sum(1 for d in dropped if d.drop_reason.startswith("exact_dup")),
        "chain_merged": sum(1 for d in dropped if d.drop_reason.startswith("chain_merged")),
        "read_error": sum(1 for d in dropped if d.drop_reason == "read_error"),
        "compression_rate": round((1 - n_defects / total) * 100, 1) if total else 0.0,
        "drift_defects": sum(1 for d in defects if len(d["type_votes"]) > 1),
        "no_filter": no_filter,
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }
    dropped_rows = [
        {"name": d.name, "reason": d.drop_reason, "kept_ref": d.dup_of,
         "distance_m": d.distance_m}
        for d in sorted(dropped, key=lambda x: x.idx)
    ]
    return {
        "summary": summary,
        "defects": defects,
        "dropped": dropped_rows,
        "images": images,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="管道 CCTV 缺陷图片去重与 Best-Shot 筛选")
    ap.add_argument("--input", default=".", help="图片目录")
    ap.add_argument("--out", default="out", help="输出目录")
    ap.add_argument("--det-json", default=None, help="检测框/里程/类别 JSON")
    ap.add_argument("--max-delta-m", type=float, default=DEFAULT_MAX_DELTA_M)
    ap.add_argument("--max-appear", type=float, default=DEFAULT_MAX_APPEARANCE)
    ap.add_argument("--dedup-mad", type=float, default=DEFAULT_DEDUP_MAD)
    ap.add_argument("--no-copy", action="store_true")
    ap.add_argument("--no-osd-mileage", action="store_true",
                    help="关闭从图片 OSD 读取里程（默认开启，依赖 rapidocr-onnxruntime）")
    ap.add_argument("--no-filter", action="store_true",
                    help="不过滤任何图片：跳过像素重复剔除与链合并，每张可读图片各输出一张代表图")
    args = ap.parse_args()
    res = run_pipeline(
        input_dir=args.input, out_dir=args.out,
        det_json_path=args.det_json,
        max_delta_m=args.max_delta_m, max_appear=args.max_appear,
        dedup_mad=args.dedup_mad, copy_images=not args.no_copy,
        use_osd_mileage=not args.no_osd_mileage,
        no_filter=args.no_filter,
    )
    with open(os.path.join(args.out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    s = res["summary"]
    print("=" * 60)
    print(f"输入 {s['total_images']} 张 → 唯一 {s['unique_frames']} 帧 → "
          f"{s['defects']} 处缺陷（压缩率 {s['compression_rate']}%）")
    print(f"像素重复剔除 {s['exact_duplicates']} | 链内合并 {s['chain_merged']} | "
          f"类别漂移缺陷 {s['drift_defects']}")
    print(f"运行耗时 {s['elapsed_seconds']:.2f} 秒")
    for d in res["defects"]:
        print(f"  缺陷D{d['defect_id']:02d} [{d['final_type']}] "
              f"{d['frame_count']}帧 里程{d['mileage_start']}~{d['mileage_end']} "
              f"best={d['best_shot']['name']} card={d['best_shot']['card_score']}")
    print("=" * 60)


if __name__ == "__main__":
    main()
