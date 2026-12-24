"""记忆星图（3D 点云）布局引擎 —— 纯算法模块，不依赖 AstrBot，可独立单测。

布局约定：
- 每条**总结记忆** = 球体内一个点，球心是「记忆主人」头像
- 方向 = 语义：embedding 的 3D PCA 方向（语义相近的记忆方向相近）；无向量时用 id 的
  确定性哈希球面方向兜底；再混入少量哈希方向，避免语义簇边缘过密
- 半径 = 时间：越靠近球心越新，越靠外越久远（记忆年轮/星系感）；再加一点确定性抖动，
  避免所有记忆挤在同一层球壳上
- 点大小/亮度 = 显著度 / 稳定度（类脑字段，缺失时退化为重要度）
- 前端负责旋转、投影、绘制；本模块只产出数据，保证可测试、可复用

输出示例：
    {
      "projection": "pca3d" | "hash",
      "nodes": [{"id", "text", "ts", "age_days", "importance", "salience",
                 "stability", "access_count", "tags", "x", "y", "z",
                 "size", "brightness"}],
      "stats": {"total", "with_embedding", "shown", "newest_days",
                "oldest_days", "avg_importance"},
    }
"""
from __future__ import annotations

import hashlib
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from typing import Iterable

import numpy as np

# 球体半径范围：最近的记忆在 0.15，最久远的在 1.0（前端按画布大小缩放）
# 下限不用太大，否则球心会空出一大块（看起来"中间太稀"）
MIN_RADIUS = 0.15
MAX_RADIUS = 1.0
# 时间 → 半径的曲线：<1 会让多数记忆偏向外圈，这里取接近 1，让内外分布更均匀
TIME_GAMMA = 0.85
# 单次最多返回的节点数（按时间均匀抽样，避免一次传回上万条）
# 默认与 memory_limit=500 对齐，保证正常使用下所有总结记忆都能显示
MAX_NODES = 520
# 类脑字段缺失时的兜底稳定度（天）
DEFAULT_STABILITY = 8.0
# 球心半径下限，避免距离为 0 的点无法归一化
_EPS = 1e-8


def _normalize3(x: float, y: float, z: float) -> Tuple[float, float, float]:
    norm = math.sqrt(x * x + y * y + z * z) or 1.0
    return (x / norm, y / norm, z / norm)


def _unit_from_hash(text: str) -> Tuple[float, float, float]:
    """由字符串确定性地映射到单位球面上的一个方向（无 embedding 时的兜底）。"""
    digest = hashlib.sha1((text or "").encode("utf-8")).digest()
    z = (digest[0] / 255.0) * 2.0 - 1.0
    theta = (digest[1] / 255.0) * 2.0 * math.pi
    r = math.sqrt(max(0.0, 1.0 - z * z))
    return (r * math.cos(theta), z, r * math.sin(theta))


