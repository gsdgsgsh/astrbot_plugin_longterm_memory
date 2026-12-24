"""starmap.py 自测（不依赖 AstrBot，python tests/test_starmap.py 直接运行）。"""
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import starmap  # noqa: E402

NOW = time.time()
DAY = 86400.0


def mem(mid, days_ago=1.0, embedding=None, importance=3, salience=0.5,
        stability=10.0, tags=None):
    m = {
        "id": mid,
        "text": "记忆-" + mid,
        "type": "summary",
        "timestamp": NOW - days_ago * DAY,
        "importance": importance,
        "salience": salience,
        "stability": stability,
        "access_count": 0,
        "tags": tags or [],
    }
    if embedding is not None:
        m["embedding"] = list(embedding)
    return m


def _dist(a, b):
    return math.sqrt((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2 + (a["z"] - b["z"]) ** 2)


def test_empty():
    data = starmap.build_star_map([], now=NOW)
    assert data["nodes"] == []
    assert data["stats"]["total"] == 0
    assert data["projection"] == "hash"


def test_invalid_entries_ignored():
    items = [
        None,
        {},
        {"id": "x", "text": "  ", "type": "summary", "timestamp": NOW},
        {"id": "y", "text": "原始", "type": "raw", "timestamp": NOW},
        {"id": "z", "text": "有效", "type": "summary", "timestamp": NOW},
    ]
    data = starmap.build_star_map(items, now=NOW)
    assert data["stats"]["total"] == 1
    assert data["nodes"][0]["id"] == "z"


def test_positions_bounded_and_finite():
    items = [mem(f"m{i}", days_ago=i * 3, embedding=[i * 0.1, 1, i * 0.2]) for i in range(30)]
    data = starmap.build_star_map(items, now=NOW)
    assert len(data["nodes"]) == 30
    for n in data["nodes"]:
        r = math.sqrt(n["x"] ** 2 + n["y"] ** 2 + n["z"] ** 2)
        assert math.isfinite(r)
        assert starmap.MIN_RADIUS - 1e-3 <= r <= starmap.MAX_RADIUS + 1e-3, r


def test_radius_follows_time():
    items = [mem(f"m{i}", days_ago=i * 10, embedding=[1, i * 0.01, 0]) for i in range(5)]
    data = starmap.build_star_map(items, now=NOW)
    norms = {n["id"]: math.sqrt(n["x"] ** 2 + n["y"] ** 2 + n["z"] ** 2) for n in data["nodes"]}
    newest, oldest = "m0", "m4"
    assert norms[newest] < norms[oldest], (norms[newest], norms[oldest])
    # 近期点半径应明显小于最远点
    assert norms[oldest] - norms[newest] > 0.2


def test_similar_embeddings_stay_close():
    # 三簇：e0 / e1 / e2 方向；同簇里加小扰动
    items = []
    clusters = []
    for c in range(3):
        base = [0.0, 0.0, 0.0, 0.0, 0.0]
        base[c] = 1.0
        cl = []
        for k in range(4):
            vec = list(base)
            vec[(c + 1) % 5] += 0.02 * k
            mid = f"c{c}_{k}"
            items.append(mem(mid, days_ago=3, embedding=vec))
            cl.append(mid)
        clusters.append(cl)
    data = starmap.build_star_map(items, now=NOW)
    by_id = {n["id"]: n for n in data["nodes"]}
    same = _dist(by_id["c0_0"], by_id["c0_3"])
    cross = _dist(by_id["c0_0"], by_id["c1_0"])
    assert same < cross, (same, cross)


def test_deterministic():
    items = [mem(f"m{i}", days_ago=i, embedding=[i * 0.2, 1.0, i * 0.1]) for i in range(12)]
    a = starmap.build_star_map(items, now=NOW)
    b = starmap.build_star_map(items, now=NOW)
    assert [(n["id"], n["x"], n["y"], n["z"]) for n in a["nodes"]] == \
           [(n["id"], n["x"], n["y"], n["z"]) for n in b["nodes"]]


def test_no_embeddings_fallback():
    items = [mem(f"m{i}", days_ago=i * 2) for i in range(10)]
    data = starmap.build_star_map(items, now=NOW)
    assert data["projection"] == "hash"
    assert data["stats"]["with_embedding"] == 0
    assert len(data["nodes"]) == 10
    # 方向来自 sha1：应互不重合，且全部落在球内
    seen = set()
    for n in data["nodes"]:
        r = round(math.sqrt(n["x"] ** 2 + n["y"] ** 2 + n["z"] ** 2), 4)
        assert starmap.MIN_RADIUS - 1e-3 <= r <= starmap.MAX_RADIUS + 1e-3
        seen.add((n["x"], n["y"], n["z"]))
    assert len(seen) == 10


def test_same_timestamp_spreads():
    items = [mem(f"m{i}", days_ago=0) for i in range(8)]
    data = starmap.build_star_map(items, now=NOW)
    radii = [math.sqrt(n["x"] ** 2 + n["y"] ** 2 + n["z"] ** 2) for n in data["nodes"]]
    assert len(set(round(r, 3) for r in radii)) > 1, radii


def test_node_cap():
    items = [mem(f"m{i}", days_ago=i, embedding=[i * 0.01, 1, 0]) for i in range(100)]
    data = starmap.build_star_map(items, now=NOW, max_nodes=10)
    assert data["stats"]["total"] == 100
    assert data["stats"]["shown"] == 10
    assert len(data["nodes"]) == 10


def test_metadata_fields():
    items = [mem("m1", days_ago=5, importance=5, salience=0.9, stability=30,
                 tags=["猫", "生活"]),
             mem("m2", days_ago=50, importance=1, salience=0.1, stability=1)]
    data = starmap.build_star_map(items, now=NOW)
    a = [n for n in data["nodes"] if n["id"] == "m1"][0]
    b = [n for n in data["nodes"] if n["id"] == "m2"][0]
    assert a["importance"] == 5 and a["tags"] == ["猫", "生活"]
    assert a["age_days"] > 4 and a["age_days"] < 6
    assert a["size"] > b["size"]          # 重要 + 显著 → 点更大
    assert a["brightness"] > b["brightness"]  # 稳定 → 更亮
    assert data["stats"]["avg_importance"] == 3.0
    assert data["stats"]["with_embedding"] == 0


def test_bad_embedding_dims_tolerated():
    items = [mem("a", embedding=[1, 0, 0]), mem("b", embedding=[1, 0, 0, 0]),
             mem("c", embedding=[0, 1, 0]), mem("d", embedding=[0, 0, 1])]
    data = starmap.build_star_map(items, now=NOW)
    assert len(data["nodes"]) == 4
    assert data["projection"] == "pca3d"  # 3 条同维度（abc 维度不同 → 用 3 条）
    for n in data["nodes"]:
        r = math.sqrt(n["x"] ** 2 + n["y"] ** 2 + n["z"] ** 2)
        assert starmap.MIN_RADIUS - 1e-3 <= r <= starmap.MAX_RADIUS + 1e-3


def test_default_now():
    # now 缺省时必须能取当前时间（曾漏 import time，调用方传 now 才没暴露）
    data = starmap.build_star_map([mem("m1", days_ago=1)])
    assert data["stats"]["total"] == 1
    assert data["nodes"][0]["age_days"] >= 0


def test_avatar_initial():
    a = starmap.avatar_initial("webchat:FriendMessage:webchat!user!session")
    assert isinstance(a["text"], str) and 1 <= len(a["text"]) <= 2
    assert 0 <= a["hue"] < 360
    assert a == starmap.avatar_initial("webchat:FriendMessage:webchat!user!session")
    b = starmap.avatar_initial("telegram:123456")
    assert b["text"] == "1"
    # 空 scope 兜底
    c = starmap.avatar_initial("")
    assert c["text"] == "记"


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
