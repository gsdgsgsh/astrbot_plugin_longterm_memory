"""core.py 类脑检索逻辑回归测试。

core.py 顶部 import 了 astrbot，不能直接 import。这里用最小 stub 注入 astrbot，
再 exec 源码，从而在**没有 AstrBot 运行时**的情况下测真实代码路径：
  - _rank_and_truncate：FSRS 遗忘 / 旧版 exp 回退 / 阈值过滤
  - _select_retained：容量淘汰时的留存价值
  - _brain_rerank：扩散激活 / 相似度护栏 / 工作记忆
  - _record_recall_trace / _update_working_memory / _upgrade_loaded_memories

运行：python tests/test_core_brain.py
"""
import math
import os
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import brain  # noqa: E402

# ---------- 1) 最小 astrbot stub ----------
class _Logger:
    def __getattr__(self, _name):
        def _noop(*_a, **_k):
            return None
        return _noop


_astrbot = types.ModuleType("astrbot")
_api = types.ModuleType("astrbot.api")
_api.logger = _Logger()
_astrbot.api = _api
sys.modules.setdefault("astrbot", _astrbot)
sys.modules.setdefault("astrbot.api", _api)

# ---------- 2) 载入 core.py（改写包内相对 import） ----------
_CORE_PATH = os.path.join(ROOT, "core.py")
with open(_CORE_PATH, encoding="utf-8") as _f:
    _src = _f.read().replace(
    "from . import brain\nfrom . import consolidation\nfrom . import queryutil",
    "import brain\nimport consolidation\nimport queryutil",
)
_ns = {"__name__": "core_under_test", "__file__": _CORE_PATH}
exec(compile(_src, "core.py", "exec"), _ns)  # noqa: S102
CoreMixin = _ns["CoreMixin"]

NOW = time.time()
DAY = 86400.0


class FakeCore(CoreMixin):
    """只实现被测方法依赖的最小状态。"""

    def __init__(self, cfg=None):
        self.config = dict(cfg or {})
        self._memory_cache = {}
        self._buffer_cache = {}
        self._retrieval_cache = {}
        self._brain_runtime = None
        self._dim_check_triggered = set()


BASE_CFG = {
    "brain_enabled": True,
    "brain_forgetting_model": "fsrs",
    "memory_decay_enabled": True,
    "memory_decay_lambda": 0.02,
    "memory_importance_enabled": True,
    "memory_importance_weight": 0.3,
    "brain_salience_enabled": True,
    "retrieve_diversity_lambda": 1.0,
}


def mk(mid, days=1.0, importance=3, embedding=(1.0, 0.0), salience=0.5,
       stability=None, links=None):
    mem = {
        "id": mid,
        "text": f"记忆{mid}",
        "type": "summary",
        "timestamp": NOW - days * DAY,
        "importance": importance,
        "embedding": list(embedding),
        "salience": salience,
        "links": links or [],
        "arousal": 0.0,
        "access_count": 0,
        "last_access": NOW - days * DAY,
    }
    if stability is not None:
        mem["stability"] = stability
    return mem


# ---------- 用例 ----------
def test_rank_fsrs_rewards_reinforced():
    core = FakeCore(BASE_CFG)
    weak = mk("weak", days=30, stability=1.0, embedding=(1.0, 0.0))
    strong = mk("strong", days=30, stability=300.0, embedding=(0.7, 0.5))
    out = core._rank_and_truncate([(weak, 0.8), (strong, 0.8)], 2, 0.3)
    assert [m["id"] for m in out] == ["strong", "weak"], [m["id"] for m in out]


def test_rank_disabled_matches_legacy():
    cfg = dict(BASE_CFG, brain_enabled=False)
    core = FakeCore(cfg)
    mems = [mk("a", days=1, importance=5, embedding=(1.0, 0.0)),
            mk("b", days=10, importance=2, embedding=(0.8, 0.2)),
            mk("c", days=30, importance=4, embedding=(0.6, 0.3))]
    scored = [(m, 0.85) for m in mems]

    def legacy(mem, score):
        age = (NOW - mem["timestamp"]) / DAY
        s = score * math.exp(-0.02 * max(age, 0))
        imp = (mem["importance"] - 1) / 4.0
        return s * (1 - 0.3) + imp * 0.3

    expected = [m["id"] for m, _s in sorted(scored, key=lambda x: legacy(*x), reverse=True)]
    out = core._rank_and_truncate(scored, 3, 0.0)
    assert [m["id"] for m in out] == expected, ([m["id"] for m in out], expected)


