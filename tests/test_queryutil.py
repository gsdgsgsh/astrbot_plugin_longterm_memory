# -*- coding: utf-8 -*-
"""queryutil.py 自测：复合问题拆分 + 字面加分。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import queryutil  # noqa: E402


def test_split_compound():
    q = "你还记得我现在住哪、女朋友叫什么、下周五要做什么吗？"
    parts = queryutil.split_query_facets(q)
    assert parts[0] == q
    assert any("住哪" in p for p in parts)
    assert any("女朋友" in p for p in parts)
    assert any("下周五" in p for p in parts)
    assert 2 <= len(parts) <= 6


def test_split_and_lead_strip():
    parts = queryutil.split_query_facets("请告诉我我叫什么以及住在哪里")
    assert parts[0]
    assert any("我叫什么" in p for p in parts)
    assert any("住在哪里" in p for p in parts)


def test_lexical_boost():
    assert queryutil.lexical_boost("下周五去哪", "下周五去都江堰") > 0.4
    assert queryutil.lexical_boost("阿澈住哪", "用户名叫阿澈") > 0.0
    assert queryutil.lexical_boost("今天天气", "用户喜欢猫") == 0.0


def test_split_facts():
    facts = queryutil.split_facts("用户名叫沈知远，在杭州做后端工程师；养了一只边牧叫阿福。")
    assert len(facts) >= 3, facts
    assert any("沈知远" in x for x in facts)
    assert any("阿福" in x for x in facts)
    assert len(facts) <= 6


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
