"""brain.py 自测（无第三方测试框架依赖，python tests/test_brain.py 直接运行）。"""
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import brain  # noqa: E402


NOW = time.time()
DAY = 86400.0


def _mem(mid, days_ago=1.0, importance=3, embedding=None, links=None, tags=None):
    return {
        "id": mid,
        "text": f"记忆-{mid}",
        "type": "summary",
        "timestamp": NOW - days_ago * DAY,
        "importance": importance,
        "embedding": embedding,
        "tags": tags or [],
        "links": links or [],
    }


def test_upgrade_memory():
    old = {"id": "a", "text": "x", "type": "summary", "timestamp": NOW,
           "importance": 5, "tags": ["猫"]}
    up = brain.upgrade_memory(old, NOW)
    assert up is old
    assert up["schema_version"] == brain.SCHEMA_VERSION
    assert up["importance"] == 5  # 旧字段保留
    assert 0.0 <= up["salience"] <= 1.0
    assert up["salience"] > 0.5, up["salience"]  # importance=5 → 高显著
    assert up["stability"] > 4.0
    assert up["links"] == []
    assert up["source"] == "summary"
    assert up["access_count"] == 0
    # 幂等
    before = dict(up)
    brain.upgrade_memory(up, NOW)
    assert up == before
    # 批量
    n = brain.upgrade_memories([{"id": "b", "type": "raw", "timestamp": NOW}], NOW)
    assert n == 1


def test_forgetting_curve():
    r0 = brain.retrievability(0, 10)
    assert abs(r0 - 1.0) < 1e-6
    assert brain.retrievability(10, 10) < 1.0
    assert brain.retrievability(30, 10) < brain.retrievability(10, 10)
    assert brain.retrievability(100, 10) > 0.0
    # t=S 时约 90%
    assert abs(brain.retrievability(10, 10) - 0.9) < 0.02
    # 稳定性越大越难忘
    assert brain.retrievability(30, 30) > brain.retrievability(30, 10)
    # 非法值不崩
    assert brain.retrievability(-1, 0) == 1.0


def test_stability_dynamics():
    s0 = brain.initial_stability(1.0, 1.0, 1.0)
    assert 9.0 < s0 <= 10.0, s0
    assert brain.initial_stability(0.0, 0.0) == 1.0
    # 间隔效应：越久没复习（R 低）强化越大
    s_low = brain.reinforce_stability(10.0, 0.5)
    s_high = brain.reinforce_stability(10.0, 0.9)
    assert s_low > s_high > 10.0
    # 立即重复（R=1）几乎不增长
    assert abs(brain.reinforce_stability(10.0, 1.0) - 10.0) < 1e-9
    # 上界
    assert brain.reinforce_stability(3600.0, 0.1) <= brain.MAX_STABILITY


def test_recency_factor():
    fresh = _mem("f", days_ago=1)
    old = _mem("o", days_ago=30)
    brain.upgrade_memory(fresh, NOW)
    brain.upgrade_memory(old, NOW)
    assert brain.recency_factor(fresh, NOW, "fsrs") > brain.recency_factor(old, NOW, "fsrs")
    # 旧数据无 stability 时回退 exp
    legacy = {"id": "l", "timestamp": NOW - 30 * DAY}
    r_exp = brain.recency_factor(legacy, NOW, "exp", lam=0.02)
    assert abs(r_exp - math.exp(-0.02 * 30)) < 1e-9
    assert brain.recency_factor(legacy, NOW, "fsrs", lam=0.02) == r_exp
    # 被强化的老记忆可以比未强化的新记忆还可提取
    old["stability"] = 200.0
    assert brain.recency_factor(old, NOW, "fsrs") > brain.recency_factor(fresh, NOW, "fsrs")


def test_salience():
    assert brain.compute_salience(5, 0.0) > brain.compute_salience(1, 0.0)
    assert brain.compute_salience(3, 0.9) < brain.compute_salience(3, 0.1)
    assert 0 <= brain.compute_salience(3, 0.5, 1.0) <= 1
    assert brain.compute_salience(None, 0.5, 0.0) == brain.compute_salience(3, 0.5, 0.0)


def test_amygdala_emotion_estimate():
    # 中性文本：没有情绪唤醒
    a, v = brain.estimate_emotion("今天星期三，下午三点开会。")
    assert a == 0.0 and v == 0.0, (a, v)
    # 高强度正性
    a, v = brain.estimate_emotion("我特别开心！！！")
    assert a > 0.4 and v > 0.5, (a, v)
    # 高强度负性
    a, v = brain.estimate_emotion("我很难过，想哭")
    assert a > 0.25 and v < -0.5, (a, v)
    # 唤醒会抬高显著度；权重 0 时完全不影响
    base = brain.compute_salience(3, 0.5, 0.0)
    hot = brain.compute_salience(3, 0.5, 1.0)
    assert hot > base
    assert brain.compute_salience(3, 0.5, 1.0, 0.0) == base