def test_rank_exp_model_matches_legacy():
    cfg = dict(BASE_CFG, brain_forgetting_model="exp")
    core = FakeCore(cfg)
    mems = [mk("a", days=2, importance=4, embedding=(1.0, 0.0)),
            mk("b", days=40, importance=3, embedding=(0.8, 0.2))]
    scored = [(m, 0.9) for m in mems]

    def legacy(mem, score):
        age = (NOW - mem["timestamp"]) / DAY
        s = score * math.exp(-0.02 * max(age, 0))
        imp = (mem["importance"] - 1) / 4.0
        return s * (1 - 0.3) + imp * 0.3

    expected = [m["id"] for m, _s in sorted(scored, key=lambda x: legacy(*x), reverse=True)]
    out = core._rank_and_truncate(scored, 2, 0.0)
    assert [m["id"] for m in out] == expected


def test_rank_threshold_filters():
    core = FakeCore(BASE_CFG)
    old = mk("old", days=365, importance=1, stability=1.0)
    # 0.55 × (0.55+0.45·√R) 后低于阈值 → 被过滤
    out = core._rank_and_truncate([(old, 0.55)], 3, 0.5)
    assert out == [], out


def test_select_retained_protects_important_and_stable():
    core = FakeCore(BASE_CFG)
    mems = [mk("x0", days=1, importance=5, salience=0.9, stability=50),
            mk("x1", days=2, importance=2),
            mk("x2", days=3, importance=2),
            mk("x3", days=4, importance=3),
            mk("x4", days=200, importance=5, salience=0.9, stability=80),
            mk("x5", days=5, importance=1)]
    kept = core._select_retained(mems, 3)
    ids = {m["id"] for m in kept}
    assert "x0" in ids and "x4" in ids, ids  # 高重要性 / 高稳定度必须留下
    assert len(kept) == 3
    # 保持原有时间顺序
    order = [m["id"] for m in kept]
    assert order == sorted(order, key=lambda k: int(k[1:])), order


def test_brain_rerank_spreads_along_links():
    cfg = dict(BASE_CFG, brain_wm_enabled=False, brain_spread_enabled=True,
               brain_spread_hops=2, brain_spread_decay=0.5, brain_assoc_boost=0.25)
    core = FakeCore(cfg)
    a = mk("a", embedding=(1.0, 0.0),
           links=[{"to": "b", "w": 0.9, "last": NOW, "kind": "semantic"}])
    b = mk("b", embedding=(0.6, 0.8))
    c = mk("c", embedding=(0.0, 1.0))  # 与查询相似度 0 → 应被护栏挡住
    a["links"].append({"to": "c", "w": 0.9, "last": NOW, "kind": "semantic"})
    scored, via = core._brain_rerank("s", [1.0, 0.0], [(a, 0.75)], [a, b, c], 0.7)
    ids = [m["id"] for m, _ in scored]
    assert "a" in ids and "b" in ids, ids
    assert "c" not in ids, ids
    assert via.get("b") == "a", via


def test_brain_rerank_uses_working_memory():
    cfg = dict(BASE_CFG, brain_spread_enabled=False, brain_wm_enabled=True,
               brain_wm_capacity=4, brain_wm_tau_minutes=10)
    core = FakeCore(cfg)
    a = mk("a", embedding=(1.0, 0.0))
    b = mk("b", embedding=(0.6, 0.8))
    rt = core._brain_rt()
    rt["wm"]["s"] = [{"id": "b", "act": 0.9, "ts": NOW}]
    scored, via = core._brain_rerank("s", [1.0, 0.0], [(a, 0.75)], [a, b], 0.7)
    ids = [m["id"] for m, _ in scored]
    assert "b" in ids, ids
    assert via.get("b") == "wm", via


