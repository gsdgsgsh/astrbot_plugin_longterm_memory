"""web.py 星图接口回归测试（stub astrbot.api.web，不依赖 AstrBot 运行时）。

覆盖：
- register_web_apis 里确实注册了 /astrbot_plugin_longterm_memory/starmap（GET）
- _api_starmap 返回的 JSON 结构（nodes/avatar/stats/scope_id）
- 缺少 scope 参数时返回 400
运行：python tests/test_web_starmap.py
"""
import asyncio
import json
import math
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ---------- 1) stub astrbot.api / astrbot.api.web ----------
class _Logger:
    def __getattr__(self, _name):
        def _noop(*_a, **_k):
            return None
        return _noop


_astrbot = types.ModuleType("astrbot")
_api = types.ModuleType("astrbot.api")
_api.logger = _Logger()
_astrbot.api = _api

_web = types.ModuleType("astrbot.api.web")


class _Request:
    def __init__(self):
        self.query = {}

    async def json(self, default=None):
        return default


_request = _Request()
_web.request = _request
_web.json_response = lambda data: {"kind": "json", "data": data}
_web.error_response = lambda msg, status_code=200: {"kind": "error", "msg": msg, "status": status_code}

sys.modules.setdefault("astrbot", _astrbot)
sys.modules.setdefault("astrbot.api", _api)
sys.modules.setdefault("astrbot.api.web", _web)

# ---------- 2) 载入 web.py（替换包内相对 import） ----------
_WEB_PATH = os.path.join(ROOT, "web.py")
with open(_WEB_PATH, encoding="utf-8") as _f:
    _src = _f.read()
_src = _src.replace(
    "from .affection import compute_level, estimate_score_from_stats",
    "compute_level = lambda *a, **k: {}\nestimate_score_from_stats = lambda *a, **k: 0.0",
)
_src = _src.replace(
    "from .starmap import avatar_initial, build_star_map",
    "import starmap as _starmap\n"
    "avatar_initial = _starmap.avatar_initial\n"
    "build_star_map = _starmap.build_star_map",
)
_src = _src.replace(
    "from .timeutil import normalize_narrative_date, resolve_narrative_date, resolve_narrative_time",
    "import timeutil as _timeutil\n"
    "normalize_narrative_date = _timeutil.normalize_narrative_date\n"
    "resolve_narrative_date = _timeutil.resolve_narrative_date\n"
    "resolve_narrative_time = _timeutil.resolve_narrative_time",
)
_src = _src.replace(
    "from .core import _importance_floor_for_text",
    "def _importance_floor_for_text(t):\n"
    "    return 5 if '生日' in str(t) else 1",
)
_src = _src.replace(
    "from . import consolidation",
    "import consolidation",
)
_ns = {"__name__": "web_under_test", "__file__": _WEB_PATH}
exec(compile(_src, "web.py", "exec"), _ns)  # noqa: S102
WebMixin = _ns["WebMixin"]

SCOPE = "webchat:FriendMessage:webchat!user!session"
NOW_TS = __import__("time").time()


def _mem(mid, text, emb=None, ts=None, importance=3):
    m = {
        "id": mid,
        "text": text,
        "type": "summary",
        "timestamp": ts if ts is not None else NOW_TS - 86400,
        "importance": importance,
        "salience": 0.6,
        "stability": 12.0,
        "access_count": 2,
        "tags": ["测试"],
    }
    if emb is not None:
        m["embedding"] = emb
    return m


class FakeWeb(WebMixin):
    def __init__(self, mems):
        self.memories = mems
        self.registered = []
        self.context = types.SimpleNamespace(register_web_api=self._reg)
        self._KV_MEMORIES_BACKUP_PREFIX = "ltm_memories_backup_"
        self._KV_REORG_PENDING_PREFIX = "ltm_reorg_pending_"

    def _reg(self, path, handler, methods, desc):
        self.registered.append((path, handler, tuple(methods), desc))

    async def _load_memories(self, _sid):
        return self.memories

    async def _load_hormones(self, _sid):
        return {"stress": 0.0, "bond": 0.0, "updated_at": 0.0}

    async def _load_sleep_report(self, _sid):
        return {}

    async def _load_buffer(self, _sid):
        return []

    async def _load_last_summary_time(self, _sid):
        return 0.0

    def _get_config(self, _key, default=None):
        return default


