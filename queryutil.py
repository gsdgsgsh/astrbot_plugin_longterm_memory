# -*- coding: utf-8 -*-
"""检索查询预处理：复合问题拆分 + 轻量词面加分。

纯函数、无 AstrBot 依赖；目标是在向量召回之外补上：
- 一个长问题拆成多个子查询，避免多个事实被平均成一个向量
- 人名/地名/数字/日期等字面命中获得小幅加分
"""
from __future__ import annotations

import re
from typing import List

_SPLIT_RE = re.compile(r"[，,。；;、\n]+|以及|还有|并且|同时|顺便")
_LEAD_RE = re.compile(r"^(?:请问|你还记得|还记得|请回忆|回忆一下|我想知道|帮我回忆|告诉我)[:：\s]*")
_TAIL_RE = re.compile(r"[吗呢吧呀啊？?！!。]+$")
_STOP = {
    "用户", "什么", "怎么", "记得", "现在", "哪里", "哪个", "是否", "一下",
    "我们", "你们", "这个", "那个", "可以", "能否", "告诉", "知道", "之前",
    "上次", "最近", "以及", "还有", "并且", "同时", "请问",
}


def _clean(part: str) -> str:
    s = _LEAD_RE.sub("", (part or "").strip())
    s = _TAIL_RE.sub("", s).strip()
    return s


def split_query_facets(text: str) -> List[str]:
    """把复合问题拆成若干子查询；原文永远在第一位。"""
    raw = (text or "").strip()
    if not raw:
        return []
    cleaned = _clean(raw)
    parts = [_clean(p) for p in _SPLIT_RE.split(cleaned)]
    parts = [p for p in parts if len(p) >= 2]
    out = [raw]
    for p in parts:
        if p and p not in out and len(p) <= 80:
            out.append(p)
    # 没有拆出子查询时也保留原文
    return out[:6]


def _terms(text: str) -> set:
    """中文双字 + 英文/数字词；去掉高频停用词。"""
    s = (text or "").lower()
    terms = set()
    for m in re.finditer(r"[a-z0-9]{2,}", s):
        terms.add(m.group())
    cn = "".join(ch for ch in s if "\u4e00" <= ch <= "\u9fff")
    for i in range(len(cn) - 1):
        bg = cn[i:i + 2]
        if bg not in _STOP:
            terms.add(bg)
    return terms


def lexical_boost(query: str, text: str) -> float:
    """0~1 的字面相关度；仅作小幅加分，不单独决定召回。"""
    q = _terms(query)
    if not q:
        return 0.0
    t = _terms(text)
    if not t:
        return 0.0
    overlap = len(q & t) / float(len(q))
    # 名字/日期这种完整片段命中额外加一点；避免常见词刷分
    qn = re.sub(r"[\s，,。；;、？?！!]", "", query or "")
    tn = re.sub(r"[\s，,。；;、？?！!]", "", text or "")
    if len(qn) >= 2 and qn in tn:
        overlap = min(1.0, overlap + 0.25)
    return max(0.0, min(1.0, overlap))


_FACT_SENTENCE_RE = re.compile(r"[。！？!?；;\n]+")
_FACT_COMMA_RE = re.compile(r"[，,、]+")


def split_facts(text: str, max_facts: int = 6) -> List[str]:
    """把一条总结拆成可独立召回的小事实。

    不是做语法分析，只做保守的标点切分：
    - 先按句号/分号/问号切
    - 句子太长再按逗号切
    - 过短片段丢弃，最多保留 max_facts 条
    调用方仍保留原文，事实只用于“按事实找记忆”。
    """
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return []
    out = []
    for sent in _FACT_SENTENCE_RE.split(raw):
        sent = sent.strip(" \t，,；;。")
        if not sent:
            continue
        parts = [sent]
        if len(sent) > 12:
            parts = [p.strip(" \t，,；;。") for p in _FACT_COMMA_RE.split(sent)]
            parts = [p for p in parts if len(p) >= 2]
            if not parts:
                parts = [sent]
        for p in parts:
            if len(p) < 3:
                continue
            if len(p) > 80:
                p = p[:80]
            if p not in out:
                out.append(p)
        if len(out) >= max_facts:
            break
    return out[:max_facts]