def test_brain_rerank_off():
    cfg = dict(BASE_CFG, brain_enabled=False)
    core = FakeCore(cfg)
    assert core._brain_rerank_enabled() is False
    cfg2 = dict(BASE_CFG, brain_spread_enabled=False, brain_link_enabled=False,
                brain_wm_enabled=False)
    assert FakeCore(cfg2)._brain_rerank_enabled() is False


def test_recall_trace():
    core = FakeCore(BASE_CFG)
    a = mk("a")
    b = mk("b")
    core._record_recall_trace("s", [a, b], {"b": "a"}, [a, b])
    trace = core._brain_rt()["trace"]["s"]
    assert len(trace) == 2
    assert "联想自" in trace[1]["via"], trace
    assert trace[0]["via"] == "向量相似"


def test_working_memory_capacity_and_decay():
    cfg = dict(BASE_CFG, brain_wm_enabled=True, brain_wm_capacity=2,
               brain_wm_tau_minutes=10)
    core = FakeCore(cfg)
    core._update_working_memory("s", [mk("a"), mk("b")])
    core._update_working_memory("s", [mk("c")])
    wm = core._brain_rt()["wm"]["s"]
    assert len(wm) == 2, wm
    assert wm[0]["id"] == "c"  # 最新被召回的激活最高


def test_upgrade_old_memories():
    core = FakeCore({})
    old = [{"id": "x", "text": "旧", "type": "summary", "timestamp": NOW,
            "importance": 4, "tags": ["猫"]}]
    out = core._upgrade_loaded_memories(old)
    assert out[0]["schema_version"] == 2
    assert "salience" in out[0] and "links" in out[0]
    assert out[0]["importance"] == 4  # 旧字段不被破坏


def test_clear_scope_does_not_break():
    # 提取强化回写相关的运行时状态清理（模拟 /new）
    core = FakeCore(BASE_CFG)
    core._update_working_memory("s", [mk("a")])
    core._record_recall_trace("s", [mk("a")], {})
    rt = core._brain_rt()
    for key in ("wm", "trace", "access_flush_at"):
        rt.get(key, {}).pop("s", None)
    assert "s" not in rt["wm"] and "s" not in rt["trace"]


# ---------- 写路径（_add_memory / 建边 / 提取强化落盘） ----------
_VECS = {
    "用户喜欢猫": [1.0, 0.0],
    "用户养了两只猫": [0.98, 0.199],       # 与上一条高度相似 → 应建边
    "用户是程序员": [0.0, 1.0],           # 不相似 → 不建边
}


class _FakeStore(FakeCore):
    """带内存 KV 与确定性 embedding 的假插件，用于测 _add_memory 全链路。"""

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self._KV_MEMORIES_PREFIX = "ltm_memories_"
        self._memory_locks = {}
        self._kv = {}
        self._embed_calls = 0
        self._rerank_provider = None
        self._rerank_provider_loaded = True

    async def get_kv_data(self, key, default=None):
        return self._kv.get(key, default)

    async def put_kv_data(self, key, val):
        self._kv[key] = val

    async def _register_scope(self, _sid):
        return None

    async def _embed_text(self, text, max_retries=2):
        self._embed_calls += 1
        vec = _VECS.get(text)
        if vec is None:  # 未登记文本按字符散列到 2 维单位向量
            import hashlib
            h = hashlib.sha1(text.encode("utf-8")).digest()
            vec = [1.0 + h[0] / 255.0, 1.0 + h[1] / 255.0]
        n = (vec[0] ** 2 + vec[1] ** 2) ** 0.5
        return [vec[0] / n, vec[1] / n]

    async def _retry_embed(self, *_a, **_k):
        return None

    async def _embed_texts(self, texts, max_retries=2):
        return [await self._embed_text(t) for t in texts]


