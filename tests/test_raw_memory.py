# -*- coding: utf-8 -*-
"""原始记忆（人工注入剧情事件）回归：筛选、排序、上限与注入预算。"""
import asyncio
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import timeutil  # noqa: E402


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

_CORE_PATH = os.path.join(ROOT, "core.py")
with open(_CORE_PATH, encoding="utf-8") as _f:
    _src = _f.read().replace(
        "from . import brain\nfrom . import consolidation\nfrom . import queryutil",
        "import brain\nimport consolidation\nimport queryutil",
    )
_ns = {"__name__": "core_under_test", "__file__": _CORE_PATH}
exec(compile(_src, "core.py", "exec"), _ns)
CoreMixin = _ns["CoreMixin"]


class FakeRawCore(CoreMixin):
    def __init__(self, memories):
        self._memory_cache = {"s": memories}
        self.config = {}

    async def _load_memories(self, scope_id):
        return list(self._memory_cache.get(scope_id, []))


def main():
    memories = [
        {"id": "old", "type": "raw", "raw_memory": True, "text": "旧事件",
         "timestamp": 2.0, "importance": 4},
        {"id": "new", "type": "raw", "always_inject": True, "text": "新事件",
         "timestamp": 3.0, "importance": 4},
        {"id": "summary", "type": "summary", "raw_memory": True, "text": "总结",
         "timestamp": 4.0},
        {"id": "plain", "type": "raw", "text": "普通原始流水", "timestamp": 5.0},
        {"id": "arch", "type": "raw", "raw_memory": True, "archived": True,
         "text": "归档", "timestamp": 6.0},
    ]
    core = FakeRawCore(memories)
    raw = asyncio.run(core._load_pinned_raw_memories("s"))
    assert [m["id"] for m in raw] == ["old", "new"], raw
    print("  ok   filter/sort raw memories")

    many = [
        {"id": f"r{i}", "type": "raw", "raw_memory": True,
         "text": f"事件{i}", "timestamp": float(i)}
        for i in range(40)
    ]
    raw = asyncio.run(FakeRawCore(many)._load_pinned_raw_memories("s"))
    assert len(raw) == 30
    assert raw[0]["id"] == "r10" and raw[-1]["id"] == "r39"
    print("  ok   bounded to latest 30")

    assert timeutil.resolve_narrative_date("（三天后）", 1797000000, "2026-12-12") == "2026-12-15"
    print("  ok   narrative time still works")
    print("\n3/3 passed")


if __name__ == "__main__":
    main()
