# -*- coding: utf-8 -*-
"""睡眠式记忆巩固（纯算法，可独立单测）。

不删除数据：
- 近重复总结记忆合并（保留信息量最大的一条，其余字段并入）
- 长期不用的低价值记忆标记 archived（仍保留，可恢复）
- 高重要性 / 含敏感关键词 / 常被召回的记忆不会被归档

只使用现有 embedding，不额外调用 LLM/Embedding。
"""
from __future__ import annotations

import copy
import math
from typing import Any, Dict, List, Tuple

import numpy as np

# 这些内容默认不自动归档（重要事实/关系/健康信息）
PROTECTED_KEYWORDS = (
    "姓名", "名字", "生日", "出生", "电话", "手机", "住址", "地址",
    "身份证", "邮箱", "密码", "银行卡", "账号",
    "家人", "父母", "爸爸", "妈妈", "儿子", "女儿", "孩子", "伴侣",
    "宠物", "猫", "狗", "纪念日", "结婚", "离婚", "去世", "手术", "怀孕", "过敏",
)


def _float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def is_protected(mem: dict, protect_importance: int = 4) -> bool:
    if not isinstance(mem, dict):
        return True
    if mem.get("archived"):
        return True
    if mem.get("raw_memory") or mem.get("always_inject"):
        return True
    try:
        if int(mem.get("importance", 3)) >= int(protect_importance):
            return True
    except (TypeError, ValueError):
        pass
    text = str(mem.get("text") or "")
    return any(k in text for k in PROTECTED_KEYWORDS)


def _normalized_vectors(memories: List[dict]) -> Tuple[List[int], np.ndarray]:
    parsed = []
    dims: Dict[int, int] = {}
    for i, m in enumerate(memories):
        if not isinstance(m, dict):
            continue
        if m.get("type") != "summary" or m.get("archived"):
            continue
        emb = m.get("embedding")
        if not isinstance(emb, (list, tuple)) or not emb:
            continue
        try:
            arr = np.asarray([float(x) for x in emb], dtype=np.float64)
        except (TypeError, ValueError):
            continue
        n = float(np.linalg.norm(arr))
        if n <= 0 or not np.isfinite(n):
            continue
        parsed.append((i, arr / n))
        dims[len(arr)] = dims.get(len(arr), 0) + 1
    if len(parsed) < 2 or not dims:
        return [], np.zeros((0, 0), dtype=np.float64)
    # 同一作用域可能混有旧 embedding 模型的不同维度；只处理占比最高的维度，
    # 避免 np.vstack 直接抛错导致整次睡眠整理失败。
    target_dim = max(dims, key=lambda d: dims[d])
    idx = [i for i, arr in parsed if len(arr) == target_dim]
    vecs = [arr for _i, arr in parsed if len(arr) == target_dim]
    if len(idx) < 2:
        return [], np.zeros((0, 0), dtype=np.float64)
    return idx, np.vstack(vecs)