def test_add_memory_writes_brain_fields():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50))
        await core._add_memory("u", "用户喜欢猫", "summary", importance=5, tags=["猫"])
        mems = await core._load_memories("u")
        assert len(mems) == 1
        m = mems[0]
        assert m["schema_version"] == 2
        assert 0.0 < m["salience"] <= 1.0
        assert m["stability"] > 1.0
        assert m["source"] == "summary"
        assert m["links"] == []
        assert core._embed_calls == 1
        return core

    core = asyncio.run(run())
    # 落盘内容也带类脑字段
    stored = core._kv["ltm_memories_u"]["memories"]
    assert stored[0]["schema_version"] == 2


def test_add_memory_creates_bidirectional_links():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50))
        await core._add_memory("u", "用户喜欢猫", "summary", importance=4, tags=["猫"])
        await core._add_memory("u", "用户养了两只猫", "summary", importance=3, tags=["猫"])
        await core._add_memory("u", "用户是程序员", "summary", importance=3, tags=["工作"])
        return await core._load_memories("u")

    mems = asyncio.run(run())
    by_text = {m["text"]: m for m in mems}
    cat1, cat2, job = by_text["用户喜欢猫"], by_text["用户养了两只猫"], by_text["用户是程序员"]
    assert any(l["to"] == cat2["id"] for l in cat1["links"]), cat1["links"]
    assert any(l["to"] == cat1["id"] for l in cat2["links"]), cat2["links"]
    assert not any(l["to"] == job["id"] for l in cat1["links"]), cat1["links"]


def test_add_memory_salience_reflects_novelty():
    import asyncio

    async def run():
        cfg = dict(BASE_CFG, brain_link_enabled=False, memory_limit=50)
        core = _FakeStore(cfg)
        await core._add_memory("u", "用户喜欢猫", "summary", importance=4)
        await core._add_memory("u", "用户养了两只猫", "summary", importance=4)
        await core._add_memory("u", "用户是程序员", "summary", importance=4)
        return {m["text"]: m for m in await core._load_memories("u")}

    mems = asyncio.run(run())
    # 同重要度下：高度重复的「养了两只猫」显著性应低于全新的「是程序员」
    assert mems["用户养了两只猫"]["salience"] < mems["用户是程序员"]["salience"], \
        (mems["用户养了两只猫"]["salience"], mems["用户是程序员"]["salience"])


def test_amygdala_arousal_affects_memory():
    import asyncio

    async def run():
        base = dict(BASE_CFG, memory_limit=50, brain_link_enabled=False)
        calm = _FakeStore(base)
        await calm._add_memory("u_calm", "用户今天有件事", "summary", importance=4)
        hot = _FakeStore(base)
        await hot._add_memory("u_hot", "用户今天有件事", "summary", importance=4,
                              arousal=0.9, valence=-0.8)
        off = _FakeStore(dict(base, brain_amygdala_enabled=False))
        await off._add_memory("u_off", "用户今天有件事", "summary", importance=4,
                              arousal=0.9, valence=-0.8)
        c = (await calm._load_memories("u_calm"))[0]
        h = (await hot._load_memories("u_hot"))[0]
        o = (await off._load_memories("u_off"))[0]
        calm_h = await calm._load_hormones("u_calm")
        hot_h = await hot._load_hormones("u_hot")
        off_h = await off._load_hormones("u_off")
        return c, h, o, calm_h, hot_h, off_h

    calm, hot, off, calm_h, hot_h, off_h = asyncio.run(run())
    assert hot["arousal"] == 0.9 and hot["valence"] == -0.8
    assert hot["salience"] > calm["salience"]
    assert hot["stability"] > calm["stability"]
    assert off["arousal"] == 0.0 and off["valence"] == 0.0
    assert off["salience"] == calm["salience"]
    assert hot_h["stress"] > 0.1 and calm_h["stress"] == 0.0
    assert off_h["stress"] == 0.0


