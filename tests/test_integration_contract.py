# -*- coding: utf-8 -*-
"""跨插件 integration API（v1）的最小契约测试。

需要 AstrBot 运行时的 Python 依赖（用本机的 E:\\AstrBot venv 来跑）。
源码目录是 ``更新/``，不是合法包名，这里用 importlib 将本目录以
``astrbot_plugin_longterm_memory`` 的包名装载，再直接调用 LongTermMemory 的
公开集成方法；不启动 AstrBot、不读写真实 KV。

运行：
    E:\\AstrBot\\venv\\Scripts\\python.exe tests\\test_integration_contract.py
"""
import asyncio
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 允许从别的 cwd 运行，也允许显式设置 ASTRBOT_ROOT；公开仓库没有本机 E:\AstrBot 时自动跳过。
_bot_root = os.environ.get("ASTRBOT_ROOT", "")
if not _bot_root and os.path.isdir(r"E:\AstrBot"):
    _bot_root = r"E:\AstrBot"
if _bot_root:
    os.environ["ASTRBOT_ROOT"] = _bot_root
    sys.path.insert(0, _bot_root)
sys.path.insert(0, ROOT)

try:
    import astrbot  # noqa: F401
except Exception as e:  # pragma: no cover - 无 AstrBot 依赖的环境跳过
    print(f"SKIP integration contract test: AstrBot runtime unavailable: {e}")
    raise SystemExit(0)

if "astrbot_plugin_longterm_memory" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_longterm_memory",
        os.path.join(ROOT, "__init__.py"),
        submodule_search_locations=[ROOT],
    )
    _pkg = importlib.util.module_from_spec(_spec)
    sys.modules["astrbot_plugin_longterm_memory"] = _pkg
    _spec.loader.exec_module(_pkg)

from astrbot_plugin_longterm_memory.main import LongTermMemory  # noqa: E402


class FakeBase:
    INTEGRATION_API_VERSION = 1

    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self.saved = []

    def _get_config(self, key, default=None):
        return self.cfg.get(key, default)


class FakeRelationship(FakeBase):
    def __init__(self, score=47.0, enabled=True):
        super().__init__({
            "affection_enabled": enabled,
            "affection_level_thresholds": None,
        })
        self.score = score

    async def _load_affection(self, scope_id):
        return {"score": self.score, "last_update": 123.0}


class FakeClock(FakeBase):
    def __init__(self):
        super().__init__()
        self.clock = {"mode": "auto", "date": "", "time": "", "updated": 0.0, "reset_at": 0.0}

    async def _load_story_state(self, scope_id):
        return dict(self.clock)

    async def _save_story_state(self, scope_id, state):
        self.clock = dict(state)
        self.saved.append((scope_id, dict(state)))


async def test_relationship_snapshot_enabled():
    fake = FakeRelationship(score=47.0, enabled=True)
    snap = await LongTermMemory.integration_relationship_snapshot(fake, "scope-a")
    assert snap["contract_version"] == 1, snap
    assert snap["scope_id"] == "scope-a"
    assert snap["enabled"] is True
    assert snap["score"] == 47.0
    assert snap["level_cn"] == "朋友", snap
    assert snap["tone_hint"], snap
    assert snap["as_of"] == 123.0


async def test_relationship_snapshot_disabled_has_no_score():
    fake = FakeRelationship(score=47.0, enabled=False)
    snap = await LongTermMemory.integration_relationship_snapshot(fake, "scope-a")
    assert snap["enabled"] is False
    assert snap["score"] is None, snap
    assert snap["level_cn"] == ""


async def test_story_clock_sync_preserves_reset_at_and_skips_same():
    fake = FakeClock()
    fake.clock = {"mode": "story", "date": "2026-12-20", "time": "21:30",
                  "updated": 1.0, "reset_at": 123.0}
    ok = await LongTermMemory.integration_sync_story_clock(fake, "scope-a", "2026-12-20", "21:30")
    assert ok is True
    assert fake.saved == [], "相同叙事时间不应重复写"

    ok = await LongTermMemory.integration_sync_story_clock(fake, "scope-a", "2026-12-21", "08:00")
    assert ok is True
    assert fake.saved[-1][0] == "scope-a"
    state = fake.clock
    assert state["mode"] == "story"
    assert state["date"] == "2026-12-21"
    assert state["time"] == "08:00"
    assert state["reset_at"] == 123.0

    before = len(fake.saved)
    ok = await LongTermMemory.integration_sync_story_clock(fake, "scope-a", "bad-date", "25:99")
    assert ok is False
    assert len(fake.saved) == before


async def test_story_clock_snapshot_and_resolve_scope():
    fake = FakeClock()
    snap = await LongTermMemory.integration_story_clock_snapshot(fake, "scope-b")
    assert snap["contract_version"] == 1
    assert snap["mode"] == "auto"

    class FakeResolver(FakeBase):
        async def _get_scope_id(self, event):
            return "scope-from-event"

    assert await LongTermMemory.integration_resolve_scope(FakeResolver(), object()) == "scope-from-event"


def main():
    assert LongTermMemory.INTEGRATION_API_VERSION == 1
    tests = [
        test_relationship_snapshot_enabled,
        test_relationship_snapshot_disabled_has_no_score,
        test_story_clock_sync_preserves_reset_at_and_skips_same,
        test_story_clock_snapshot_and_resolve_scope,
    ]
    for fn in tests:
        asyncio.run(fn())
        print(f"  ok  {fn.__name__}")
    print(f"\n[OK] integration contract {len(tests)} tests passed")


if __name__ == "__main__":
    main()