def test_hormone_state():
    st = brain.hormone_default(NOW)
    st = brain.update_hormones(st, 0.9, -0.8, NOW)
    assert st["stress"] > 0.2 and st["bond"] == 0.0, st

    later = NOW + 6 * 3600  # 压力半衰期 6h
    decayed = brain.decay_hormones(st, later)
    assert abs(decayed["stress"] - st["stress"] / 2) < 0.01, (st, decayed)

    st2 = brain.update_hormones(st, 0.8, 0.9, later)
    assert st2["bond"] > 0.0 and st2["stress"] < st["stress"], (st, st2)

    neg = {"arousal": 0.8, "valence": -0.8}
    pos = {"arousal": 0.8, "valence": 0.8}
    state = {"stress": 1.0, "bond": 1.0, "updated_at": NOW}
    assert brain.hormone_score_multiplier(state, neg) > 1.0
    assert brain.hormone_score_multiplier(state, pos) > 1.0
    assert brain.hormone_score_multiplier(state, neg, 0.0) == 1.0
    assert brain.hormone_score_multiplier(state, {"arousal": 0, "valence": 0}) == 1.0


def test_links():
    a = _mem("a")
    b = _mem("b")
    brain.add_link(a, "b", 0.6, "semantic", NOW)
    brain.add_link(a, "b", 0.7, "semantic", NOW)  # 同目标去重、取大
    assert len(a["links"]) == 1 and a["links"][0]["w"] == 0.7
    # cap：最多 8 条，淘汰最弱
    for i in range(12):
        brain.add_link(a, f"t{i}", 0.1 + i * 0.05, "semantic", NOW, cap=8)
    assert len(a["links"]) == 8
    assert min(l["w"] for l in a["links"]) > 0.1  # 最弱的被淘汰
    # 时间衰减
    link = {"to": "x", "w": 0.8, "last": NOW - 60 * DAY}
    assert brain.link_effective_weight(link, NOW) < 0.8 * math.exp(-60 / 30) + 1e-6
    # 建边：阈值内双向
    new = _mem("n", embedding=[1.0, 0.0])
    m1 = _mem("m1", embedding=[0.9, 0.1])
    m2 = _mem("m2", embedding=[0.0, 1.0])
    sims = brain.cosine_scores(new["embedding"], [m1, m2])
    added = brain.connect_memory(new, [m1, m2], sims=sims, threshold=0.55)
    assert added >= 1
    assert any(l["to"] == "m1" for l in new["links"])
    assert any(l["to"] == "n" for l in m1["links"])
    assert not any(l["to"] == "m2" for l in new["links"])
    # Hebbian：已有边增强；无变新建
    before = m1["links"][0]["w"]
    brain.hebbian_strengthen(m1, "n", 0.05, NOW)
    assert m1["links"][0]["w"] > before
    assert brain.hebbian_strengthen(m1, "zzz", 0.05, NOW) is True
    assert any(l["to"] == "zzz" for l in m1["links"])
    # 剪枝
    m1["links"].append({"to": "dead", "w": 0.01, "last": NOW - 400 * DAY})
    assert brain.prune_links(m1, NOW) >= 1
    assert not any(l["to"] == "dead" for l in m1["links"])


def test_spreading():
    a = _mem("a", embedding=[1.0, 0.0])
    b = _mem("b", embedding=[0.8, 0.2], links=[{"to": "a", "w": 0.9, "last": NOW, "kind": "semantic"}])
    a["links"] = [{"to": "b", "w": 0.9, "last": NOW, "kind": "semantic"},
                  {"to": "c", "w": 0.8, "last": NOW, "kind": "semantic"}]
    c = _mem("c", embedding=[0.2, 0.9])  # 与查询相似度低，但被 a 联想
    by_id = {"a": a, "b": b, "c": c}
    sim_map = {"a": 0.95, "b": 0.75, "c": 0.55}
    act, via = brain.spread_activation({"a": 0.95}, by_id, sim_map,
                                       hops=2, decay=0.5, guard=0.5)
    assert "a" in act and "b" in act and "c" in act
    assert via["b"] == "a"
    assert act["a"] >= act["b"]
    # 护栏：c 相似度低于 guard 时不应被激活
    act2, _ = brain.spread_activation({"a": 0.95}, by_id, sim_map,
                                      hops=2, decay=0.5, guard=0.6)
    assert "c" not in act2
    # 空种子
    act3, via3 = brain.spread_activation({}, by_id, sim_map)
    assert act3 == {} and via3 == {}
    # 加成分
    scored = [(a, 0.9), (c, 0.6)]
    boosted = brain.boost_scores(scored, {"a": 0.9, "c": 0.45}, gain=0.25)
    d = {m["id"]: s for m, s in boosted}
    assert d["a"] > 0.9 and d["c"] > 0.6
    # 激活归一化：最高激活项加成最大
    assert d["a"] / 0.9 >= d["c"] / 0.6


def test_working_memory():
    now = NOW
    items = [{"id": "a", "act": 1.0, "ts": now - 600}]
    decayed = brain.wm_decay(items, now, tau_minutes=10)
    assert len(decayed) == 1 and 0 < decayed[0]["act"] < 1.0
    assert decayed[0]["ts"] == now  # 衰减后时间戳推进，避免下一轮重复衰减
    # 完全冷却后被丢弃
    assert brain.wm_decay([{"id": "x", "act": 1.0, "ts": now - 86400}], now, 10) == []
    # 容量与累加
    slots = brain.wm_activate(decayed, ["b", "c", "d", "e"], now, capacity=4)
    assert len(slots) == 4
    first = slots[0]
    slots2 = brain.wm_activate(slots, [first["id"]], now + 1, capacity=4)
    hit = [s for s in slots2 if s["id"] == first["id"]][0]
    assert hit["act"] <= 1.0
    assert hit["ts"] == now + 1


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
