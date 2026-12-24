"""类脑记忆动力学 —— 纯算法模块（不依赖 AstrBot / 网络 / KV，可独立单元测试）。

设计文档：docs/brain-architecture.md

提供 6 组能力：
1. 记忆 schema v2 的向后兼容升级（旧数据补默认值，不改 KV 结构）
2. FSRS-lite 遗忘曲线：stability / retrievability / 成功提取强化（间隔效应）
3. 编码显著性 salience（新颖度 + 重要性 + 情绪唤醒）
4. 联想边 links：建边、Hebbian 强化、按时间衰减
5. 扩散激活 spreading activation（1~2 跳，带相关性护栏）
6. 工作记忆（激活余温）

所有函数都是"纯函数 + 就地修改 dict"，不持有全局状态；调用方（core.py）
负责加锁与持久化。
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

# 记忆条目 schema 版本（v1 = 旧版，v2 = 类脑字段）
SCHEMA_VERSION = 2

# ---- FSRS-lite 常量 ----
# 保持率：R(t, S) = (1 + FACTOR * t / S) ** DECAY
# 形如 FSRS-4.5：t=S 时约 90% 保持率，即 S 是"保持率降到 90% 所需天数"
FSRS_DECAY = -0.5
FSRS_FACTOR = 19.0 / 81.0
MIN_STABILITY = 0.05
MAX_STABILITY = 3650.0

# ---- 联想边常量 ----
LINK_TAU_DAYS = 30.0      # 边权时间衰减常数（天）
LINK_MIN_WEIGHT = 0.05    # 有效边权低于此值视为断开
LINK_DEFAULT_CAP = 8      # 每条记忆最多保存的边数

# ---- 工作记忆常量 ----
WM_MIN_ACT = 0.02         # 激活值低于此值的槽位直接丢弃
WM_ACTIVATE_GAIN = 0.55   # 每次被召回时激活值的增量（累积上限 1.0）


# =========================================================================
# 基础工具
# =========================================================================
def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    """把数值夹到 [low, high]。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = low
    if v != v:  # NaN
        return low
    return max(low, min(high, v))


def importance_norm(importance: Any) -> float:
    """把旧字段 importance(1~5) 归一化到 0~1；非法值按 3 处理。"""
    try:
        imp = float(importance)
    except (TypeError, ValueError):
        imp = 3.0
    return (max(1.0, min(5.0, imp)) - 1.0) / 4.0


def _as_time(value: Any, default: float) -> float:
    try:
        t = float(value)
    except (TypeError, ValueError):
        return default
    if t != t:  # NaN
        return default
    return t


# =========================================================================
# 1) schema 升级（向后兼容）
# =========================================================================
def upgrade_memory(mem: dict, now: Optional[float] = None) -> dict:
    """把单条 v1 记忆补成 v2 字段（就地修改并返回同一对象）。

    旧字段（id/text/type/timestamp/embedding/dialog_ids/importance/tags/
    narrative_time）全部保留，只补类脑字段的默认值；重复调用幂等。
    """
    if not isinstance(mem, dict):
        return mem
    try:
        if int(mem.get("schema_version", 1)) >= SCHEMA_VERSION:
            return mem
    except (TypeError, ValueError):
        pass

    current = time.time() if now is None else now
    imp = mem.get("importance", 3)
    imp_n = importance_norm(imp)

    mem["schema_version"] = SCHEMA_VERSION
    mem.setdefault("salience", round(0.45 * imp_n + 0.35 * 0.3, 4))
    mem.setdefault("arousal", 0.0)
    mem.setdefault("valence", 0.0)
    try:
        stability = float(mem.get("stability") or 0.0)
    except (TypeError, ValueError):
        stability = 0.0
    if stability <= 0:
        mem["stability"] = round(initial_stability(imp_n, float(mem.get("salience") or 0.0)), 4)
    mem.setdefault("difficulty", 0.3)
    last_access = _as_time(mem.get("last_access"), _as_time(mem.get("timestamp"), current))
    mem["last_access"] = last_access
    try:
        mem["access_count"] = int(mem.get("access_count") or 0)
    except (TypeError, ValueError):
        mem["access_count"] = 0
    try:
        mem["evidence_count"] = max(1, int(mem.get("evidence_count") or 1))
    except (TypeError, ValueError):
        mem["evidence_count"] = 1
    mem.setdefault("links", [])
    mem.setdefault("consolidated", True)
    mem.setdefault("source", "user" if mem.get("type") == "raw" else "summary")
    mem.setdefault("confidence", 0.9 if mem.get("type") == "raw" else 0.75)
    mem.setdefault("entities", list(mem.get("tags") or []))
    mem.setdefault("revisions", [])
    return mem