def test_sleep_consolidation_merges_duplicates():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50, brain_link_enabled=False))
        await core._add_memory("u", "用户喜欢猫", "summary", importance=3)
        # 直接复制一条旧式重复记录，模拟编码门控上线前已经存在的重复记忆
        mems = await core._load_memories("u")
        dup = dict(mems[0])
        dup["id"] = "dup-" + str(mems[0].get("id"))
        mems.append(dup)
        await core._save_memories("u", mems)
        before = len(await core._load_memories("u"))
        report = await core._sleep_consolidate("u")
        after = len(await core._load_memories("u"))
        backup = await core.get_kv_data("ltm_memories_backup_u", None)
        return before, report, after, backup

    before, report, after, backup = asyncio.run(run())
    assert before == 2
    assert report["merged"] >= 1, report
    assert after == 1, report
    assert isinstance(backup, dict) and len(backup.get("memories") or []) == 2, backup


def test_encoding_gate_dedupes_and_reinforces():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50, brain_link_enabled=False))
        await core._add_memory("u", "用户喜欢猫", "summary", importance=3)
        await core._add_memory("u", "用户喜欢猫", "summary", importance=3)
        return await core._load_memories("u")

    mems = asyncio.run(run())
    assert len(mems) == 1, [m.get("text") for m in mems]
    assert int(mems[0].get("evidence_count") or 1) >= 2, mems[0]


def test_importance_floor_for_birthday():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50, brain_link_enabled=False))
        await core._add_memory("u", "用户的生日是3月14日", "summary", importance=3)
        return await core._load_memories("u")

    mems = asyncio.run(run())
    assert mems[0]["importance"] == 5, mems[0]
    # 旧数据在读取时也要补上重要度下限
    async def old_run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50, brain_link_enabled=False))
        await core._save_memories("u", [{
            "id": "old-birthday", "text": "用户的生日是3月14日",
            "type": "summary", "timestamp": time.time(), "importance": 3,
            "embedding": [1.0, 0.0],
        }])
        core._memory_cache.clear()
        return await core._load_memories("u")

    old = asyncio.run(old_run())
    assert old[0]["importance"] == 5, old[0]


def test_encoding_gate_does_not_merge_different_pets():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50, brain_link_enabled=False))
        await core._add_memory("u", "用户喜欢猫", "summary", importance=3)
        await core._add_memory("u", "用户喜欢狗", "summary", importance=3)
        return await core._load_memories("u")

    mems = asyncio.run(run())
    assert len(mems) == 2, [m.get("text") for m in mems]


def test_fact_index_retrieves_subfact():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, retrieve_top_k=2, similarity_threshold=0.3,
                               brain_enabled=False, brain_link_enabled=False))
        qv = await core._embed_text("狗叫什么")
        # 父记忆向量与查询正交，只有子事实能命中
        parent = [qv[1], -qv[0]]
        mem = {
            "id": "m-fact", "text": "用户住在杭州，养了一只边牧叫阿福",
            "type": "summary", "timestamp": time.time(), "importance": 3,
            "embedding": parent, "dialog_ids": [], "tags": [],
            "facts": [{"text": "养了一只边牧叫阿福", "embedding": qv}],
        }
        await core._save_memories("u", [mem])
        return await core._retrieve_memories("u", "狗叫什么")

    got = asyncio.run(run())
    assert len(got) == 1 and "阿福" in got[0]["text"], got


def test_retrieve_compound_query_uses_facets():
    import asyncio

    async def run():
        cfg = dict(BASE_CFG, retrieve_top_k=2, similarity_threshold=0.3,
                   brain_enabled=False, brain_link_enabled=False)
        core = _FakeStore(cfg)
        await core._add_memory("u", "用户喜欢猫", "summary", importance=3)
        await core._add_memory("u", "用户是程序员", "summary", importance=3)
        return await core._retrieve_memories("u", "你还记得吗：用户喜欢猫，用户是程序员")

    got = asyncio.run(run())
    texts = {m["text"] for m in got}
    assert "用户喜欢猫" in texts and "用户是程序员" in texts, texts


def test_stale_summary_epoch_is_discarded():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=50))
        await core._bump_scope_epoch("u")
        await core._add_memory("u", "过期总结不应写入", "summary",
                               scope_epoch="stale-epoch")
        return await core._load_memories("u")

    assert asyncio.run(run()) == []