def test_route_registered():
    fake = FakeWeb([])
    fake.register_web_apis()
    paths = {p for p, _h, _m, _d in fake.registered}
    assert "/astrbot_plugin_longterm_memory/starmap" in paths, paths
    starmap_route = [r for r in fake.registered
                     if r[0] == "/astrbot_plugin_longterm_memory/starmap"][0]
    assert starmap_route[2] == ("GET",)
    assert starmap_route[1] == fake._api_starmap


def test_starmap_ok():
    mems = [        _mem("m1", "用户喜欢猫", emb=[1.0, 0.0, 0.0]),
        _mem("m2", "用户养了两只猫", emb=[0.9, 0.2, 0.0], ts=NOW_TS - 2 * 86400),
        _mem("m3", "用户是程序员", emb=[0.0, 1.0, 0.0], ts=NOW_TS - 30 * 86400),
        {"id": "raw1", "text": "原始记录", "type": "raw", "timestamp": NOW_TS},
    ]
    fake = FakeWeb(mems)
    _request.query = {"scope": SCOPE}
    resp = asyncio.run(fake._api_starmap())
    assert resp["kind"] == "json", resp
    data = resp["data"]
    assert data["scope_id"] == SCOPE
    assert isinstance(data["nodes"], list) and len(data["nodes"]) == 3
    assert data["stats"]["total"] == 3
    assert data["stats"]["with_embedding"] == 3
    assert data["projection"] == "pca3d"
    av = data["avatar"]
    assert av["text"] and 0 <= av["hue"] < 360
    node = data["nodes"][0]
    for key in ("id", "text", "x", "y", "z", "ts", "age_days", "importance",
                "salience", "stability", "access_count", "tags", "size", "brightness"):
        assert key in node, key
    # 不能把 raw 类记忆混进来
    assert all(n["id"] != "raw1" for n in data["nodes"])


def test_starmap_cache_and_invalidate():
    mems = [
        _mem("m1", "用户喜欢猫", emb=[1.0, 0.0, 0.0]),
        _mem("m2", "用户在学咖啡", emb=[0.9, 0.2, 0.0], ts=NOW_TS - 2 * 86400),
    ]
    fake = FakeWeb(mems)
    _request.query = {"scope": SCOPE}
    r1 = asyncio.run(fake._api_starmap())
    r2 = asyncio.run(fake._api_starmap())
    assert r1["kind"] == "json" and r2["kind"] == "json"
    assert r1["data"] is r2["data"], "同一份记忆应命中缓存"

    fake.memories[0]["text"] = "改过的内容"
    r3 = asyncio.run(fake._api_starmap())
    assert r3["data"] is not r1["data"], "记忆变化后必须失效"
    assert any(n["text"] == "改过的内容" for n in r3["data"]["nodes"])


def test_missing_scope():
    fake = FakeWeb([_mem("m1", "x", emb=[1, 0, 0])])
    _request.query = {}
    resp = asyncio.run(fake._api_starmap())
    assert resp["kind"] == "error" and resp["status"] == 400, resp


def test_invalid_scope():
    fake = FakeWeb([])
    _request.query = {"scope": "bad/scope"}
    resp = asyncio.run(fake._api_starmap())
    assert resp["kind"] == "error" and resp["status"] == 400, resp


def test_sanitize_old_backup_narrative_time():
    import datetime
    ts = datetime.datetime(2026, 11, 14, 12, 0, 0).timestamp()
    out = WebMixin._sanitize_memory_entry({
        "text": "用户昨天去了医院",
        "type": "summary",
        "timestamp": ts,
        "narrative_time": "昨天",
    })
    assert out["narrative_time"] == "昨天"
    assert out["narrative_date"] == "2026-11-13", out