def upgrade_memories(memories: Iterable[dict], now: Optional[float] = None) -> int:
    """批量升级，返回被升级的条数。"""
    upgraded = 0
    for mem in memories or []:
        if not isinstance(mem, dict):
            continue
        try:
            if int(mem.get("schema_version", 1)) < SCHEMA_VERSION:
                upgrade_memory(mem, now)
                upgraded += 1
        except (TypeError, ValueError):
            upgrade_memory(mem, now)
            upgraded += 1
    return upgraded


# =========================================================================
# 2) 遗忘曲线（FSRS-lite）
# =========================================================================
def retrievability(age_days: float, stability: float) -> float:
    """t 天后的可提取概率 R∈(0,1]；stability 是"保持率约 90%"的时间尺度（天）。"""
    t = max(0.0, float(age_days or 0.0))
    s = float(stability or 0.0)
    if s <= 0:
        s = MIN_STABILITY
    s = min(MAX_STABILITY, max(MIN_STABILITY, s))
    return float((1.0 + FSRS_FACTOR * t / s) ** FSRS_DECAY)


def initial_stability(imp_norm: float, salience: float, arousal: float = 0.0) -> float:
    """新记忆的初始稳定性（天）：重要 / 显著 / 高唤醒 → 更牢。"""
    return float(1.0 + 4.0 * clamp(imp_norm) + 3.0 * clamp(salience) + 2.0 * clamp(arousal))


def reinforce_stability(stability: float, r: float, boost: float = 0.35,
                        arousal: float = 0.0) -> float:
    """成功提取后的稳定性强化（间隔效应）：越费力想起（R 越低），强化越大。"""
    s = max(MIN_STABILITY, float(stability or MIN_STABILITY))
    gain = max(0.0, float(boost or 0.0))
    grown = s * (1.0 + gain * (1.0 - clamp(r)) * (1.0 + clamp(arousal)))
    return float(min(MAX_STABILITY, max(MIN_STABILITY, grown)))


def recency_factor(mem: dict, now: Optional[float] = None, model: str = "fsrs",
                   lam: float = 0.02) -> float:
    """记忆的"新鲜度/可提取性"因子（0~1）。

    - model="exp"  ：旧行为 exp(-λ·age_days)，只依赖时间
    - model="fsrs" ：R(age, stability)，被反复成功提取过的记忆更牢
    没有 embedding/stability 的旧数据自动回退到 exp。
    """
    current = time.time() if now is None else now
    ts = _as_time(mem.get("timestamp"), current)
    age_days = max(0.0, (current - ts) / 86400.0)
    if str(model or "").lower() != "fsrs":
        try:
            lam_v = float(lam)
        except (TypeError, ValueError):
            lam_v = 0.02
        return float(math.exp(-max(0.0, lam_v) * age_days))
    try:
        stability = float(mem.get("stability") or 0.0)
    except (TypeError, ValueError):
        stability = 0.0
    if stability <= 0:
        try:
            lam_v = float(lam)
        except (TypeError, ValueError):
            lam_v = 0.02
        return float(math.exp(-max(0.0, lam_v) * age_days))
    return retrievability(age_days, stability)