def test_touch_access_and_flush():
    import asyncio

    async def run():
        cfg = dict(BASE_CFG, memory_limit=50, brain_access_boost=0.35,
                   brain_access_flush_seconds=10)
        core = _FakeStore(cfg)
        await core._add_memory("u", "用户喜欢猫", "summary", importance=4)
        mems = await core._load_memories("u")
        before = (mems[0]["access_count"], mems[0]["stability"])
        core._touch_access("u", mems)
        await asyncio.sleep(0.05)          # 等回写任务落盘
        await core._flush_access("u")
        after_mems = await core._load_memories("u")
        return before, after_mems[0]

    before, after = asyncio.run(run())
    assert before[0] == 0 and after["access_count"] == 1
    assert after["stability"] >= before[1]
    assert after["last_access"] > 0


def test_add_memory_eviction_keeps_count():
    import asyncio

    async def run():
        core = _FakeStore(dict(BASE_CFG, memory_limit=2,
                               memory_eviction_strategy="importance"))
        for i in range(5):
            await core._add_memory("u", f"用户是程序员{i}", "summary",
                                   importance=1 + i, tags=[])
            await asyncio.sleep(0)
        return await core._load_memories("u")

    mems = asyncio.run(run())
    assert len(mems) == 2, len(mems)
    # 高重要性的后两条应被保留
    assert {m["importance"] for m in mems} == {4, 5}, [m["importance"] for m in mems]


def test_retrieve_memories_end_to_end():
    import asyncio

    async def run():
        cfg = dict(BASE_CFG, retrieve_top_k=3, similarity_threshold=0.5,
                   brain_wm_capacity=4, brain_wm_tau_minutes=10,
                   brain_spread_enabled=True, brain_link_enabled=True,
                   brain_access_flush_seconds=3600)
        core = _FakeStore(cfg)
        await core._add_memory("u", "用户喜欢猫", "summary", importance=5, tags=["猫"])
        first = await core._retrieve_memories("u", "用户喜欢猫")
        second = await core._retrieve_memories("u", "用户喜欢猫")  # 命中检索缓存
        rt = core._brain_rt()
        return first, second, rt

    first, second, rt = asyncio.run(run())
    assert len(first) == 1 and first[0]["text"] == "用户喜欢猫", first
    assert [m["id"] for m in second] == [m["id"] for m in first]
    assert rt["wm"].get("u"), rt["wm"]           # 工作记忆已写入
    assert rt["trace"].get("u"), rt["trace"]     # 召回路径已记录
    assert rt["trace"]["u"][0]["via"] == "向量相似"


def test_retrieve_memories_works_with_brain_off():
    import asyncio

    async def run():
        cfg = dict(BASE_CFG, brain_enabled=False, retrieve_top_k=3,
                   similarity_threshold=0.5)
        core = _FakeStore(cfg)
        await core._add_memory("u", "用户喜欢猫", "summary", importance=4)
        return await core._retrieve_memories("u", "用户喜欢猫")

    res = asyncio.run(run())
    assert len(res) >= 1, res
    assert res[0]["text"] == "用户喜欢猫"


def test_no_decay_still_filters_low_relevance():
    # 关闭衰减 + 类脑重排时，低相关记忆（即使被工作记忆激活）不应被注入
    cfg = dict(BASE_CFG, memory_decay_enabled=False, brain_spread_enabled=False,
               brain_wm_enabled=True, brain_assoc_boost=0.25)
    core = FakeCore(cfg)
    good = mk("good", embedding=(1.0, 0.0))
    far = mk("far", embedding=(0.5, 0.866))  # 与查询相似度 0.5 < threshold 0.7
    core._brain_rt()["wm"]["s"] = [{"id": "far", "act": 0.9, "ts": NOW}]
    scored, _via = core._brain_rerank("s", [1.0, 0.0], [(good, 0.9)], [good, far], 0.7)
    out = core._rank_and_truncate(scored, 3, 0.7)
    assert [m["id"] for m in out] == ["good"], [m["id"] for m in out]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
