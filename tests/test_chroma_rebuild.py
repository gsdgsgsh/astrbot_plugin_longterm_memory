# -*- coding: utf-8 -*-
"""Chroma 重建索引自测（stub astrbot.api，不依赖真实 chromadb）。"""
import asyncio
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

import chroma_db  # noqa: E402


class FakeChroma(chroma_db.ChromaDBMixin):
    def __init__(self, enabled=True, memories=None):
        self.enabled = enabled
        self.memories = memories or []
        self._chroma_client = object()
        self.deleted = []
        self.upserted = []

    def _get_config(self, key, default=None):
        if key == "chromadb_enabled":
            return self.enabled
        return default

    async def _load_memories(self, _sid):
        return self.memories

    async def _chroma_delete_scope(self, sid):
        self.deleted.append(sid)

    async def _chroma_upsert_memory(self, sid, mid, text, emb, *args, **kwargs):
        self.upserted.append(mid)
        return True


def test_rebuild_indexes_active_and_skips_missing_archived():
    mems = [
        {"id": "a", "text": "有向量", "type": "summary", "embedding": [1.0, 0.0]},
        {"id": "b", "text": "缺向量", "type": "summary"},
        {"id": "c", "text": "已归档", "type": "summary", "embedding": [0.0, 1.0], "archived": True},
    ]
    fake = FakeChroma(True, mems)
    res = asyncio.run(fake._chroma_rebuild_scope("scope", mems))
    assert res["enabled"] and res["indexed"] == 1
    assert res["missing"] == 1 and res["archived"] == 1
    assert fake.deleted == ["scope"]
    assert fake.upserted == ["a"]


def test_rebuild_disabled_does_nothing():
    fake = FakeChroma(False, [{"id": "a", "embedding": [1.0]}])
    res = asyncio.run(fake._chroma_rebuild_scope("scope"))
    assert res["enabled"] is False
    assert fake.deleted == []


def test_collection_name_truncated_consistently():
    name = chroma_db._chroma_safe_name("x" * 200)
    assert len(name) <= 63
    assert name == chroma_db._chroma_safe_name("x" * 200)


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
