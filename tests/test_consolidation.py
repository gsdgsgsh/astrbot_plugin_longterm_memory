# -*- coding: utf-8 -*-
"""consolidation.py 自测：近重复合并 / 归档保护 / 不改输入。"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import consolidation  # noqa: E402

NOW = time.time()


def mk(mid, text, emb=None, ts=None, importance=3, salience=0.5,
       access=0, tags=None, links=None):
    m = {
        "id": mid, "text": text, "type": "summary",
        "timestamp": ts if ts is not None else NOW - 10 * 86400,
        "importance": importance, "salience": salience, "stability": 5.0,
        "access_count": access, "tags": tags or [], "links": links or [],
        "narrative_time": "昨天", "narrative_date": "2026-11-13",
    }
    if emb is not None:
        m["embedding"] = emb
    return m


def test_merge_near_duplicates():
    m1 = mk("m1", "用户喜欢猫", emb=[1.0, 0.0], importance=4,
            tags=["宠物"], links=[{"to": "x", "w": 0.5, "last": NOW}])
    m2 = mk("m2", "用户很喜欢猫", emb=[1.0, 0.0], importance=3,
            tags=["猫"], access=2,
            links=[{"to": "y", "w": 0.6, "last": NOW}])
    out, report = consolidation.consolidate([m1, m2], NOW)
    assert report["merged"] == 1 and report["merged_clusters"] == 1, report
    assert len(out) == 1
    merged = out[0]
    assert merged["id"] == "m1"
    assert set(merged["tags"]) == {"宠物", "猫"}
    assert merged["access_count"] == 2
    assert {l["to"] for l in merged["links"]} == {"x", "y"}
    assert merged["merged_from"] == ["m2"]
    # 输入不能被修改
    assert "archived" not in m1 and "merged_from" not in m1


def test_archive_protection():
    old = NOW - 200 * 86400
    stale = mk("stale", "用户提过一次想学吉他", ts=old, salience=0.1)
    important = mk("important", "用户是设计师", ts=old, importance=5, salience=0.1)
    keyword = mk("keyword", "用户生日是 3 月 5 日", ts=old, salience=0.1)
    recent = mk("recent", "用户最近在学做饭", ts=NOW - 2 * 86400, salience=0.1)
    out, report = consolidation.consolidate(
        [stale, important, keyword, recent], NOW, archive_days=120)
    by_id = {m["id"]: m for m in out}
    assert by_id["stale"].get("archived") is True
    assert not by_id["important"].get("archived")
    assert not by_id["keyword"].get("archived")
    assert not by_id["recent"].get("archived")
    assert report["archived"] == 1
    assert "archived" not in stale


def test_no_embedding_no_merge():
    a = mk("a", "用户喜欢猫")
    b = mk("b", "用户喜欢狗")
    out, report = consolidation.consolidate([a, b], NOW)
    assert report["merged"] == 0 and len(out) == 2


def test_mixed_embedding_dims_does_not_crash():
    a = mk("a", "用户喜欢猫", emb=[1.0, 0.0])
    b = mk("b", "用户喜欢猫", emb=[1.0, 0.0])
    c = mk("c", "旧模型记忆", emb=[1.0, 0.0, 0.0, 0.0])
    out, report = consolidation.consolidate([a, b, c], NOW)
    assert report["merged"] >= 1
    assert len(out) < 3


def test_multiple_clusters_and_link_remap():
    m1 = mk("m1", "用户喜欢猫", emb=[1.0, 0.0], importance=4)
    m2 = mk("m2", "用户很喜欢猫", emb=[1.0, 0.0])
    m3 = mk("m3", "用户喜欢狗", emb=[0.0, 1.0], importance=4)
    m4 = mk("m4", "用户很喜欢狗", emb=[0.0, 1.0])
    other = mk("other", "用户喜欢小动物", emb=[0.0, 0.0], links=[{"to": "m2", "w": 0.7, "last": NOW}])
    out, report = consolidation.consolidate([m1, m2, m3, m4, other], NOW)
    assert report["merged"] == 2, report
    assert len(out) == 3, [m.get("id") for m in out]
    by_id = {m["id"]: m for m in out}
    assert set(by_id) == {"m1", "m3", "other"}
    assert {l["to"] for l in by_id["other"]["links"]} == {"m1"}, by_id["other"]["links"]


def test_is_protected():
    assert consolidation.is_protected(mk("a", "用户生日是 3 月 5 日"))
    assert consolidation.is_protected(mk("b", "普通偏好", importance=4))
    assert not consolidation.is_protected(mk("c", "用户喜欢喝美式", importance=2))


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
