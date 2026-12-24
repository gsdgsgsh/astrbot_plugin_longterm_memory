# -*- coding: utf-8 -*-
"""好感度规则纯函数自测（stub astrbot.api，无需运行时）。"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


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

import affection  # noqa: E402


def test_explicit_negative_detection():
    assert affection.has_explicit_negative("你别说了，有点烦")
    assert affection.has_explicit_negative("别讲了，不想聊这个")
    assert affection.has_explicit_negative("闭嘴")
    # 对内容的正常批评不算明确敌意
    assert not affection.has_explicit_negative("你这个建议不太对")
    assert not affection.has_explicit_negative("我觉得你答错了")


def test_rule_negative():
    delta, reason = affection.rule_based_delta("你别说了，有点烦", "")
    assert delta < 0, (delta, reason)
    delta2, _ = affection.rule_based_delta("谢谢，今天聊得很开心", "")
    assert delta2 > 0, delta2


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