def cluster_duplicates(memories: List[dict], threshold: float = 0.94) -> List[List[int]]:
    """返回近重复簇（元素是 memories 的下标）；相似度用归一化点积。"""
    try:
        thr = max(0.5, min(0.999, float(threshold)))
    except (TypeError, ValueError):
        thr = 0.94
    idx, mat = _normalized_vectors(memories)
    if not idx:
        return []
    sims = mat @ mat.T
    parent = list(range(len(memories)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for a in range(len(idx)):
        for b in range(a + 1, len(idx)):
            if float(sims[a, b]) >= thr:
                union(idx[a], idx[b])

    buckets: Dict[int, List[int]] = {}
    for i in idx:
        buckets.setdefault(find(i), []).append(i)
    return [v for v in buckets.values() if len(v) > 1]


def _merge_links(cluster: List[dict]) -> List[dict]:
    best: Dict[str, dict] = {}
    for m in cluster:
        for link in (m.get("links") or []):
            if not isinstance(link, dict):
                continue
            to = str(link.get("to") or "")
            if not to:
                continue
            w = _float(link.get("w"))
            if to not in best or w > _float(best[to].get("w")):
                best[to] = {
                    "to": to, "w": w,
                    "last": max(_float(best.get(to, {}).get("last")), _float(link.get("last"))),
                }
    return sorted(best.values(), key=lambda x: _float(x.get("w")), reverse=True)


def merge_cluster(cluster: List[dict], now: float, protect_importance: int = 4) -> dict:
    """把一簇近重复记忆合并成一条；保留信息量最大/最重要的那条。"""
    def rank(m: dict) -> tuple:
        return (
            1 if is_protected(m, protect_importance) else 0,
            int(m.get("importance", 3) or 3),
            len(str(m.get("text") or "")),
            _float(m.get("timestamp")),
        )

    canonical = max(cluster, key=rank)
    out = copy.deepcopy(canonical)
    ids = [str(m.get("id") or "") for m in cluster if m.get("id")]
    others = [m for m in cluster if m is not canonical]

    tags = []
    dialog_ids = []
    for m in cluster:
        for t in (m.get("tags") or []):
            if isinstance(t, str) and t not in tags:
                tags.append(t)
        for d in (m.get("dialog_ids") or []):
            if isinstance(d, str) and d not in dialog_ids:
                dialog_ids.append(d)

    out["tags"] = tags
    out["dialog_ids"] = dialog_ids
    drop_links = {i for i in ids if i and i != out.get("id")}
    out["links"] = [l for l in _merge_links(cluster) if l.get("to") not in drop_links]
    out["importance"] = max(int(m.get("importance", 3) or 3) for m in cluster)
    out["salience"] = max(_float(m.get("salience")) for m in cluster)
    out["stability"] = max(_float(m.get("stability")) for m in cluster)
    out["access_count"] = sum(int(_float(m.get("access_count"))) for m in cluster)
    out["evidence_count"] = sum(int(_float(m.get("evidence_count") or 1)) for m in cluster)
    out["arousal"] = max(_float(m.get("arousal")) for m in cluster)
    out["last_access"] = max(_float(m.get("last_access")) for m in cluster)
    out["timestamp"] = max(_float(m.get("timestamp")) for m in cluster)
    # 保留簇内各条的修订历史，再追加本次合并记录；不丢历史，只截断长度
    old_revisions = []
    for m in cluster:
        for rev in (m.get("revisions") or []):
            if isinstance(rev, dict):
                old_revisions.append(rev)
    out["revisions"] = old_revisions[-19:]
    out["revisions"].append({
        "at": now, "kind": "sleep_merge",
        "merged_ids": [i for i in ids if i != out.get("id")][:50],
        "merged_texts": [
            {"id": str(m.get("id") or ""), "text": str(m.get("text") or "")[:500]}
            for m in others[:10]
        ],
        "count": len(cluster),
    })
    out["revisions"] = out["revisions"][-20:]
    old_merged_from = []
    for m in cluster:
        for x in (m.get("merged_from") or []):
            if isinstance(x, str) and x not in old_merged_from:
                old_merged_from.append(x)
    out["merged_from"] = (old_merged_from
                          + [i for i in ids if i != out.get("id")])[-50:]
    out["consolidated"] = True
    # 如果 canonical 恰好没有向量（曾经嵌入失败），借用同簇里可用的向量，
    # 避免合并后这条记忆永远无法参与语义检索。
    if not out.get("embedding"):
        for m in others:
            if m.get("embedding"):
                out["embedding"] = m["embedding"]
                out.pop("_embed_failed", None)
                break
    for key in ("narrative_time", "narrative_date", "narrative_at", "narrative_mode"):
        if not out.get(key):
            for m in others:
                if m.get(key):
                    out[key] = m[key]
                    break
    return out


def archive_candidates(memories: List[dict], now: float, archive_days: int,
                       protect_importance: int = 4) -> List[str]:
    """挑选可归档的低价值记忆 id（不修改原列表）。"""
    try:
        days = max(1, int(archive_days))
    except (TypeError, ValueError):
        days = 120
    candidates = []
    for m in memories:
        if not isinstance(m, dict) or m.get("type") != "summary" or m.get("archived"):
            continue
        if is_protected(m, protect_importance):
            continue
        age_days = max(0.0, (now - _float(m.get("timestamp"), now)) / 86400.0)
        if age_days < days:
            continue
        if _float(m.get("access_count")) > 0:
            continue
        if _float(m.get("salience")) >= 0.3:
            continue
        candidates.append(m)
    candidates.sort(key=lambda m: (_float(m.get("salience")), _float(m.get("timestamp"))))
    # 单次最多归档 10%，避免一次清掉太多
    cap = max(1, min(20, len(memories) // 10))
    return [str(m.get("id")) for m in candidates[:cap] if m.get("id")]


def _remap_links(memories: List[dict], alias: Dict[str, str]) -> None:
    """把指向被合并记忆的链接改指到 canonical，避免悬空边。"""
    if not alias:
        return
    for m in memories:
        if not isinstance(m, dict):
            continue
        links = []
        seen: Dict[str, dict] = {}
        for link in (m.get("links") or []):
            if not isinstance(link, dict):
                continue
            to = str(link.get("to") or "")
            if not to:
                continue
            # alias 可能有多级（理论上不会，但防御一下）
            for _ in range(4):
                nxt = alias.get(to)
                if not nxt or nxt == to:
                    break
                to = nxt
            if to == str(m.get("id") or ""):
                continue
            w = _float(link.get("w"))
            last = _float(link.get("last"))
            if to not in seen or w > _float(seen[to].get("w")):
                seen[to] = {"to": to, "w": w, "last": last}
        links = sorted(seen.values(), key=lambda x: _float(x.get("w")), reverse=True)
        m["links"] = links[:64]


def consolidate(memories: List[dict], now: float, duplicate_threshold: float = 0.94,
                archive_days: int = 120, protect_importance: int = 4) -> Tuple[List[dict], dict]:
    """执行一次睡眠巩固，返回 (新记忆列表, 报告)；不修改输入列表。"""
    work = [copy.deepcopy(m) if isinstance(m, dict) else m for m in memories]
    before = len(work)
    merged_away = 0
    merged_clusters = 0
    merged_ids: List[str] = []
    alias: Dict[str, str] = {}

    # 先按 id 固化簇：合并会重建 work，若继续用旧下标会指向错位记忆
    raw_clusters = cluster_duplicates(work, duplicate_threshold)
    clusters = []
    for idxs in raw_clusters:
        if any(isinstance(work[i], dict) and
               (work[i].get("raw_memory") or work[i].get("always_inject"))
               for i in idxs):
            continue
        ids = [str(work[i].get("id")) for i in idxs
               if isinstance(work[i], dict) and work[i].get("id")]
        if len(ids) >= 2:
            clusters.append(ids)

    for ids in clusters:
        id_set = set(ids)
        cluster = [m for m in work
                   if isinstance(m, dict) and str(m.get("id")) in id_set]
        if len(cluster) < 2:
            continue
        merged = merge_cluster(cluster, now, protect_importance)
        canonical_id = str(merged.get("id") or "")
        drop = {i for i in id_set if i != canonical_id}
        if not drop:
            continue
        merged_away += len(drop)
        merged_clusters += 1
        merged_ids.extend(drop)
        for old in drop:
            alias[old] = canonical_id
        work = [m for m in work
                if not (isinstance(m, dict) and str(m.get("id")) in id_set)]
        work.append(merged)

    _remap_links(work, alias)

    archive_ids = archive_candidates(work, now, archive_days, protect_importance)
    archived = 0
    archive_set = set(archive_ids)
    for m in work:
        if isinstance(m, dict) and str(m.get("id")) in archive_set:
            m["archived"] = True
            m["archived_at"] = now
            m["archive_reason"] = "sleep_stale"
            archived += 1

    summary_total = sum(1 for m in work if isinstance(m, dict) and m.get("type") == "summary")
    active = sum(1 for m in work if isinstance(m, dict) and m.get("type") == "summary" and not m.get("archived"))
    report = {
        "at": now,
        "before": before,
        "after": len(work),
        "summary_total": summary_total,
        "active": active,
        "merged": merged_away,
        "merged_clusters": merged_clusters,
        "archived": archived,
        "removed_ids": merged_ids,
        "archived_ids": archive_ids,
        "changed": bool(merged_away or archived),
    }
    return work, report