# =========================================================================
# 3) 编码显著性
# =========================================================================
def compute_salience(importance: Any, max_sim: float = 0.0, arousal: float = 0.0,
                     arousal_weight: float = 0.20) -> float:
    """编码时的显著性 0~1。

    salience = 0.45×重要性 + 0.35×新颖度 + 唤醒权重×情绪唤醒
      · 新颖度 = 1 - 与既有记忆的最大余弦（越不像旧记忆越值得记）
      · 唤醒度：强情绪事件（杏仁核模块启用后由 LLM/规则给出真实值）
      · 关闭杏仁核时传 arousal=0、arousal_weight=0，完全回退旧公式
    """
    novelty = 1.0 - clamp(max_sim)
    try:
        w = float(arousal_weight)
    except (TypeError, ValueError):
        w = 0.20
    w = max(0.0, min(0.4, w))
    return clamp(0.45 * importance_norm(importance)
                 + 0.35 * novelty
                 + w * clamp(arousal))


# =========================================================================
# 3.5) 杏仁核：情绪唤醒 / 效价（无 LLM 时的规则兜底）
# =========================================================================
_EMO_POSITIVE = (
    "开心", "高兴", "喜欢", "爱", "幸福", "惊喜", "激动", "期待", "满意",
    "感动", "骄傲", "放心", "温暖", "好玩", "漂亮", "好吃", "顺利", "成功",
    "赞", "爽", "快乐", "安心", "轻松", "兴奋", "甜",
)
_EMO_NEGATIVE = (
    "难过", "伤心", "痛苦", "生气", "愤怒", "讨厌", "害怕", "恐惧", "焦虑",
    "担心", "压力", "累", "崩溃", "失望", "孤独", "委屈", "烦", "痛", "哭",
    "失败", "糟糕", "恶心", "吵架", "分手", "去世", "生病", "手术", "失眠",
)
_EMO_HIGH_AROUSAL = (
    "特别", "非常", "超级", "极其", "太", "真的", "！！", "!!!", "哭",
    "崩溃", "气死", "激动", "害怕", "惊喜", "愤怒", "吵架", "分手",
    "去世", "手术", "表白", "结婚", "生孩子", "获奖", "升职", "面试",
    "考试", "紧张", "恐惧", "痛苦",
)


def estimate_emotion(text: str) -> Tuple[float, float]:
    """从文本粗估（arousal 0~1, valence -1~1）。

    杏仁核的规则兜底：LLM 总结没给出情绪字段时使用；纯函数、可单测。
    """
    t = str(text or "").strip()
    if not t:
        return 0.0, 0.0
    low = t.lower()
    pos = sum(low.count(w) for w in _EMO_POSITIVE)
    neg = sum(low.count(w) for w in _EMO_NEGATIVE)
    high = sum(low.count(w) for w in _EMO_HIGH_AROUSAL)
    marks = t.count("!") + t.count("！")
    arousal = 0.18 * (pos + neg) + 0.12 * high + 0.07 * min(6, marks)
    if neg > pos:
        arousal += 0.06  # 负性偏差：坏消息通常更唤醒
    arousal = max(0.0, min(1.0, arousal))
    valence = 0.0 if (pos + neg) == 0 else (pos - neg) / float(pos + neg)
    return round(arousal, 4), round(max(-1.0, min(1.0, valence)), 4)


# =========================================================================
# 3.6) 神经调质（慢状态）：压力 / 亲近
# =========================================================================
def hormone_default(now: Optional[float] = None) -> dict:
    return {"stress": 0.0, "bond": 0.0, "updated_at": time.time() if now is None else float(now)}