def _parse_float(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return v


def _importance(mem: dict) -> int:
    try:
        imp = int(mem.get("importance", 3) or 3)
    except (TypeError, ValueError):
        imp = 3
    return max(1, min(5, imp))


def _salience(mem: dict) -> float:
    try:
        sal = float(mem.get("salience", 0.0) or 0.0)
    except (TypeError, ValueError):
        sal = 0.0
    return max(0.0, min(1.0, sal))


def _stability(mem: dict) -> float:
    try:
        s = float(mem.get("stability", 0.0) or 0.0)
    except (TypeError, ValueError):
        s = 0.0
    if s <= 0:
        # 旧数据没有类脑字段：用重要度粗略代替「越重要越不容易忘」
        s = DEFAULT_STABILITY * (0.5 + _importance(mem) / 5.0)
    return s


def _access_count(mem: dict) -> int:
    try:
        n = int(mem.get("access_count", 0) or 0)
    except (TypeError, ValueError):
        n = 0
    return max(0, n)


def _extract_embeddings(memories: Sequence[dict]) -> Tuple[List[dict], List[List[float]]]:
    """筛出带「同维度 embedding」的记忆，返回 (命中的记忆, 向量列表)。"""
    items: List[dict] = []
    vectors: List[List[float]] = []
    dim: Optional[int] = None
    for mem in memories:
        if not isinstance(mem, dict):
            continue
        emb = mem.get("embedding")
        if not isinstance(emb, (list, tuple)) or len(emb) < 2:
            continue
        if dim is None:
            dim = len(emb)
        if len(emb) != dim:
            continue  # 维度不一致（换过 embedding 模型）→ 当作无向量处理
        try:
            vec = [float(x) for x in emb]
        except (TypeError, ValueError):
            continue
        items.append(mem)
        vectors.append(vec)
    return items, vectors


def _pca_directions(items: List[dict], vectors: List[List[float]]) -> Optional[Dict[str, Tuple[float, float, float]]]:
    """用 3 维 PCA 把 embedding 压成方向向量，返回 {记忆 id: 单位方向}。

    条目太少（<3）或数值异常时返回 None，由调用方退回哈希方向。
    """
    if len(items) < 3 or not vectors:
        return None
    try:
        mat = np.asarray(vectors, dtype=np.float64)
    except Exception:
        return None
    if mat.ndim != 2 or mat.shape[0] < 3:
        return None
    try:
        centered = mat - mat.mean(axis=0, keepdims=True)
        # 只用前三个主成分；SVD 比协方差特征分解更稳
        _u, _s, vt = np.linalg.svd(centered, full_matrices=False)
        comps = vt[:3]
        coords = centered @ comps.T  # (n, k)
    except Exception:
        return None
    if coords.shape[1] < 3:
        # 维度不足 3：用 0 补齐，保证每个点都有 3 个坐标
        pad = np.zeros((coords.shape[0], 3 - coords.shape[1]), dtype=np.float64)
        coords = np.concatenate([coords, pad], axis=1)
    directions: Dict[str, Tuple[float, float, float]] = {}
    for idx, mem in enumerate(items):
        mid = str(mem.get("id") or idx)
        x, y, z = (float(coords[idx, 0]), float(coords[idx, 1]), float(coords[idx, 2]))
        norm = math.sqrt(x * x + y * y + z * z)
        if norm < _EPS:
            directions[mid] = _unit_from_hash(mid)
        else:
            directions[mid] = (x / norm, y / norm, z / norm)
    return directions


def _time_radii(ages: Sequence[float], memory_ids: Sequence[str]) -> List[float]:
    """时间 → 球体半径：越久远越靠外；时间几乎相同时用哈希散开避免重叠。"""
    if not ages:
        return []
    max_age = max(ages)
    if max_age < 0.05:
        radii = []
        for mid in memory_ids:
            digest = hashlib.sha1((mid or "").encode("utf-8")).digest()
            frac = 0.25 + 0.5 * (digest[2] / 255.0)
            radii.append(MIN_RADIUS + (MAX_RADIUS - MIN_RADIUS) * frac)
        return radii
    span = MAX_RADIUS - MIN_RADIUS
    return [MIN_RADIUS + span * ((max(0.0, age) / max_age) ** TIME_GAMMA) for age in ages]


def build_star_map(memories: Iterable[dict], now: Optional[float] = None,
                   max_nodes: int = MAX_NODES) -> Dict[str, Any]:
    """把记忆列表布局成 3D 星图数据（见模块文档）。"""
    current = time.time() if now is None else float(now)
    summary: List[dict] = []
    for mem in memories or []:
        if not isinstance(mem, dict):
            continue
        if mem.get("type") != "summary":
            continue
        if mem.get("archived"):
            continue
        if not (mem.get("text") or "").strip():
            continue
        summary.append(mem)

    ids = [str(m.get("id") or f"m{i}") for i, m in enumerate(summary)]
    ts_list = [_parse_float(m.get("timestamp"), current) for m in summary]
    ages = [max(0.0, (current - ts) / 86400.0) for ts in ts_list]

    # ---- 语义方向 ----
    emb_items, vectors = _extract_embeddings(summary)
    directions = _pca_directions(emb_items, vectors) if emb_items else None
    projection = "pca3d" if directions else "hash"

    # ---- 时间半径 ----
    radii = _time_radii(ages, ids)

    nodes: List[Dict[str, Any]] = []
    for idx, mem in enumerate(summary):
        mid = ids[idx]
        if directions and mid in directions:
            dx, dy, dz = directions[mid]
        else:
            dx, dy, dz = _unit_from_hash(mid)
        # 混入一点确定性哈希方向：保留语义聚类，但把簇的硬边打散，避免局部过密
        hx, hy, hz = _unit_from_hash(mid + "|scatter")
        mix = 0.12
        dx, dy, dz = _normalize3(dx * (1 - mix) + hx * mix,
                                 dy * (1 - mix) + hy * mix,
                                 dz * (1 - mix) + hz * mix)
        radius = radii[idx] if idx < len(radii) else MAX_RADIUS
        # 半径上再叠一点确定性抖动，避免大量记忆挤在同一层球壳上
        digest_r = hashlib.sha1((mid + "|radius").encode("utf-8")).digest()
        radius += (digest_r[3] / 255.0 - 0.5) * 0.06
        radius = max(MIN_RADIUS, min(MAX_RADIUS, radius))
        importance = _importance(mem)
        salience = _salience(mem)
        stability = _stability(mem)
        imp_norm = (importance - 1) / 4.0
        tags = mem.get("tags") or []
        if not isinstance(tags, list):
            tags = []
        text = (mem.get("text") or "").strip()
        nodes.append({
            "id": mid,
            "text": text[:300] + ("…" if len(text) > 300 else ""),
            # 极坐标布局（前端旋转投影用）
            "x": round(dx * radius, 4),
            "y": round(dy * radius, 4),
            "z": round(dz * radius, 4),
            # 元数据
            "ts": round(ts_list[idx], 3),
            "age_days": round(ages[idx], 2),
            "importance": importance,
            "salience": round(salience, 3),
            "stability": round(stability, 2),
            "access_count": _access_count(mem),
            "tags": [str(t)[:24] for t in tags[:6]],
            "size": round(0.55 + 0.9 * imp_norm + 0.35 * salience, 3),
            "brightness": round(0.35 + 0.65 * min(1.0, stability / 45.0), 3),
        })

    total = len(nodes)
    shown = total
    if max_nodes and total > max_nodes:
        step = int(math.ceil(total / float(max_nodes)))
        nodes = nodes[::step][:max_nodes]
        shown = len(nodes)

    avg_imp = 0.0
    if summary:
        avg_imp = sum(_importance(m) for m in summary) / float(len(summary))
    stats = {
        "total": total,
        "shown": shown,
        "with_embedding": len(emb_items),
        "newest_days": round(min(ages), 1) if ages else 0.0,
        "oldest_days": round(max(ages), 1) if ages else 0.0,
        "avg_importance": round(avg_imp, 2) if summary else 0.0,
    }
    return {
        "projection": projection,
        "nodes": nodes,
        "stats": stats,
    }


def avatar_initial(scope_id: str) -> Dict[str, Any]:
    """由作用域生成球心头像占位：一个首字母 + 一个确定性色相。"""
    sid = str(scope_id or "")
    segment = sid.split(":")[-1] if ":" in sid else sid
    ch = ""
    for c in segment:
        if c.isalnum():
            ch = c.upper() if c.isascii() else c
            break
    if not ch:
        ch = "记"
    digest = hashlib.sha1(sid.encode("utf-8")).digest()
    hue = ((digest[3] << 8) | digest[4]) % 360
    return {"text": ch, "hue": hue}