def test_memories_api_old_narrative_fallback():
    import datetime
    ts = datetime.datetime(2026, 11, 14, 12, 0, 0).timestamp()
    old = {
        "id": "old1", "text": "用户昨天去了医院", "type": "summary",
        "timestamp": ts, "importance": 3, "tags": [], "narrative_time": "昨天",
    }
    fake = FakeWeb([old])
    fake._resolve_scope = lambda: (SCOPE, None)
    fake.get_kv_data = lambda _key, default=None: asyncio.sleep(0, result=default)

    _request.query = {"scope": SCOPE}
    resp = asyncio.run(fake._api_get_memories())
    assert resp["kind"] == "json", resp
    item = resp["data"]["memories"][0]
    assert item["narrative_time"] == "昨天"
    assert item["narrative_date"] == "2026-11-13", item


def test_sanitize_preserves_brain_fields():
    mem = {
        "id": "brain1", "text": "用户喜欢猫", "type": "summary",
        "timestamp": 1700000000.0, "importance": 4, "tags": ["宠物"],
        "embedding": [1.0, 0.0], "schema_version": 2,
        "salience": 0.71, "arousal": 0.8, "valence": -0.6,
        "stability": 12.5, "difficulty": 0.3, "access_count": 3,
        "last_access": 1700000100.0, "confidence": 0.9,
        "source": "summary", "consolidated": True,
        "links": [{"to": "other", "w": 0.7, "last": 1700000000.0}],
        "revisions": [{"at": 1700000000.0, "kind": "sleep_merge", "count": 2}],
        "merged_from": ["old1"], "archived": True,
        "archived_at": 1700000200.0, "archive_reason": "sleep_stale",
    }
    out = WebMixin._sanitize_memory_entry(mem)
    for key in ("salience", "arousal", "valence", "stability", "access_count",
                "last_access", "confidence", "source", "consolidated", "archived",
                "archive_reason", "links", "revisions", "merged_from"):
        assert key in out, key
    assert out["salience"] == 0.71 and out["stability"] == 12.5
    assert out["access_count"] == 3 and out["archived"] is True
    assert out["links"][0]["to"] == "other"
    assert out["merged_from"] == ["old1"]
    # 字符串 "false" 不能被当成已归档
    bogus = WebMixin._sanitize_memory_entry({
        "text": "普通记忆", "timestamp": 1700000000.0, "archived": "false",
    })
    assert bogus["archived"] is False


def test_sanitize_rejects_bad_embedding_and_preserves_facts():
    out = WebMixin._sanitize_memory_entry({
        "text": "用户对花生过敏", "timestamp": 1700000000.0,
        "embedding": [1.0, math.nan],
        "evidence_count": 4,
        "facts": [{"text": "对花生过敏", "embedding": [1.0, 0.0]}],
    })
    assert "embedding" not in out and out.get("_embed_failed") is True
    assert out["evidence_count"] == 4
    assert out["facts"][0]["text"] == "对花生过敏"
    assert WebMixin._sanitize_memory_entry({"text": "x" * 5000}) == {}


def test_sanitize_affection_2917_compat():
    out = WebMixin._sanitize_affection_entry({
        "score": 12.5, "total_interactions": 7, "positive_count": 6,
        "negative_count": 1,
        "history": [{"delta": 0.5, "reason": "主动分享",
                     "timestamp": 1700000000.0, "score_after": 12.5}],
    })
    assert out["score"] == 12.5
    assert out["total_interactions"] == 7
    assert out["history"][0]["reason"] == "主动分享"
    assert WebMixin._sanitize_affection_entry({}) == {}


def test_health_metrics():
    mems = [
        _mem("m1", "用户喜欢猫", emb=[1.0, 0.0]),
        {"id": "m2", "text": "缺向量记忆", "type": "summary", "timestamp": NOW_TS},
        {"id": "m3", "text": "归档记忆", "type": "summary", "timestamp": NOW_TS,
         "embedding": [0.0, 1.0], "archived": True},
    ]
    fake = FakeWeb(mems)
    _request.query = {"scope": SCOPE}
    resp = asyncio.run(fake._api_health())
    assert resp["kind"] == "json", resp
    h = resp["data"]["health"]
    assert h["total"] == 3 and h["archived"] == 1
    assert h["with_embedding"] == 2 and h["missing_embedding"] == 1
    assert h["summary"] == 3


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