def _decay_value(value: float, hours: float, half_life_hours: float) -> float:
    try:
        v = max(0.0, min(1.0, float(value or 0.0)))
        hours = max(0.0, float(hours or 0.0))
        hl = float(half_life_hours or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if hl <= 0 or hours <= 0 or v <= 0:
        return v
    return max(0.0, min(1.0, v * (0.5 ** (hours / hl))))


def decay_hormones(state: dict, now: Optional[float] = None,
                   stress_half_life_hours: float = 6.0,
                   bond_half_life_hours: float = 48.0) -> dict:
    """把压力/亲近按半衰期衰减到 now，返回新 state（不改原 dict）。"""
    current = time.time() if now is None else float(now)
    src = state if isinstance(state, dict) else {}
    try:
        updated = float(src.get("updated_at") or current)
    except (TypeError, ValueError):
        updated = current
    hours = max(0.0, (current - updated) / 3600.0)
    return {
        "stress": round(_decay_value(src.get("stress", 0.0), hours, stress_half_life_hours), 4),
        "bond": round(_decay_value(src.get("bond", 0.0), hours, bond_half_life_hours), 4),
        "updated_at": current,
    }


def update_hormones(state: dict, arousal: float, valence: float,
                    now: Optional[float] = None,
                    stress_gain: float = 0.35, bond_gain: float = 0.25) -> dict:
    """用一条记忆的情绪事件更新慢状态。

    · 负性高唤醒 → 压力上升（坏消息/冲突/崩溃）
    · 正性高唤醒 → 亲近上升（感动/开心/被陪伴）
    """
    current = time.time() if now is None else float(now)
    cur = decay_hormones(state, current)
    try:
        a = max(0.0, min(1.0, float(arousal or 0.0)))
    except (TypeError, ValueError):
        a = 0.0
    try:
        v = max(-1.0, min(1.0, float(valence or 0.0)))
    except (TypeError, ValueError):
        v = 0.0
    stress = cur["stress"] + max(0.0, stress_gain) * a * max(0.0, -v)
    bond = cur["bond"] + max(0.0, bond_gain) * a * max(0.0, v)
    cur["stress"] = round(max(0.0, min(1.0, stress)), 4)
    cur["bond"] = round(max(0.0, min(1.0, bond)), 4)
    cur["updated_at"] = current
    return cur


def hormone_score_multiplier(state: dict, mem: dict, weight: float = 0.12) -> float:
    """检索时的慢状态加权：压力偏向负性记忆，亲近偏向正性记忆。"""
    try:
        w = max(0.0, min(0.3, float(weight or 0.0)))
    except (TypeError, ValueError):
        w = 0.0
    if w <= 0 or not isinstance(state, dict) or not isinstance(mem, dict):
        return 1.0
    try:
        stress = max(0.0, min(1.0, float(state.get("stress") or 0.0)))
        bond = max(0.0, min(1.0, float(state.get("bond") or 0.0)))
        arousal = max(0.0, min(1.0, float(mem.get("arousal") or 0.0)))
        valence = max(-1.0, min(1.0, float(mem.get("valence") or 0.0)))
    except (TypeError, ValueError):
        return 1.0
    boost = (stress * arousal * max(0.0, -valence)
             + bond * arousal * max(0.0, valence))
    return max(0.85, min(1.15, 1.0 + w * boost))


# =========================================================================
# 4) 联想边
# =========================================================================
def link_effective_weight(link: dict, now: Optional[float] = None,
                          tau_days: float = LINK_TAU_DAYS) -> float:
    """边权的时间衰减：w(t) = w0 · exp(-age/τ)。"""
    if not isinstance(link, dict):
        return 0.0
    current = time.time() if now is None else now
    try:
        w = float(link.get("w") or 0.0)
    except (TypeError, ValueError):
        w = 0.0
    last = _as_time(link.get("last"), current)
    age_days = max(0.0, (current - last) / 86400.0)
    try:
        tau = float(tau_days)
    except (TypeError, ValueError):
        tau = LINK_TAU_DAYS
    if tau <= 0:
        tau = LINK_TAU_DAYS
    return max(0.0, w * math.exp(-age_days / tau))


def add_link(mem: dict, target_id: str, weight: float, kind: str = "semantic",
             now: Optional[float] = None, cap: int = LINK_DEFAULT_CAP) -> Optional[dict]:
    """给 mem 增加（或强化）一条指向 target_id 的边。返回边对象。

    同一目标只保留一条边（取较大权重）；总边数超 cap 时淘汰最弱的一条。
    """
    if not isinstance(mem, dict) or not target_id:
        return None
    current = time.time() if now is None else now
    links = mem.get("links")
    if not isinstance(links, list):
        links = []
        mem["links"] = links
    try:
        w = clamp(weight)
    except (TypeError, ValueError):
        w = 0.0
    for link in links:
        if isinstance(link, dict) and link.get("to") == target_id:
            link["w"] = round(max(float(link.get("w") or 0.0), w), 4)
            link["last"] = current
            if kind:
                link["kind"] = kind
            return link
    try:
        cap_v = max(1, int(cap))
    except (TypeError, ValueError):
        cap_v = LINK_DEFAULT_CAP
    if len(links) >= cap_v:
        links.sort(key=lambda x: float((x or {}).get("w") or 0.0))
        links.pop(0)
    entry = {"to": target_id, "w": round(w, 4), "kind": kind or "semantic", "last": current}
    links.append(entry)
    return entry


def cosine_scores(embedding: Any, memories: Iterable[dict]) -> List[Tuple[dict, float]]:
    """计算 embedding 与每条记忆的余弦相似度，按降序返回 [(mem, sim)]。

    兼容未归一化的旧向量（自动除模长）；跳过无 embedding 的条目。
    """
    if embedding is None:
        return []
    items: List[dict] = []
    vecs: List[Any] = []
    for mem in memories or []:
        if not isinstance(mem, dict):
            continue
        emb = mem.get("embedding")
        if emb is None:
            continue
        items.append(mem)
        vecs.append(emb)
    if not items:
        return []
    try:
        query = np.asarray(embedding, dtype=np.float32).reshape(-1)
        mat = np.asarray(vecs, dtype=np.float32)
        if mat.ndim != 2 or mat.shape[1] != query.shape[0]:
            return []
        q_norm = float(np.linalg.norm(query))
        if q_norm <= 0:
            return []
        row_norms = np.linalg.norm(mat, axis=1)
        safe = np.where(row_norms > 0, row_norms, 1.0)
        sims = (mat @ query) / (safe * q_norm)
    except Exception:
        return []
    pairs = [(items[i], float(sims[i])) for i in range(len(items))]
    pairs.sort(key=lambda x: x[1], reverse=True)
    return pairs


def connect_memory(new_mem: dict, memories: Sequence[dict],
                   sims: Optional[Sequence[Tuple[dict, float]]] = None,
                   threshold: float = 0.55, top_n: int = 3,
                   cap: int = LINK_DEFAULT_CAP,
                   now: Optional[float] = None) -> int:
    """给新记忆建立联想边（双向），返回建立的边数。

    - 语义边：与最相似的 top_n 条既有记忆（相似度 ≥ threshold）双向连接
    - 实体边：与新记忆共享 tag 的既有记忆（最多 3 条）弱连接
    """
    if not isinstance(new_mem, dict):
        return 0
    new_id = new_mem.get("id")
    if not new_id:
        return 0
    current = time.time() if now is None else now
    added = 0

    pairs = list(sims) if sims is not None else cosine_scores(new_mem.get("embedding"), memories)
    for mem, sim in pairs[:max(0, int(top_n))]:
        if not isinstance(mem, dict) or not mem.get("id") or mem.get("id") == new_id:
            continue
        if float(sim) < float(threshold):
            break
        add_link(new_mem, mem["id"], float(sim), "semantic", current, cap)
        add_link(mem, new_id, float(sim), "semantic", current, cap)
        added += 1

    new_tags = set(new_mem.get("tags") or [])
    if new_tags:
        entity_links = 0
        for mem in memories:
            if entity_links >= 3:
                break
            if not isinstance(mem, dict) or not mem.get("id") or mem.get("id") == new_id:
                continue
            if new_tags & set(mem.get("tags") or []):
                add_link(new_mem, mem["id"], 0.4, "entity", current, cap)
                add_link(mem, new_id, 0.4, "entity", current, cap)
                entity_links += 1
                added += 1
    return added


def hebbian_strengthen(mem: dict, other_id: str, delta: float = 0.05,
                       now: Optional[float] = None, cap: int = LINK_DEFAULT_CAP) -> bool:
    """Hebbian：两个记忆一起被召回 → 它们之间的连接增强。

    已有边：w += δ·(1-w)（渐近 1）；没有边则新建一条弱连接（kind=corecall）。
    """
    if not isinstance(mem, dict) or not other_id:
        return False
    current = time.time() if now is None else now
    links = mem.get("links")
    if isinstance(links, list):
        for link in links:
            if isinstance(link, dict) and link.get("to") == other_id:
                try:
                    w = float(link.get("w") or 0.0)
                except (TypeError, ValueError):
                    w = 0.0
                link["w"] = round(min(1.0, w + max(0.0, float(delta)) * (1.0 - w)), 4)
                link["last"] = current
                return True
    add_link(mem, other_id, 0.10, "corecall", current, cap)
    return True


def prune_links(mem: dict, now: Optional[float] = None,
                tau_days: float = LINK_TAU_DAYS,
                min_weight: float = LINK_MIN_WEIGHT) -> int:
    """删除时间衰减后已低于 min_weight 的边，返回删除数量。"""
    if not isinstance(mem, dict):
        return 0
    links = mem.get("links")
    if not isinstance(links, list) or not links:
        return 0
    kept = [l for l in links
            if isinstance(l, dict) and link_effective_weight(l, now, tau_days) >= min_weight]
    removed = len(links) - len(kept)
    if removed:
        mem["links"] = kept
    return removed


# =========================================================================
# 5) 扩散激活
# =========================================================================
def spread_activation(seed_scores: Dict[str, float],
                      by_id: Dict[str, dict],
                      sim_map: Optional[Dict[str, float]] = None,
                      hops: int = 2,
                      decay: float = 0.5,
                      max_nodes: int = 120,
                      guard: float = 0.0,
                      now: Optional[float] = None,
                      min_weight: float = LINK_MIN_WEIGHT
                      ) -> Tuple[Dict[str, float], Dict[str, str]]:
    """从种子记忆出发沿联想边扩散激活。

    返回 (act, via)：
      act[id] = 激活值（种子的激活值 = 传入的分数）
      via[id] = "vector"（向量命中）/ "wm"（工作记忆）/ 父记忆 id（联想命中）

    guard：联想节点的向量相似度下限（防止"联想过远"变成跑题）。
    """
    current = time.time() if now is None else now
    act: Dict[str, float] = {}
    via: Dict[str, str] = {}

    seeds: Dict[str, float] = {}
    for mid, score in (seed_scores or {}).items():
        if not mid:
            continue
        try:
            s = float(score)
        except (TypeError, ValueError):
            continue
        if s <= 0:
            continue
        seeds[str(mid)] = s

    for mid, s in seeds.items():
        act[mid] = s
        via[mid] = "vector"

    frontier: Dict[str, float] = dict(seeds)
    try:
        hop_count = max(1, int(hops))
    except (TypeError, ValueError):
        hop_count = 2
    try:
        decay_v = clamp(decay, 0.0, 1.0)
    except (TypeError, ValueError):
        decay_v = 0.5
    try:
        node_cap = max(2, int(max_nodes))
    except (TypeError, ValueError):
        node_cap = 120

    for _hop in range(hop_count):
        next_frontier: Dict[str, float] = {}
        next_parent: Dict[str, str] = {}
        for mid, a in frontier.items():
            mem = by_id.get(mid)
            if not isinstance(mem, dict):
                continue
            links = mem.get("links")
            if not isinstance(links, list):
                continue
            for link in links:
                if not isinstance(link, dict):
                    continue
                tid = link.get("to")
                if not tid or tid not in by_id:
                    continue
                if guard > 0 and float(sim_map.get(tid, 0.0) if sim_map else 0.0) < guard:
                    continue
                w = link_effective_weight(link, current)
                if w < min_weight:
                    continue
                val = a * w * decay_v
                if val <= 0:
                    continue
                if val > next_frontier.get(tid, 0.0):
                    next_frontier[tid] = val
                    next_parent[tid] = mid
        if not next_frontier:
            break
        for tid, val in next_frontier.items():
            if tid in act:
                # 已激活节点：小幅累加，避免环路无限放大
                act[tid] = min(1.0, act[tid] + val * 0.5)
            else:
                act[tid] = val
                via[tid] = next_parent.get(tid, "vector")
        frontier = next_frontier
        if len(act) >= node_cap:
            break

    if len(act) > node_cap:
        keep = sorted(act.items(), key=lambda kv: kv[1], reverse=True)[:node_cap]
        act = dict(keep)
        via = {k: via.get(k, "vector") for k in act}
    return act, via


def boost_scores(scored: Sequence[Tuple[dict, float]],
                 act: Dict[str, float],
                 gain: float = 0.25) -> List[Tuple[dict, float]]:
    """把激活值折算成检索分加成：score' = score × (1 + gain × 归一化激活)。"""
    if not scored or not act:
        return list(scored)
    try:
        gain_v = max(0.0, float(gain))
    except (TypeError, ValueError):
        gain_v = 0.25
    max_act = max(float(v) for v in act.values() if isinstance(v, (int, float)))
    if max_act <= 0:
        return list(scored)
    out: List[Tuple[dict, float]] = []
    for mem, score in scored:
        mid = mem.get("id") if isinstance(mem, dict) else None
        a = float(act.get(mid, 0.0)) / max_act
        try:
            s = float(score)
        except (TypeError, ValueError):
            s = 0.0
        out.append((mem, s * (1.0 + gain_v * a)))
    return out


# =========================================================================
# 6) 工作记忆
# =========================================================================
def wm_decay(items: Iterable[dict], now: float, tau_minutes: float = 10.0) -> List[dict]:
    """工作记忆槽位的指数衰减：act ← act·exp(-Δt/τ)，丢弃低于阈值的槽位。"""
    try:
        tau = max(60.0, float(tau_minutes) * 60.0)
    except (TypeError, ValueError):
        tau = 600.0
    alive: List[dict] = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        last = _as_time(it.get("ts"), now)
        act = float(it.get("act") or 0.0)
        if now > last:
            act *= math.exp(-(now - last) / tau)
        if act >= WM_MIN_ACT:
            # 注意：ts 更新为 now——act 已经是"截至 now"的值，否则下一轮会重复衰减
            alive.append({"id": it["id"], "act": round(act, 4), "ts": now})
    return alive


def wm_activate(items: Sequence[dict], ids: Iterable[str], now: float,
                capacity: int = 4) -> List[dict]:
    """本轮被召回的记忆进入工作记忆（激活值累积），并按容量淘汰最低激活项。"""
    try:
        cap = max(1, int(capacity))
    except (TypeError, ValueError):
        cap = 4
    slots: Dict[str, dict] = {}
    for it in items or []:
        if isinstance(it, dict) and it.get("id"):
            slots[it["id"]] = {"id": it["id"], "act": float(it.get("act") or 0.0),
                               "ts": _as_time(it.get("ts"), now)}
    for mid in ids or []:
        if not mid:
            continue
        mid = str(mid)
        slot = slots.get(mid)
        if slot is None:
            slot = {"id": mid, "act": 0.0, "ts": now}
            slots[mid] = slot
        slot["act"] = min(1.0, float(slot.get("act") or 0.0) + WM_ACTIVATE_GAIN)
        slot["ts"] = now
        slot["fresh"] = True
    # 激活值相同时：本轮刚被召回的（fresh）优先，其次时间更新的优先
    ordered = sorted(slots.values(),
                     key=lambda x: (float(x.get("act") or 0.0),
                                    1.0 if x.get("fresh") else 0.0,
                                    float(x.get("ts") or 0.0)),
                     reverse=True)
    return [{"id": s["id"], "act": s["act"], "ts": s["ts"]} for s in ordered[:cap]]
