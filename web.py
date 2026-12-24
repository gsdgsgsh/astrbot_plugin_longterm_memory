"""界面模块：AstrBot 插件 Web API（register_web_api）+ 用户命令。

v2.9.0 起，本插件的管理界面已并入 AstrBot Dashboard：
  - 前端页面放在 pages/<page_name>/（由 Dashboard 以受限 iframe 加载）
  - 后端接口通过 context.register_web_api() 注册，路由以插件名为前缀
  - 认证由 Dashboard 统一负责（request.username 即当前登录用户），
    因此不再需要独立端口、静态 Token、TOTP、session/CSRF 等自建鉴权

参考：https://docs.astrbot.app/dev/star/guides/plugin-pages.html
"""
import asyncio
import hashlib
import json
import math
import re
import time
import uuid
import traceback

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .affection import compute_level, estimate_score_from_stats
from .core import _importance_floor_for_text
from .starmap import avatar_initial, build_star_map
from .timeutil import normalize_narrative_date, resolve_narrative_date, resolve_narrative_time
from . import consolidation


# 插件名（作为所有 Web 路由的前缀，必须是插件目录名）
PLUGIN_NAME = "astrbot_plugin_longterm_memory"

# 统一对外错误文案（不泄漏内部细节）
_SAFE_ERROR_MSG = "Internal server error"
# Scope ID 校验：只拒绝**控制字符**与**路径分隔符**，其余一律放行。
# scope_id 仅用作 KV 键后缀（不参与任何文件路径），过窄的白名单反而会误伤：
# AstrBot 各平台的 umo 可能包含 ! . @ 甚至中文，例如内置 WebChat 的
# "webchat:FriendMessage:webchat!user!session"——早期只允许 [A-Za-z0-9_:-]，
# 这类作用域在管理页会**全部返回 400**，表现为"记忆和数据都加载不出来"。
_SCOPE_ID_RE = re.compile(r"^[^\x00-\x1f\x7f/\\]{1,512}$")
# Prompt 模板最大长度（10KB），防止恶意注入超长文本
_MAX_PROMPT_TEMPLATE_LENGTH = 10 * 1024
# 重试嵌入超时（秒）
_EMBED_RETRY_TIMEOUT = 30
# 导出备份的规模上限：作用域数与记忆总条数都要封顶。
# 只限作用域数不够——每个作用域可能有上百条记忆（500×200=10 万条），
# 单次 JSON 响应会大到拖垮 bridge / HTTP。
_EXPORT_MAX_SCOPES = 500
_EXPORT_MAX_MEMORIES = 20000
# 导入备份时单条记忆文本的长度上限（正常记忆 ≤200 字，留足余量）
_MAX_IMPORT_TEXT_LEN = 4000
_MAX_IMPORT_SCOPES = 200
_MAX_IMPORT_MEMORIES = 5000
_MAX_IMPORT_PROFILE_LEN = 10000
_MAX_EMBED_DIM = 8192
# 重建画像时喂给 LLM 的记忆条数上限（比日常增量的窗口更大）
_PROFILE_REGEN_ITEMS = 60


def _validate_scope_id(sid: str) -> bool:
    """校验 scope_id 仅包含安全字符，防止路径/键注入。"""
    return bool(sid) and bool(_SCOPE_ID_RE.match(sid))


def _route(path: str) -> str:
    """拼接带插件名前缀的注册路由。"""
    return f"/{PLUGIN_NAME}/{path.lstrip('/')}"


def _starmap_fingerprint(sid: str, memories) -> str:
    """星图缓存指纹：只包含会影响布局/文字/重要度/向量的字段。

    刻意不含 salience/stability/access_count（这些会被召回高频改写），
    否则缓存会一直失效；它们的变化由缓存的 TTL 兜底刷新。
    """
    h = hashlib.sha1()
    h.update(str(sid).encode("utf-8"))
    for mem in memories or []:
        if not isinstance(mem, dict) or mem.get("type") != "summary":
            continue
        h.update(str(mem.get("id") or "").encode("utf-8"))
        h.update(str(mem.get("timestamp") or "").encode("utf-8"))
        h.update(str(mem.get("importance") or "").encode("utf-8"))
        h.update(str(bool(mem.get("archived"))).encode("utf-8"))
        h.update(str(mem.get("text") or "").strip().encode("utf-8"))
        tags = mem.get("tags") or []
        if isinstance(tags, list):
            h.update("|".join(str(t) for t in tags).encode("utf-8"))
        emb = mem.get("embedding")
        if isinstance(emb, (list, tuple)) and emb:
            h.update(str(len(emb)).encode("utf-8"))
            try:
                for idx in (0, len(emb) // 2, len(emb) - 1):
                    h.update(f"{float(emb[idx]):.6f}".encode("utf-8"))
            except (TypeError, ValueError, IndexError):
                pass
    return h.hexdigest()


class WebMixin:
    """Dashboard 插件 Web API 与命令处理。"""

    # ======================== 路由注册 ========================
    def register_web_apis(self):
        """注册全部插件 Web API（在 __init__ 中调用一次）。

        Note: Dashboard 的 bridge 只提供 apiGet / apiPost，因此所有写操作
        一律走 POST，不注册 DELETE/PUT 路由。
        """
        try:
            reg = self.context.register_web_api
        except Exception as e:  # pragma: no cover - 旧版 AstrBot 无此 API
            logger.error(f"[长期记忆] 当前 AstrBot 不支持 register_web_api，管理页不可用: {e}")
            return

        routes = [
            ("stats", self._api_stats, ["GET"], "记忆统计概览"),
            ("overview", self._api_overview, ["GET"], "总览页聚合数据"),
            ("scopes", self._api_scopes, ["GET"], "作用域列表"),
            ("story", self._api_story, ["GET"], "故事时间状态"),
            ("memories", self._api_get_memories, ["GET"], "读取指定作用域的记忆"),
            ("raw/add", self._api_add_raw_memory, ["POST"], "注入原始记忆（剧情事件，强制注入）"),
            ("starmap", self._api_starmap, ["GET"], "记忆星图 3D 点云数据"),
            ("buffer", self._api_get_buffer, ["GET"], "读取待总结的对话缓冲区"),
            ("memories/clear", self._api_clear_scope, ["POST"], "清空指定作用域全部数据"),
            ("memory/delete", self._api_delete_memory, ["POST"], "删除单条记忆"),
            ("memory/retry", self._api_retry_embed, ["POST"], "重新生成单条记忆的嵌入"),
            ("memory/retry-all", self._api_retry_all, ["POST"], "一键补嵌全部失败记忆（后台任务）"),
            ("memory/delete-failed", self._api_delete_failed, ["POST"], "删除嵌入失败的记忆"),
            ("embed/info", self._api_embed_info, ["GET"], "Embedding 诊断信息"),
            ("embed/test", self._api_embed_test, ["POST"], "测试 Embedding 连通性"),
            ("health", self._api_health, ["GET"], "记忆健康面板"),
            ("memories/fact-index", self._api_fact_index, ["POST"], "为旧记忆补齐事实级索引"),
            ("reembed", self._api_reembed, ["POST"], "换 embedding 模型后全量重嵌"),
            ("chroma/reindex", self._api_chroma_reindex, ["POST"], "把已有向量回填到 ChromaDB"),
            ("job/status", self._api_job_status, ["GET"], "后台任务进度"),
            ("memory/update", self._api_update_memory, ["POST"], "编辑单条记忆"),
            ("memories/reorganize", self._api_reorganize, ["POST"], "重整记忆（合并/拆分话题，可回滚）"),
            ("memories/sleep", self._api_sleep, ["POST"], "睡眠式整理（合并近重复/归档低价值，可恢复）"),
            ("memories/archive", self._api_archive_memory, ["POST"], "归档/恢复单条记忆"),
            ("memories/restore-backup", self._api_restore_backup, ["POST"], "回滚到重整前的备份"),
            ("memories/migrate", self._api_migrate_memories, ["POST"], "把记忆迁移/复制到另一个作用域"),
            ("export", self._api_export_backup, ["GET"], "导出全部数据备份（JSON）"),
            ("import", self._api_import_backup, ["POST"], "从备份导入数据"),
            ("profile/regenerate", self._api_regenerate_profile, ["POST"], "从现有记忆重新生成画像"),
            ("profile", self._api_get_profile, ["GET"], "读取用户画像"),
            ("profile/save", self._api_set_profile, ["POST"], "保存用户画像"),
            ("affection", self._api_get_affection, ["GET"], "读取亲密度"),
            ("affection/set", self._api_set_affection, ["POST"], "手动设定亲密度分数"),
            ("affection/reevaluate", self._api_reevaluate_affection, ["POST"], "让 AI 按既有互动重新评估亲密度"),
            ("config", self._api_get_config, ["GET"], "读取插件配置"),
            ("config/defaults", self._api_get_config_defaults, ["GET"], "读取各配置项的默认值"),
            ("config/save", self._api_set_config, ["POST"], "保存插件配置"),
        ]
        for path, handler, methods, desc in routes:
            try:
                reg(_route(path), handler, methods, desc)
            except Exception as e:
                logger.warning(f"[长期记忆] 注册 Web API '{path}' 失败: {e}")
        logger.info(f"[长期记忆] 已注册 {len(routes)} 个 Dashboard 插件 API")

    # ======================== 内部工具 ========================
    def _resolve_scope(self):
        """从 query 取并校验 scope 参数，返回 (scope_id, 错误响应)。"""
        sid = (request.query.get("scope", "") or "").strip()
        if not sid:
            return "", error_response("缺少 scope 参数", status_code=400)
        if not _validate_scope_id(sid):
            return "", error_response("scope 参数非法", status_code=400)
        return sid, None

    async def _read_json(self) -> dict:
        payload = await request.json(default={})
        return payload if isinstance(payload, dict) else {}

    # ======================== 只读接口 ========================
    async def _api_stats(self):
        """总览统计。"""
        try:
            snap = await self.get_kv_data("ltm_page_overview_snapshot", None)
            if isinstance(snap, dict) and isinstance(snap.get("payload"), dict):
                sp = snap["payload"].get("stats")
                if isinstance(sp, dict):
                    sp = dict(sp)
                    sp["username"] = request.username
                    return json_response(sp)
            scopes = await self._get_all_scopes()
            # 防御：作用域极多时限制统计范围，避免逐个 KV 读取拖慢接口
            if len(scopes) > 500:
                logger.debug(f"[长期记忆] 作用域数量过多（{len(scopes)}），统计仅处理前 500 个")
                scopes = scopes[:500]
            total = sc = rc = fc = 0
            aff_enabled = self._get_config("affection_enabled", False)
            aff_count = 0
            for sid in scopes:
                # 注意用 is not None 判断缓存命中：空列表也是有效缓存
                mems = self._memory_cache.get(sid)
                if mems is None:
                    mems = await self._load_memories(sid)
                for m in mems:
                    total += 1
                    if m.get("type") == "summary":
                        sc += 1
                    elif m.get("type") == "raw":
                        rc += 1
                    if m.get("_embed_failed"):
                        fc += 1
                if aff_enabled:
                    try:
                        aff = await self._load_affection(sid)
                        if aff.get("total_interactions", 0) > 0:
                            aff_count += 1
                    except Exception:
                        pass
            result = {
                "total_memories": total,
                "summary_count": sc,
                "raw_count": rc,
                "embed_failed_count": fc,
                "scope_count": len(scopes),
                "memory_limit": self._get_config("memory_limit", 500),
                "keep_raw": self._get_config("keep_raw_messages", False),
                "embedding_ready": self._get_embedding_provider() is not None,
                "memory_scope": self._get_config("memory_scope", "user"),
                "username": request.username,
            }
            if aff_enabled:
                result["affection_enabled"] = True
                result["affection_tracked_scopes"] = aff_count
            return json_response(result)
        except Exception as e:
            logger.warning(f"[长期记忆] 统计异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_overview(self):
        """总览页聚合数据：持久快照 + 后台刷新，避免 0.5 核服务器每次重扫全库。"""
        try:
            key = "ltm_page_overview_snapshot"
            snap = await self.get_kv_data(key, None)
            if isinstance(snap, dict) and isinstance(snap.get("payload"), dict):
                dirty = bool(getattr(self, "_overview_dirty", False))
                try:
                    age = time.time() - float(snap.get("timestamp") or 0)
                except (TypeError, ValueError):
                    age = 9999
                if dirty or age > 30:
                    self._schedule_overview_refresh()
                return json_response(snap["payload"])
            payload = await self._compute_overview_payload(request.username)
            await self.put_kv_data(key, {"timestamp": time.time(), "payload": payload})
            self._overview_dirty = False
            return json_response(payload)
        except Exception as e:
            logger.warning(f"[长期记忆] 总览聚合异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    def _schedule_overview_refresh(self):
        task = getattr(self, "_overview_refresh_task", None)
        if task is not None and not task.done():
            return

        async def _runner():
            await asyncio.sleep(0.5)
            try:
                payload = await self._compute_overview_payload("")
                await self.put_kv_data(
                    "ltm_page_overview_snapshot",
                    {"timestamp": time.time(), "payload": payload},
                )
                self._overview_dirty = False
            except Exception as e:
                logger.debug(f"[长期记忆] 总览后台刷新失败: {e}")

        try:
            self._overview_refresh_task = asyncio.create_task(_runner())
        except RuntimeError:
            pass

    async def _compute_overview_payload(self, username: str = ""):
        from datetime import datetime, timedelta

        scopes = await self._get_all_scopes()
        today = datetime.now().date()
        days = [today - timedelta(days=i) for i in range(13, -1, -1)]
        labels = [d.strftime("%m-%d") for d in days]
        buckets = {lab: 0 for lab in labels}
        scope_rows = []
        total = sc = rc = fc = 0
        aff_enabled = self._get_config("affection_enabled", False)
        aff_count = 0
        for sid in scopes:
            mems = self._memory_cache.get(sid)
            if mems is None:
                mems = await self._load_memories(sid)
            buf = self._buffer_cache.get(sid)
            if buf is None:
                buf = await self._load_buffer(sid)
            scope_rows.append({
                "scope_id": sid,
                "memory_count": len(mems),
                "summary_count": sum(1 for m in mems if m.get("type") == "summary"),
                "buffer_count": len(buf),
            })
            for m in mems:
                total += 1
                if m.get("type") == "summary":
                    sc += 1
                elif m.get("type") == "raw":
                    rc += 1
                if m.get("_embed_failed"):
                    fc += 1
                try:
                    ts = float(m.get("timestamp") or 0)
                    if ts:
                        lab = datetime.fromtimestamp(ts).strftime("%m-%d")
                        if lab in buckets:
                            buckets[lab] += 1
                except (TypeError, ValueError, OSError):
                    pass
            if aff_enabled:
                try:
                    aff = await self._load_affection(sid)
                    if aff.get("total_interactions", 0) > 0:
                        aff_count += 1
                except Exception:
                    pass
        stats = {
            "total_memories": total,
            "summary_count": sc,
            "raw_count": rc,
            "embed_failed_count": fc,
            "scope_count": len(scopes),
            "memory_limit": self._get_config("memory_limit", 500),
            "keep_raw": self._get_config("keep_raw_messages", False),
            "embedding_ready": self._get_embedding_provider() is not None,
            "memory_scope": self._get_config("memory_scope", "user"),
            "username": username,
        }
        if aff_enabled:
            stats["affection_enabled"] = True
            stats["affection_tracked_scopes"] = aff_count
        return {
            "stats": stats,
            "scopes": scope_rows,
            "scope_count": len(scope_rows),
            "memory_scope": stats["memory_scope"],
            "trend": [buckets[lab] for lab in labels],
            "trend_labels": labels,
        }

    async def _api_scopes(self):
        """作用域列表（含记忆/缓冲计数）。"""
        try:
            snap = await self.get_kv_data("ltm_page_overview_snapshot", None)
            if isinstance(snap, dict) and isinstance(snap.get("payload"), dict):
                sp = snap["payload"]
                if isinstance(sp.get("scopes"), list):
                    return json_response({
                        "scopes": sp["scopes"],
                        "memory_scope": sp.get("memory_scope", ""),
                        "scope_count": sp.get("scope_count", len(sp["scopes"])),
                    })
            scopes = await self._get_all_scopes()
            result = []
            for sid in scopes:
                mems = self._memory_cache.get(sid)
                if mems is None:
                    mems = await self._load_memories(sid)
                buf = self._buffer_cache.get(sid)
                if buf is None:
                    buf = await self._load_buffer(sid)
                result.append({
                    "scope_id": sid,
                    "memory_count": len(mems),
                    "summary_count": sum(1 for m in mems if m.get("type") == "summary"),
                    "buffer_count": len(buf),
                })
            return json_response({
                "scopes": result,
                # 一并返回当前隔离模式：memory_scope=user 时每个用户只有一个作用域，
                # 页面上"只有一个/没有会话作用域"是预期行为而非数据丢失
                "memory_scope": self._get_config("memory_scope", "user"),
                "scope_count": len(result),
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 作用域列表异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_story(self):
        """查看某个作用域的故事时间状态。"""
        try:
            sid = str(request.query.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            state = await self._load_story_state(sid)
            latest = ""
            time_part = ""
            try:
                mems = await self._load_memories(sid)
                dated = []
                for m in mems:
                    nd = str(m.get("narrative_date") or "").strip()
                    if nd:
                        dated.append((float(m.get("timestamp") or 0), nd, str(m.get("narrative_time") or "")))
                if dated:
                    _, latest, _ = max(dated)
                    time_part = next(
                        (str(m.get("narrative_at") or "").split("T", 1)[1]
                         for m in mems if str(m.get("narrative_at") or "").startswith(latest + "T")),
                        "",
                    )
            except Exception:
                pass
            return json_response({
                "scope": sid,
                "mode": state.get("mode") or "auto",
                "date": state.get("date") or "",
                "time": state.get("time") or "",
                "latest_date": latest,
                "latest_time": time_part,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 故事时间查询失败: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_get_memories(self):
        """读取指定作用域的记忆列表（按时间倒序）。"""
        try:
            sid, err = self._resolve_scope()
            if err:
                return err
            mems = await self._load_memories(sid)
            def _narrative_date(m):
                stored = str(m.get("narrative_date") or "").strip()
                if stored:
                    return stored
                # 兼容 2.9.17 等旧记忆：只有 narrative_time，没有绝对日期
                return resolve_narrative_date(
                    m.get("narrative_time", ""), m.get("timestamp") or time.time())

            items = [{
                "id": m.get("id"),
                "text": m.get("text"),
                "type": m.get("type"),
                "timestamp": m.get("timestamp"),
                "_embed_failed": m.get("_embed_failed", False),
                "importance": m.get("importance", 3),
                "tags": m.get("tags", []),
                "narrative_time": m.get("narrative_time", "") or "",
                "narrative_date": _narrative_date(m),
                "narrative_at": m.get("narrative_at", "") or "",
                "narrative_mode": m.get("narrative_mode", "") or "",
                "raw_memory": bool(m.get("raw_memory")),
                "always_inject": bool(m.get("always_inject")),
                "archived": bool(m.get("archived")),
                "evidence_count": int(m.get("evidence_count") or 1),
            } for m in mems]
            items.sort(key=lambda x: x.get("timestamp") or 0, reverse=True)
            # 附带"是否存在重整备份"，供页面显示回滚入口
            # 只读轻量元数据；完整备份含 embedding（2~3MB），不能每次列表都解码+deepcopy
            # 旧备份没有元数据时按旧逻辑读一次并补写元数据，之后即走快路径
            meta_key = getattr(self, "_KV_MEMORIES_BACKUP_META_PREFIX", "ltm_memories_backup_meta_") + sid
            backup_meta = await self.get_kv_data(meta_key, None)
            if isinstance(backup_meta, dict):
                has_backup = True
                backup_time = float(backup_meta.get("timestamp") or 0)
            else:
                backup = await self.get_kv_data(
                    getattr(self, "_KV_MEMORIES_BACKUP_PREFIX", "ltm_memories_backup_") + sid, None
                )
                has_backup = isinstance(backup, dict) and isinstance(backup.get("memories"), list)
                backup_time = float(backup.get("timestamp") or 0) if has_backup else 0
                if has_backup:
                    try:
                        await self.put_kv_data(meta_key, {
                            "timestamp": backup_time,
                            "count": len(backup.get("memories") or []),
                            "reason": str(backup.get("reason") or ""),
                        })
                    except Exception:
                        pass
            try:
                pending = await self.get_kv_data(self._KV_REORG_PENDING_PREFIX + sid, None)
                pending_texts = (pending or {}).get("texts") if isinstance(pending, dict) else None
                reorg_pending = len([t for t in (pending_texts or []) if isinstance(t, str) and t.strip()])
            except Exception:
                reorg_pending = 0
            return json_response({
                "memories": items,
                "scope_id": sid,
                "has_backup": has_backup,
                "backup_time": backup_time,
                "reorg_pending": reorg_pending,
                "hormones": await self._load_hormones(sid),
                "sleep": await self._load_sleep_report(sid),
                "archived_count": sum(1 for m in mems if m.get("archived")),
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 获取记忆异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_starmap(self):
        """记忆星图：把当前作用域的总结记忆布局成 3D 点云。

        布局里的 PCA 在 500 条 × 1024 维时约 400ms，所以：
        - 按 scope + 记忆指纹缓存，记忆没变就直接返回上次结果
        - 放到线程里跑，避免阻塞事件循环
        """
        try:
            sid, err = self._resolve_scope()
            if err:
                return err
            mems = await self._load_memories(sid)
            now = time.time()
            fingerprint = _starmap_fingerprint(sid, mems)
            cache = getattr(self, "_starmap_cache", None)
            if cache is None:
                cache = {}
                self._starmap_cache = cache
            hit = cache.get(sid)
            if hit and hit[0] == fingerprint and now - hit[1] < 120:
                return json_response(hit[2])

            if hasattr(asyncio, "to_thread"):
                data = await asyncio.to_thread(build_star_map, mems, now)
            else:  # Python < 3.9 兜底
                data = build_star_map(mems, now=now)
            data["scope_id"] = sid
            data["avatar"] = avatar_initial(sid)
            cache[sid] = (fingerprint, now, data)
            if len(cache) > 8:
                oldest = min(cache, key=lambda k: cache[k][1])
                cache.pop(oldest, None)
            return json_response(data)
        except Exception as e:
            logger.warning(f"[长期记忆] 星图数据异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_get_buffer(self):
        """只读展示待总结缓冲区，便于排查"为什么没有生成新记忆"。"""
        try:
            sid, err = self._resolve_scope()
            if err:
                return err
            buf = await self._load_buffer(sid)
            items = [{
                "role": i.get("role", "?"),
                "preview": (i.get("content", "") or "")[:200],
                "timestamp": i.get("timestamp", 0),
            } for i in buf[-60:]]
            return json_response({
                "scope_id": sid,
                "count": len(buf),
                "user_rounds": sum(1 for i in buf if i.get("role") == "user"),
                "items": items,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 获取缓冲区异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_get_profile(self):
        try:
            sid, err = self._resolve_scope()
            if err:
                return err
            profile = await self._load_profile(sid)
            return json_response({"scope_id": sid, "profile": profile})
        except Exception as e:
            logger.warning(f"[长期记忆] 获取画像异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_get_affection(self):
        try:
            sid, err = self._resolve_scope()
            if err:
                return err
            data = await self._load_affection(sid)
            # 按历史互动量估算"若一开始就用当前参数"应得的分数（仅供参考，不落库）
            try:
                alpha = float(self._get_config("affection_ema_alpha", 0.4))
                divisor = float(self._get_config("affection_difficulty_divisor", 200.0))
            except (TypeError, ValueError):
                alpha, divisor = 0.4, 200.0
            estimated = estimate_score_from_stats(data, alpha, divisor)
            return json_response({
                "scope_id": sid,
                "affection": data,
                "estimated_score": estimated,
                "estimate_level_cn": compute_level(
                    estimated, self._get_config("affection_level_thresholds", None)
                ).get("level_cn", ""),
                "estimate_basis": {
                    "total_interactions": data.get("total_interactions", 0),
                    "positive_count": data.get("positive_count", 0),
                    "negative_count": data.get("negative_count", 0),
                    "alpha": alpha,
                    "divisor": divisor,
                },
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 获取好感度异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_reevaluate_affection(self):
        """让 LLM 依据既有互动记录重新判定亲密度（后台任务）。"""
        try:
            payload = await self._read_json()
            sid = str(payload.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            job = self._job("affection")
            if job["running"]:
                return error_response("AI 评估正在进行中", status_code=409)
            job.update({
                "running": True, "scope": sid, "total": 1, "done": 0, "ok": 0,
                "failed": 0, "error": "", "message": "AI 正在评估既有互动…",
                "started_at": time.time(), "finished_at": 0.0,
            })
            job["task"] = asyncio.create_task(self._run_reevaluate_affection(sid, job))
            return json_response({"started": True})
        except Exception as e:
            logger.warning(f"[长期记忆] 启动 AI 亲密度评估异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _run_reevaluate_affection(self, scope: str, job: dict):
        try:
            res = await self._reevaluate_affection(scope, job)
            if res.get("ok"):
                job["ok"] = 1
                job["message"] = (
                    f"AI 评估完成：{res['old_score']} → {res['score']}（{res['level_cn']}）"
                    + (f" · {res['reason']}" if res.get("reason") else "")
                )
                job["result"] = {
                    "old_score": res["old_score"], "score": res["score"],
                    "level_cn": res["level_cn"], "reason": res.get("reason", ""),
                }
            else:
                job["failed"] = 1
                job["message"] = job.get("error") or "AI 评估未生效"
        except Exception as e:
            job["failed"] = 1
            job["error"] = str(e)
            logger.warning(f"[长期记忆] AI 亲密度评估失败: {e}")
        finally:
            job["running"] = False
            job["done"] = 1
            job["finished_at"] = time.time()

    async def _api_set_affection(self):
        """手动设定亲密度分数。

        用途：分数是在旧规则（增益系数 0.15、每日上限 10）下累积的，普遍偏低；
        升级后可以一次性修正到符合实际关系的水平，之后继续自然增长。
        """
        try:
            payload = await self._read_json()
            sid = str(payload.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            try:
                score = float(payload.get("score"))
            except (TypeError, ValueError):
                return error_response("score 必须是数字", status_code=400)
            if not (-100.0 <= score <= 100.0):
                return error_response("score 必须在 -100 ~ 100 之间", status_code=400)

            lock = self._get_affection_lock(sid)
            async with lock:
                aff = await self._load_affection(sid)
                old_score = float(aff.get("score", 0.0) or 0.0)
                info = compute_level(score, self._get_config("affection_level_thresholds", None))
                aff["score"] = round(score, 1)
                aff["level"] = info.get("level", "stranger")
                aff["level_cn"] = info.get("level_cn", "陌生人")
                aff["last_update"] = time.time()
                history = aff.get("history", [])
                history.append({
                    "delta": round(score - old_score, 2),
                    "reason": "手动调整",
                    "timestamp": time.time(),
                    "score_after": round(score, 1),
                    "level_after": info.get("level_cn", ""),
                })
                aff["history"] = history[-30:]
                await self._save_affection(sid, aff)
            logger.info(
                f"[好感度] 手动调整 ({sid}): {old_score:.1f} → {score:.1f}（{info.get('level_cn','')}）"
            )
            return json_response({
                "success": True,
                "old_score": round(old_score, 1),
                "score": round(score, 1),
                "level_cn": info.get("level_cn", ""),
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 设定亲密度异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    # ======================== 配置读写 ========================
    # 配置键白名单（移除自建 WebUI 后不再包含 webui_* / totp_enabled）
    _ALLOWED_KEYS = {
        "memory_limit", "retrieve_top_k", "similarity_threshold",
        "memory_eviction_strategy", "summary_topic_boundary_enabled",
        "retrieve_diversity_lambda",
        "context_window_tokens", "chromadb_enabled", "enable_rerank",
        "memory_scope", "memory_person", "summary_trigger_rounds", "summary_interval_seconds",
        "min_summary_rounds", "keep_raw_messages",
        "embedding_provider_id", "rerank_provider_id",
        "summary_prompt_template", "memory_inject_position",
        "max_single_memory_chars", "max_memory_context_length",
        "llm_timeout_seconds", "llm_max_retries", "summary_fallback_provider_id",
        "profile_enabled", "profile_prompt_template", "profile_inject_position",
        "profile_max_chars", "profile_update_interval_hours", "min_profile_summaries",
        "affection_enabled", "affection_eval_cooldown_seconds",
        "affection_ema_alpha", "affection_daily_cap",
        "affection_rule_eval_rounds", "affection_difficulty_divisor",
        "affection_inject_position", "affection_analysis_prompt_template",
        "affection_level_thresholds",
        "memory_decay_enabled", "memory_decay_lambda",
        "memory_importance_enabled", "memory_importance_weight",
        "memory_conflict_detection_enabled", "memory_conflict_similarity_threshold",
        "persona_drift_enabled",
        # ---- 类脑记忆（v2.10.0） ----
        "brain_enabled", "brain_forgetting_model", "brain_access_boost",
        "brain_access_flush_seconds", "brain_salience_enabled",
        "brain_amygdala_enabled", "brain_amygdala_weight",
        "brain_hormone_enabled", "brain_hormone_weight",
        "brain_hormone_stress_half_life_hours", "brain_hormone_bond_half_life_hours",
        "brain_sleep_enabled", "brain_sleep_interval_hours",
        "brain_sleep_duplicate_threshold", "brain_sleep_archive_days",
        "brain_sleep_protect_importance",
        "brain_link_enabled", "brain_link_threshold", "brain_link_cap",
        "brain_spread_enabled", "brain_spread_hops", "brain_spread_decay",
        "brain_assoc_boost", "brain_wm_enabled", "brain_wm_capacity",
        "brain_wm_tau_minutes",
    }
    _INT_KEYS = {
        "memory_limit", "retrieve_top_k", "context_window_tokens",
        "summary_trigger_rounds", "summary_interval_seconds", "min_summary_rounds",
        "max_single_memory_chars", "max_memory_context_length",
        "llm_timeout_seconds", "llm_max_retries",
        "profile_max_chars", "profile_update_interval_hours", "min_profile_summaries",
        "affection_eval_cooldown_seconds", "affection_rule_eval_rounds",
        "brain_access_flush_seconds", "brain_link_cap", "brain_spread_hops",
        "brain_wm_capacity", "brain_wm_tau_minutes",
        "brain_sleep_archive_days", "brain_sleep_protect_importance",
    }
    _FLOAT_KEYS = {
        "similarity_threshold", "retrieve_diversity_lambda",
        "affection_ema_alpha", "affection_daily_cap",
        "affection_difficulty_divisor", "memory_importance_weight",
        "memory_decay_lambda",
        "memory_conflict_similarity_threshold",
        "brain_access_boost", "brain_link_threshold", "brain_spread_decay",
        "brain_assoc_boost", "brain_amygdala_weight",
        "brain_hormone_weight", "brain_hormone_stress_half_life_hours",
        "brain_hormone_bond_half_life_hours",
        "brain_sleep_interval_hours", "brain_sleep_duplicate_threshold",
    }
    _BOOL_KEYS = {
        "enable_rerank", "keep_raw_messages", "profile_enabled", "affection_enabled",
        "chromadb_enabled", "memory_decay_enabled", "memory_importance_enabled",
        "memory_conflict_detection_enabled",
        "persona_drift_enabled",
        "summary_topic_boundary_enabled",
        "brain_enabled", "brain_salience_enabled", "brain_link_enabled",
        "brain_spread_enabled", "brain_wm_enabled",
        "brain_amygdala_enabled", "brain_hormone_enabled",
        "brain_sleep_enabled",
    }
    _PROMPT_TEMPLATE_KEYS = {
        "summary_prompt_template", "profile_prompt_template",
        "affection_analysis_prompt_template",
    }
    _INJECT_POSITIONS = ("system_prompt", "extra_user_content")

    _CONFIG_KEYS = [
        "memory_scope", "memory_person", "memory_limit", "retrieve_top_k", "similarity_threshold",
        "memory_eviction_strategy", "summary_topic_boundary_enabled",
        "retrieve_diversity_lambda",
        "context_window_tokens", "chromadb_enabled",
        "summary_trigger_rounds", "summary_interval_seconds", "min_summary_rounds",
        "keep_raw_messages", "summary_prompt_template", "memory_inject_position",
        "max_single_memory_chars", "max_memory_context_length",
        "llm_timeout_seconds", "llm_max_retries",
        "embedding_provider_id", "rerank_provider_id", "summary_fallback_provider_id",
        "enable_rerank",
        "profile_enabled", "profile_prompt_template", "profile_inject_position",
        "profile_max_chars", "profile_update_interval_hours", "min_profile_summaries",
        "persona_drift_enabled",
        "affection_enabled", "affection_eval_cooldown_seconds", "affection_ema_alpha",
        "affection_daily_cap", "affection_rule_eval_rounds",
        "affection_difficulty_divisor", "affection_inject_position",
        "affection_analysis_prompt_template", "affection_level_thresholds",
        "memory_decay_enabled", "memory_decay_lambda",
        "memory_importance_enabled", "memory_importance_weight",
        "memory_conflict_detection_enabled",
        "memory_conflict_similarity_threshold",
        # ---- 类脑记忆（v2.10.0） ----
        "brain_enabled", "brain_forgetting_model", "brain_access_boost",
        "brain_access_flush_seconds", "brain_salience_enabled",
        "brain_amygdala_enabled", "brain_amygdala_weight",
        "brain_hormone_enabled", "brain_hormone_weight",
        "brain_hormone_stress_half_life_hours", "brain_hormone_bond_half_life_hours",
        "brain_sleep_enabled", "brain_sleep_interval_hours",
        "brain_sleep_duplicate_threshold", "brain_sleep_archive_days",
        "brain_sleep_protect_importance",
        "brain_link_enabled", "brain_link_threshold", "brain_link_cap",
        "brain_spread_enabled", "brain_spread_hops", "brain_spread_decay",
        "brain_assoc_boost", "brain_wm_enabled", "brain_wm_capacity",
        "brain_wm_tau_minutes",
    ]

    async def _api_get_config(self):
        try:
            return json_response({"config": {k: self._get_config(k) for k in self._CONFIG_KEYS}})
        except Exception as e:
            logger.warning(f"[长期记忆] 读取配置异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_get_config_defaults(self):
        """返回 _conf_schema.json 中各项的默认值。

        供管理页「↺ 恢复默认」逐项使用——比 AstrBot 插件页的"整体恢复默认"安全得多：
        后者会顺带把 profile_enabled / affection_enabled / persona_drift_enabled
        等默认值为 false 的开关一起关掉。
        """
        try:
            import json as _json
            from pathlib import Path
            schema_path = Path(__file__).resolve().parent / "_conf_schema.json"
            schema = _json.loads(schema_path.read_text(encoding="utf-8"))
            defaults = {}
            for k in self._CONFIG_KEYS:
                item = schema.get(k)
                if isinstance(item, dict) and "default" in item:
                    defaults[k] = item["default"]
            return json_response({"defaults": defaults})
        except Exception as e:
            logger.warning(f"[长期记忆] 读取配置默认值失败: {e}")
            return error_response("读取默认值失败", status_code=500)

    async def _api_set_config(self):
        try:
            data = await self._read_json()
            raw_cfg = data.get("config")
            if not isinstance(raw_cfg, dict):
                return error_response("请求体需为 {config: {...}}", status_code=400)

            updated = []
            for k, v in raw_cfg.items():
                if k not in self._ALLOWED_KEYS:
                    logger.warning(f"[长期记忆] 拒绝未授权的配置键: {k}")
                    continue
                if k in self._INT_KEYS:
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        continue
                elif k in self._FLOAT_KEYS:
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        continue
                elif k in self._BOOL_KEYS:
                    if not isinstance(v, bool):
                        continue
                if k == "memory_eviction_strategy" and v not in ("importance", "fifo"):
                    logger.warning(f"[长期记忆] 拒绝非法淘汰策略: {v}")
                    continue
                if k == "brain_forgetting_model" and v not in ("fsrs", "exp"):
                    logger.warning(f"[长期记忆] 拒绝非法遗忘模型: {v}")
                    continue
                if k == "memory_person" and v not in ("third", "first_third", "first_second"):
                    logger.warning(f"[长期记忆] 拒绝非法 memory_person: {v}")
                    continue
                if k == "memory_scope" and v not in ("user", "group_user", "user_bot", "conversation"):
                    logger.warning(f"[长期记忆] 拒绝非法 memory_scope: {v}")
                    continue
                if k in ("memory_inject_position", "profile_inject_position",
                         "affection_inject_position") and v not in self._INJECT_POSITIONS:
                    logger.warning(f"[长期记忆] 拒绝非法注入位置: {v}")
                    continue
                if k in self._PROMPT_TEMPLATE_KEYS and isinstance(v, str) and len(v) > _MAX_PROMPT_TEMPLATE_LENGTH:
                    logger.warning(f"[长期记忆] 拒绝过长的 Prompt 模板 '{k}'")
                    continue
                try:
                    self.config[k] = v
                    updated.append(k)
                except Exception:
                    continue

            if updated:
                if {"embedding_provider_id", "rerank_provider_id", "enable_rerank"} & set(updated):
                    self._embedding_provider = None
                    self._embedding_provider_loaded = False
                    self._rerank_provider = None
                    self._rerank_provider_loaded = False
                if "chromadb_enabled" in updated:
                    self._init_chromadb()
                try:
                    if hasattr(self.config, "save_config"):
                        self.config.save_config()
                except Exception as e:
                    logger.warning(f"[长期记忆] 配置持久化失败: {e}")
            return json_response({"success": True, "updated_keys": updated})
        except Exception as e:
            logger.warning(f"[长期记忆] 保存配置异常: {traceback.format_exc()}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    # ======================== 写操作 ========================
    async def _api_set_profile(self):
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            text = data.get("profile", "")
            if not isinstance(text, str):
                return error_response("profile 必须是字符串", status_code=400)
            if len(text) > 10000:
                return error_response("profile 长度不能超过 10000 字符", status_code=400)
            await self._save_profile(sid, text)
            return json_response({"success": True, "scope_id": sid})
        except Exception as e:
            logger.warning(f"[长期记忆] 保存画像异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_delete_memory(self):
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            mid = str(data.get("id", "") or "").strip()
            if not _validate_scope_id(sid) or not mid:
                return error_response("scope/id 参数非法", status_code=400)
            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                new = [m for m in mems if m.get("id") != mid]
                deleted = len(mems) - len(new)
                if deleted:
                    await self._save_memories_internal(sid, new)
            if deleted and not new:
                await self._unregister_scope(sid)
            if deleted and self._get_config("chromadb_enabled", False):
                await self._chroma_delete_memory(sid, mid)
            return json_response({"deleted": deleted})
        except Exception as e:
            logger.warning(f"[长期记忆] 删除记忆异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_retry_embed(self):
        """重新生成单条记忆的嵌入（带超时，避免 embedding API 卡死导致请求挂起）。"""
        try:
            import asyncio
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            mid = str(data.get("id", "") or "").strip()
            if not _validate_scope_id(sid) or not mid:
                return error_response("scope/id 参数非法", status_code=400)
            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                target = next((m for m in mems if m.get("id") == mid and m.get("_embed_failed")), None)
                if not target:
                    return error_response("该记忆未标记为嵌入失败或不存在", status_code=404)
                text = target.get("text", "")
            if not text:
                return error_response("记忆内容为空，无法嵌入", status_code=400)
            try:
                emb = await asyncio.wait_for(self._embed_text(text), timeout=_EMBED_RETRY_TIMEOUT)
            except asyncio.TimeoutError:
                return error_response(f"Embedding 生成超时（{_EMBED_RETRY_TIMEOUT}s），请检查 Provider 网络", status_code=504)
            if not emb:
                return error_response(
                    "Embedding 生成失败：请检查 Embedding Provider 是否可用"
                    "（配置 embedding_provider_id 或确认已配置嵌入模型）",
                    status_code=500,
                )
            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                for m in mems:
                    if m.get("id") == mid:
                        m["embedding"] = emb
                        m.pop("_embed_failed", None)
                        await self._save_memories_internal(sid, mems)
                        if self._get_config("chromadb_enabled", False):
                            try:
                                await self._chroma_upsert_memory(
                                    sid, mid, text, emb,
                                    m.get("type", "summary"), m.get("importance", 3),
                                    m.get("tags", []) or [],
                                    m.get("timestamp", time.time()),
                                    m.get("narrative_time", ""),
                                )
                            except Exception:
                                pass
                        logger.info(f"[长期记忆] WebUI 手动补嵌成功 (id={mid[:8]})")
                        return json_response({"success": True, "id": mid})
            return error_response("更新失败：记忆可能已被删除", status_code=500)
        except Exception as e:
            logger.warning(f"[长期记忆] 手动补嵌异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_clear_scope(self):
        """清空指定作用域的全部数据（记忆/缓冲/画像/好感度/时间戳）。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            await self._bump_scope_epoch(sid)
            async with self._get_buffer_lock(sid):
                await self._save_buffer_internal(sid, [])
            # 清空前自动快照，避免误操作导致永久丢失
            backed_up = await self._backup_memories_snapshot(sid, "管理页清空作用域")
            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                count = len(mems)
                await self._save_memories_internal(sid, [])
            async with self._get_profile_lock(sid):
                await self._save_profile_internal(sid, "")
            aff_cache = getattr(self, "_affection_cache", None)
            if aff_cache is not None:
                aff_cache.pop(sid, None)
            await self.delete_kv_data(self._KV_AFFECTION_PREFIX + sid)
            await self.delete_kv_data(self._KV_AFFECTION_DAILY_PREFIX + sid)
            await self.delete_kv_data(self._KV_HORMONE_PREFIX + sid)
            await self.delete_kv_data(self._KV_SLEEP_LAST_PREFIX + sid)
            await self.delete_kv_data(self._KV_SLEEP_REPORT_PREFIX + sid)
            await self.delete_kv_data(self._KV_CONFIRM_PREFIX + sid)
            await self.delete_kv_data(self._KV_PENDING_PERSONA + sid)
            await self._clear_story_state(sid)
            await self._save_last_summary_time(sid, 0.0)
            await self._save_profile_last_update(sid, 0.0)
            await self._save_profile_anchor(sid, 0.0)
            self._memory_cache.pop(sid, None)
            self._buffer_cache.pop(sid, None)
            self._profile_cache.pop(sid, None)
            hc = getattr(self, "_hormone_cache", None)
            if hc is not None:
                hc.pop(sid, None)
            rc = getattr(self, "_retrieval_cache", None)
            if rc:
                rc.clear()
            for pool in (self._buffer_locks, self._memory_locks,
                         self._profile_locks, getattr(self, "_affection_locks", {})):
                if isinstance(pool, dict):
                    pool.pop(sid, None)
            self._dim_check_triggered.discard(sid)
            if self._get_config("chromadb_enabled", False):
                await self._chroma_delete_scope(sid)
            await self._unregister_scope(sid)
            logger.info(f"[长期记忆] Dashboard 已清除 {sid} 的全部数据")
            return json_response({"deleted": count})
        except Exception as e:
            logger.warning(f"[长期记忆] 清除作用域异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    # ======================== 嵌入诊断与批量补嵌 ========================
    # 批量补嵌的批大小：一次 API 调用处理多条，兼顾速度与单次响应体大小
    _EMBED_BATCH_SIZE = 8
    # 批间轻微节流，降低触发上游限流的概率
    _EMBED_BATCH_DELAY = 0.15

    def _job(self, name: str = "embed") -> dict:
        """后台任务状态槽（懒初始化）。name: embed / profile / reorg。"""
        jobs = getattr(self, "_jobs", None)
        if jobs is None:
            jobs = {}
            self._jobs = jobs
        job = jobs.get(name)
        if job is None:
            job = {
                "running": False, "scope": "", "total": 0, "done": 0,
                "ok": 0, "failed": 0, "error": "", "message": "",
                "started_at": 0.0, "finished_at": 0.0, "task": None,
            }
            jobs[name] = job
        return job

    @staticmethod
    def _job_public(job: dict) -> dict:
        return {k: v for k, v in job.items() if k != "task"}

    async def _collect_failed(self, scope: str = "") -> list:
        """收集待补嵌项：[(scope_id, mem_id, text), ...]。scope 为空表示全部作用域。"""
        scopes = [scope] if scope else await self._get_all_scopes()
        pending = []
        for sid in scopes:
            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                for m in mems:
                    if m.get("_embed_failed") and str(m.get("text") or "").strip():
                        pending.append((sid, m.get("id"), m.get("text")))
        return pending

    async def _run_retry_all(self, scope: str):
        """后台批量补嵌：分批调用 embedding，逐批写回并更新进度。"""
        job = self._job()
        try:
            pending = await self._collect_failed(scope)
            job["total"] = len(pending)
            if not pending:
                job["error"] = ""
                return
            for i in range(0, len(pending), self._EMBED_BATCH_SIZE):
                chunk = pending[i:i + self._EMBED_BATCH_SIZE]
                vecs = await self._embed_texts([c[2] for c in chunk], max_retries=1)
                # 按作用域聚合写回，减少加锁次数
                by_scope = {}
                for (sid, mid, text), vec in zip(chunk, vecs):
                    if vec is not None:
                        by_scope.setdefault(sid, []).append((mid, text, vec))
                for sid, items in by_scope.items():
                    async with self._get_memory_lock(sid):
                        mems = await self._load_memories_internal(sid)
                        index = {m.get("id"): m for m in mems}
                        for mid, _text, vec in items:
                            m = index.get(mid)
                            if m is not None:
                                m["embedding"] = vec
                                m.pop("_embed_failed", None)
                        await self._save_memories_internal(sid, mems)
                if self._get_config("chromadb_enabled", False):
                    for sid, items in by_scope.items():
                        for mid, text, vec in items:
                            try:
                                await self._chroma_upsert_memory(
                                    sid, mid, text, vec, "summary", 3, [], time.time(), "",
                                )
                            except Exception:
                                pass
                ok = sum(1 for v in vecs if v is not None)
                job["ok"] += ok
                job["failed"] += (len(chunk) - ok)
                job["done"] = i + len(chunk)
                if i + self._EMBED_BATCH_SIZE < len(pending):
                    await asyncio.sleep(self._EMBED_BATCH_DELAY)
        except Exception:
            job["error"] = "批量补嵌过程中出现异常，详见 AstrBot 日志"
            logger.warning(f"[长期记忆] 批量补嵌异常: {traceback.format_exc()}")
        finally:
            job["running"] = False
            job["finished_at"] = time.time()
            logger.info(
                f"[长期记忆] 批量补嵌结束：成功 {job['ok']} / 失败 {job['failed']} / 共 {job['total']}"
            )

    async def _api_embed_info(self):
        """Embedding 诊断信息：Provider 状态、维度、最近失败原因。"""
        try:
            p = self._get_embedding_provider()
            info = {
                "ready": p is not None,
                "provider_id": self._provider_id_of(p) if p is not None else "",
                "class_name": type(p).__name__ if p is not None else "",
                "dim": None,
                "last_error": getattr(self, "_embed_last_error", "") or "",
                "cache_size": len(getattr(self, "_embed_cache", None) or {}),
                "chromadb": self._chroma_status(),
                "chromadb_enabled": bool(self._get_config("chromadb_enabled", False)),
            }
            if p is not None:
                try:
                    dim_fn = getattr(p, "get_dim", None)
                    if callable(dim_fn):
                        info["dim"] = int(dim_fn())
                except Exception:
                    pass
            return json_response(info)
        except Exception as e:
            logger.warning(f"[长期记忆] Embedding 诊断异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_chroma_reindex(self):
        """把 KV 里已有的向量回填到 ChromaDB 集合。

        背景：ChromaDB 只在**新增记忆**时写入向量。若先前用 NumPy 后端、后来才开启
        chromadb_enabled，历史记忆的向量不在集合里；而检索时 Chroma 一旦返回结果
        就直接使用（不会回退 NumPy），表现为"老记忆检索不到"。此接口做一次性回填。
        """
        try:
            if not self._get_config("chromadb_enabled", False):
                return error_response("未启用 ChromaDB（chromadb_enabled=false）", status_code=400)
            if not getattr(self, "_chroma_client", None):
                return error_response("ChromaDB 未初始化成功，请查看启动日志", status_code=400)
            payload = await self._read_json()
            sid = str(payload.get("scope", "") or "").strip()
            if sid and not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            scopes = [sid] if sid else await self._get_all_scopes()
            done = 0
            total = 0
            skipped = 0
            for s in scopes:
                if not s or not _validate_scope_id(s):
                    skipped += 1
                    continue
                try:
                    mems = await self._load_memories(s)
                except Exception:
                    skipped += 1
                    continue
                n = 0
                for m in mems:
                    emb = m.get("embedding")
                    if not emb:
                        skipped += 1
                        continue
                    try:
                        await self._chroma_upsert_memory(
                            s, m.get("id"), m.get("text", ""), emb,
                            m.get("type", "summary"), m.get("importance", 3),
                            m.get("tags", []) or [], m.get("timestamp", time.time()),
                            m.get("narrative_time", ""),
                        )
                        n += 1
                    except Exception as e:
                        skipped += 1
                        logger.warning(f"[长期记忆] 回填向量失败 ({s}): {e}")
                total += n
                if n:
                    done += 1
            logger.info(f"[长期记忆] ChromaDB 回填完成：{done} 个作用域 / {total} 条向量（跳过 {skipped}）")
            return json_response({"scopes": done, "memories": total, "skipped": skipped})
        except Exception as e:
            logger.warning(f"[长期记忆] 回填向量异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_embed_test(self):
        """对 Embedding Provider 发一次真实探针请求，返回维度与耗时。"""
        try:
            # 探针要测试当前配置，而不是复用一个可能来自旧模型的实例
            self._invalidate_embedding_provider()
            p = self._get_embedding_provider()
            if p is None:
                return error_response(
                    "未找到可用的 Embedding Provider：请在插件配置中指定 embedding_provider_id，"
                    "或确认 AstrBot 已配置嵌入模型",
                    status_code=503,
                )
            started = time.time()
            try:
                res = await asyncio.wait_for(p.get_embeddings(["嵌入连通性测试"]), timeout=30)
            except asyncio.TimeoutError:
                return error_response("Embedding 调用超时（30s），请检查 Provider 网络或额度", status_code=504)
            except Exception as e:
                return error_response(f"Embedding 调用失败：{e}", status_code=502)
            if not res or not res[0]:
                return error_response("Embedding 返回空向量", status_code=502)
            return json_response({
                "success": True,
                "dim": len(res[0]),
                "elapsed_ms": int((time.time() - started) * 1000),
            })
        except Exception as e:
            logger.warning(f"[长期记忆] Embedding 连通性测试异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_health(self):
        """记忆健康指标：向量覆盖、重复、超长、归档、可整理候选。"""
        try:
            sid, err = self._resolve_scope()
            if err:
                return err
            mems = await self._load_memories(sid)
            buf = await self._load_buffer(sid)
            summary = [m for m in mems if m.get("type") == "summary"]
            raw = [m for m in mems if m.get("type") == "raw"]
            archived = [m for m in mems if m.get("archived")]
            missing = [m for m in mems if not m.get("embedding")]
            failed = [m for m in mems if m.get("_embed_failed")]
            with_facts = [m for m in mems
                          if isinstance(m.get("facts"), list) and m.get("facts")]
            lengths = [len(str(m.get("text") or "")) for m in mems]
            dims = {}
            for m in mems:
                emb = m.get("embedding")
                if isinstance(emb, (list, tuple)) and emb:
                    dims[len(emb)] = dims.get(len(emb), 0) + 1
            try:
                dup_thr = float(self._get_config("brain_sleep_duplicate_threshold", 0.94))
            except (TypeError, ValueError):
                dup_thr = 0.94
            try:
                archive_days = int(self._get_config("brain_sleep_archive_days", 120))
            except (TypeError, ValueError):
                archive_days = 120
            try:
                protect_imp = int(self._get_config("brain_sleep_protect_importance", 4))
            except (TypeError, ValueError):
                protect_imp = 4
            try:
                dup_clusters = len(consolidation.cluster_duplicates(mems, dup_thr))
            except Exception:
                dup_clusters = 0
            try:
                archivable = len(consolidation.archive_candidates(
                    mems, time.time(), archive_days, protect_imp))
            except Exception:
                archivable = 0
            timestamps = [float(m.get("timestamp") or 0) for m in mems if m.get("timestamp")]
            last = await self._load_last_summary_time(sid)
            sleep = await self._load_sleep_report(sid)
            total = len(mems)
            issues = []
            if missing:
                issues.append(f"{len(missing)} 条记忆缺向量，无法参与语义检索")
            if failed:
                issues.append(f"{len(failed)} 条记忆嵌入失败")
            if dup_clusters:
                issues.append(f"{dup_clusters} 组近重复记忆，可运行睡眠整理")
            if lengths and max(lengths) > 200:
                issues.append(f"最长记忆 {max(lengths)} 字，可能被注入截断")
            if archived:
                issues.append(f"{len(archived)} 条已归档（不参与检索，可恢复）")
            score = 100.0
            if total:
                score -= min(35.0, 35.0 * len(missing) / total)
                score -= min(20.0, 20.0 * len(failed) / total)
                score -= min(15.0, 5.0 * dup_clusters)
                if lengths and max(lengths) > 200:
                    score -= 10.0
                score -= min(10.0, 10.0 * len(archived) / total)
            score = max(0, min(100, int(round(score))))
            return json_response({
                "scope_id": sid,
                "health": {
                    "score": score,
                    "total": total,
                    "summary": len(summary),
                    "raw": len(raw),
                    "active": total - len(archived),
                    "archived": len(archived),
                    "with_embedding": total - len(missing),
                    "missing_embedding": len(missing),
                    "embed_failed": len(failed),
                    "with_facts": len(with_facts),
                    "dims": dims,
                    "avg_length": int(sum(lengths) / len(lengths)) if lengths else 0,
                    "max_length": max(lengths) if lengths else 0,
                    "duplicate_clusters": dup_clusters,
                    "archivable": archivable,
                    "oldest": min(timestamps) if timestamps else 0,
                    "newest": max(timestamps) if timestamps else 0,
                    "buffer_count": len(buf),
                    "last_summary": last,
                    "sleep": sleep if isinstance(sleep, dict) else {},
                    "issues": issues,
                },
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 健康检查异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_fact_index(self):
        """后台补齐事实索引；立即返回，进度用 job/status 查询。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if sid and not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            scopes = [sid] if sid else await self._get_all_scopes()
            scopes = [x for x in scopes if x and _validate_scope_id(x)]
            job = self._job("facts")
            if job.get("running"):
                return error_response("已有事实索引任务正在运行", status_code=409)
            counts = {}
            total = 0
            for s in scopes:
                try:
                    counts[s] = len(await self._load_memories(s))
                    total += counts[s]
                except Exception:
                    counts[s] = 0
            if total <= 0:
                return json_response({"started": False, "total": 0, "msg": "没有需要处理的记忆"})
            job.update({
                "running": True, "scope": sid or "*", "total": total, "done": 0,
                "ok": 0, "failed": 0, "error": "", "message": "正在补齐事实索引…",
                "started_at": time.time(), "finished_at": 0.0,
            })
            job["task"] = asyncio.create_task(self._run_fact_index(scopes, counts, job))
            return json_response({"started": True, "total": total, "scopes": len(scopes)})
        except Exception as e:
            logger.warning(f"[长期记忆] 启动事实索引异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _run_fact_index(self, scopes: list, counts: dict, job: dict):
        try:
            for s in scopes:
                st = await self._index_fact_memories(s)
                job["ok"] += int(st.get("indexed") or 0)
                job["failed"] += int(st.get("errors") or 0)
                job["done"] += int(counts.get(s) or 0)
                job["message"] = f"正在补齐事实索引：{job['done']} / {job['total']}"
                await asyncio.sleep(0.05)
            job["message"] = f"事实索引完成：新增 {job['ok']} / 失败 {job['failed']}"
            logger.info(
                f"[长期记忆] 事实索引补齐：{job['ok']} 条记忆 / {len(scopes)} 个作用域"
            )
        except Exception:
            job["error"] = "事实索引过程中出现异常，详见 AstrBot 日志"
            logger.warning(f"[长期记忆] 事实索引异常: {traceback.format_exc()}")
        finally:
            job["running"] = False
            job["finished_at"] = time.time()

    async def _api_reembed(self):
        """换 embedding 模型后，对当前/全部作用域的所有记忆重新生成向量。"""
        try:
            # 必须在取 Provider 前失效缓存：否则换模型后仍可能复用旧客户端/旧模型
            self._invalidate_embedding_provider()
            p = self._get_embedding_provider()
            if p is None:
                return error_response("未找到可用的 Embedding Provider", status_code=503)
            job = self._job("reembed")
            if job.get("running"):
                return error_response("已有全量重嵌任务正在运行", status_code=409)
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if sid and not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            scopes = [sid] if sid else await self._get_all_scopes()
            scopes = [s for s in scopes if s and _validate_scope_id(s)]
            pending = 0
            for s in scopes:
                try:
                    mems = await self._load_memories(s)
                except Exception:
                    continue
                pending += sum(1 for m in mems if str(m.get("text") or "").strip())
            if pending == 0:
                return json_response({"started": False, "total": 0,
                                      "msg": "没有需要重嵌的记忆"})
            job.update({
                "running": True, "scope": sid or "*", "total": pending, "done": 0,
                "ok": 0, "failed": 0, "error": "", "message": "正在备份并准备重嵌…",
                "started_at": time.time(), "finished_at": 0.0,
            })
            job["task"] = asyncio.create_task(self._run_reembed(scopes, job))
            return json_response({"started": True, "total": pending})
        except Exception as e:
            logger.warning(f"[长期记忆] 启动全量重嵌异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _run_reembed(self, scopes: list, job: dict):
        try:
            for sid in scopes:
                try:
                    await self._backup_memories_snapshot(sid, "换 embedding 模型前自动备份")
                except Exception as e:
                    logger.warning(f"[长期记忆] 重嵌前备份失败（继续）: {sid}: {e}")
            # 换模型后旧 embedding 缓存必须失效
            ec = getattr(self, "_embed_cache", None)
            if isinstance(ec, dict):
                ec.clear()
            pending = []
            for sid in scopes:
                try:
                    mems = await self._load_memories(sid)
                except Exception:
                    continue
                for m in mems:
                    text = str(m.get("text") or "").strip()
                    if text and m.get("id"):
                        pending.append((sid, m.get("id"), text))
            job["total"] = len(pending)
            chunk_size = 8
            vecs_by_scope = {}
            for i in range(0, len(pending), chunk_size):
                chunk = pending[i:i + chunk_size]
                try:
                    vecs = await self._embed_texts([c[2] for c in chunk], max_retries=1)
                except Exception as e:
                    vecs = []
                    logger.warning(f"[长期记忆] 全量重嵌批次失败: {e}")
                for (sid, mid, _text), vec in zip(chunk, vecs):
                    if vec is not None:
                        vecs_by_scope.setdefault(sid, {})[str(mid)] = self._normalize_vector(vec)
                job["done"] = min(len(pending), i + len(chunk))
                job["message"] = f"正在重嵌 {job['done']} / {job['total']}"
                await asyncio.sleep(0)

            # 每个作用域只写一次 KV，避免每 8 条就序列化整库导致事件循环卡顿。
            updated_total = 0
            updated_scopes = []
            for sid, vmap in vecs_by_scope.items():
                try:
                    updated = 0
                    async with self._get_memory_lock(sid):
                        mems = await self._load_memories_internal(sid)
                        index = {str(m.get("id")): m for m in mems if isinstance(m, dict)}
                        for mid, vec in vmap.items():
                            m = index.get(mid)
                            if m is not None:
                                m["embedding"] = vec
                                m.pop("_embed_failed", None)
                                # 旧模型事实向量不能留在新模型空间
                                m.pop("facts", None)
                                updated += 1
                        if updated:
                            await self._save_memories_internal(sid, mems)
                    if updated:
                        updated_total += updated
                        updated_scopes.append(sid)
                except Exception as e:
                    logger.warning(f"[长期记忆] 重嵌写回失败 {sid}: {e}")
            job["ok"] = updated_total
            job["failed"] = max(0, len(pending) - updated_total)

            # 事实索引也必须用新模型重建，否则会混用旧向量。
            for sid in updated_scopes:
                try:
                    st = await self._index_fact_memories(sid)
                    job["message"] = (
                        f"重嵌完成，正在重建事实索引：{st.get('indexed', 0)} 条"
                    )
                except Exception as e:
                    logger.warning(f"[长期记忆] 重嵌后事实索引失败 {sid}: {e}")

            if self._get_config("chromadb_enabled", False):
                for sid in scopes:
                    try:
                        mems = await self._load_memories(sid)
                        await self._chroma_rebuild_scope(sid, mems)
                    except Exception as e:
                        logger.warning(f"[长期记忆] 重嵌后 Chroma 重建失败 {sid}: {e}")
            job["message"] = f"重嵌完成：成功 {job['ok']} / 失败 {job['failed']}"
        except Exception:
            job["error"] = "全量重嵌过程中出现异常，详见 AstrBot 日志"
            logger.warning(f"[长期记忆] 全量重嵌异常: {traceback.format_exc()}")
        finally:
            job["running"] = False
            job["finished_at"] = time.time()
            logger.info(f"[长期记忆] 全量重嵌结束：{job.get('ok', 0)} 成功 / {job.get('failed', 0)} 失败")

    async def _api_retry_all(self):
        """一键补嵌：启动后台任务，立即返回；进度用 embed/status 查询。"""
        try:
            job = self._job()
            if job.get("running"):
                return error_response("已有补嵌任务正在运行，请等待其完成", status_code=409)
            data = await self._read_json()
            scope = str(data.get("scope", "") or "").strip()
            if scope and not _validate_scope_id(scope):
                return error_response("scope 参数非法", status_code=400)
            pending = await self._collect_failed(scope)
            job.update({
                "running": True, "scope": scope, "total": len(pending), "done": 0,
                "ok": 0, "failed": 0, "error": "", "started_at": time.time(),
                "finished_at": 0.0,
            })
            if not pending:
                job["running"] = False
                job["finished_at"] = time.time()
                return json_response({"started": False, "total": 0, "msg": "没有需要补嵌的记忆"})
            job["task"] = asyncio.create_task(self._run_retry_all(scope))
            return json_response({"started": True, "total": len(pending), "scope": scope})
        except Exception as e:
            logger.warning(f"[长期记忆] 启动批量补嵌异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_job_status(self):
        """后台任务进度（embed / profile / reorg）。"""
        try:
            jobs = getattr(self, "_jobs", None) or {}
            out = {name: self._job_public(job) for name, job in jobs.items()}
            out.setdefault("embed", self._job_public(self._job("embed")))
            return json_response({"jobs": out})
        except Exception as e:
            logger.warning(f"[长期记忆] 查询任务进度异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_delete_failed(self):
        """删除（指定作用域或全部）嵌入失败的记忆。"""
        try:
            data = await self._read_json()
            scope = str(data.get("scope", "") or "").strip()
            if scope and not _validate_scope_id(scope):
                return error_response("scope 参数非法", status_code=400)
            if self._job().get("running"):
                return error_response("补嵌任务运行中，请先等待完成再删除", status_code=409)
            scopes = [scope] if scope else await self._get_all_scopes()
            removed = 0
            for sid in scopes:
                gone_ids = []
                async with self._get_memory_lock(sid):
                    mems = await self._load_memories_internal(sid)
                    keep = [m for m in mems if not m.get("_embed_failed")]
                    gone = len(mems) - len(keep)
                    if gone:
                        gone_ids = [m.get("id") for m in mems if m.get("_embed_failed") and m.get("id")]
                        await self._save_memories_internal(sid, keep)
                        removed += gone
                if gone_ids and self._get_config("chromadb_enabled", False):
                    await self._chroma_delete_memories(sid, gone_ids)
            logger.info(f"[长期记忆] 已删除 {removed} 条嵌入失败的记忆")
            return json_response({"removed": removed})
        except Exception as e:
            logger.warning(f"[长期记忆] 删除失败记忆异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    # ======================== 旧数据调整（编辑 / 重建画像 / 重整记忆） ========================
    @staticmethod
    def _fallback_split_raw_text(text: str, max_items: int = 20) -> list:
        """LLM 不可用时，长段落至少按句号/换行拆成可独立检索的原始事件。"""
        raw = str(text or "").strip()
        if not raw:
            return []
        parts = re.split(r"(?<=[。！？!?；;\n])", raw)
        chunks = [p.strip() for p in parts if p and p.strip()]
        if len(chunks) <= 1:
            return [raw]
        if len(chunks) > max_items:
            tail = "".join(chunks[max_items - 1:]).strip()
            chunks = chunks[:max_items - 1] + ([tail] if tail else [])
        return chunks

    def _parse_split_output(self, out: str, original: str) -> list:
        """解析 LLM 的 JSON 字符串数组；兼容 memories/items 对象与代码块。"""
        s = str(out or "").strip()
        s = re.sub(r"^```(?:json|markdown|text)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s).strip()
        if not s or s.startswith(("抱歉", "我无法", "作为AI", "作为一个")):
            return []
        candidates = []
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                parsed = parsed.get("memories") or parsed.get("items") or parsed.get("events")
            if isinstance(parsed, list):
                candidates = parsed
        except Exception:
            start, end = s.find("["), s.rfind("]")
            if start >= 0 and end > start:
                try:
                    parsed = json.loads(s[start:end + 1])
                    if isinstance(parsed, list):
                        candidates = parsed
                except Exception:
                    pass
            if not candidates:
                # 模型没按 JSON 输出：如果只有一段，至少当润色结果保存
                return [s] if 4 <= len(s) <= 2000 else []
        pieces = []
        for item in candidates:
            if isinstance(item, dict):
                item = item.get("text") or item.get("summary") or item.get("content") or ""
            item = str(item or "").strip().strip('"').strip("'").strip()
            if not item or len(item) < 2 or len(item) > 2000:
                continue
            if item not in pieces:
                pieces.append(item)
            if len(pieces) >= 20:
                break
        return pieces

    async def _polish_and_split_raw_text(self, text: str, scope_id: str) -> list:
        """可选：用当前 LLM 润色并把长段落拆成多条自包含原始事件；失败返回 []。"""
        try:
            provider_id = await self._get_llm_provider_id(scope_id)
            if not provider_id:
                return []
            prompt = (
                "你是剧情记忆编辑。下面是一大段「原始记忆」，请同时完成：\n"
                "A. 润色表达，使其自然、清晰、可直接作为角色当前剧情背景；\n"
                "B. 按事件拆分成多条独立的、自包含的记忆。\n"
                "硬性要求：\n"
                "1. 只改写和拆分，不新增任何事件、人物、时间、地点、因果、心理活动或评价；\n"
                "2. 保留原文全部事实、数字、专名、约定、细节和叙述视角，每条细节至少进入一条；\n"
                "3. 同一事件的连续动作可合并；不同时间/地点/事件拆开；每条不依赖其他条目也能读懂；\n"
                "4. 每条尽量 15–120 字，最多 20 条；如果原文本来就是单一事件，就输出 1 条；\n"
                "5. 不要写分析、标题、编号、Markdown；只输出 JSON 字符串数组，例如 "
                '["事件一……","事件二……"]。\n\n'
                "原始记忆：\n" + str(text or "").strip()
            )
            try:
                timeout = min(90.0, max(10.0, float(self._get_config("llm_timeout_seconds", 60))))
            except (TypeError, ValueError):
                timeout = 60.0
            resp = await asyncio.wait_for(
                self.context.llm_generate(chat_provider_id=provider_id, prompt=prompt),
                timeout=timeout,
            )
            out = str(getattr(resp, "completion_text", "") or "").strip()
            return self._parse_split_output(out, text)
        except Exception as e:
            logger.debug(f"[长期记忆] 原始记忆润色/拆分失败（回退原文拆分）: {e}")
            return []

    async def _api_add_raw_memory(self):
        """向指定作用域注入「原始记忆」（剧情线已发生的事件）。

        与 keep_raw_messages 的原始流水不同：这些条目会被嵌入、持久化，并在
        下一轮对话中无条件注入（不受上下文窗口 75% 门槛与相似度阈值限制）。
        """
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            raw_items = data.get("items")
            if raw_items is None:
                raw_items = [{"text": data.get("text", "")}]
            if isinstance(raw_items, str):
                raw_items = [{"text": raw_items}]
            if not isinstance(raw_items, list) or not raw_items:
                return error_response("items 不能为空", status_code=400)
            if len(raw_items) > 100:
                return error_response("一次最多注入 100 条原始记忆", status_code=400)

            default_imp = data.get("importance", 4)
            tags = data.get("tags", [])
            if isinstance(tags, str):
                tags = [x.strip() for x in re.split(r"[,，]", tags) if x.strip()]
            if not isinstance(tags, list):
                tags = []
            tags = [str(x).strip()[:40] for x in tags if str(x).strip()][:20]
            default_nt = str(data.get("narrative_time", "") or "").strip()
            default_nd = normalize_narrative_date(data.get("narrative_date", ""))
            default_ts = data.get("timestamp")
            base_ts = None
            if default_ts is not None:
                try:
                    base_ts = float(default_ts)
                except (TypeError, ValueError):
                    return error_response("timestamp 必须是秒级数字", status_code=400)
            now = time.time()
            added_ids = []
            embed_failed = 0
            do_polish = bool(data.get("polish") or data.get("use_llm"))
            polished = 0
            polish_failed = 0
            split_items = 0
            fallback_pieces = 0
            for i, raw in enumerate(raw_items):
                if isinstance(raw, str):
                    raw = {"text": raw}
                if not isinstance(raw, dict):
                    continue
                text = str(raw.get("text", "") or "").strip()
                if not text:
                    continue
                if len(text) > 2000:
                    return error_response("单条原始记忆不能超过 2000 字符", status_code=400)
                if do_polish:
                    pieces = await self._polish_and_split_raw_text(text, sid)
                    if pieces:
                        polished += 1
                        split_items += len(pieces)
                    else:
                        polish_failed += 1
                        pieces = self._fallback_split_raw_text(text)
                        fallback_pieces += len(pieces)
                else:
                    pieces = [text]
                try:
                    imp = max(1, min(5, int(raw.get("importance", default_imp))))
                except (TypeError, ValueError):
                    imp = 4
                item_tags = raw.get("tags", tags)
                if isinstance(item_tags, str):
                    item_tags = [x.strip() for x in re.split(r"[,，]", item_tags) if x.strip()]
                if not isinstance(item_tags, list):
                    item_tags = []
                item_tags = [str(x).strip()[:40] for x in item_tags if str(x).strip()][:20]
                nt = str(raw.get("narrative_time", default_nt) or "").strip()
                nd = normalize_narrative_date(raw.get("narrative_date", default_nd))
                ts = raw.get("timestamp")
                if ts is None and base_ts is not None:
                    ts = base_ts + i * 0.001
                if ts is None:
                    ts = now + i * 0.001
                try:
                    ts = float(ts)
                except (TypeError, ValueError):
                    ts = now + i * 0.001
                if not nd and nt:
                    nd = resolve_narrative_date(nt, ts)
                tod = resolve_narrative_time(nt)
                narrative_at = f"{nd}T{tod}" if (nd and tod) else nd
                for j, piece in enumerate(pieces):
                    piece = str(piece or "").strip()
                    if not piece:
                        continue
                    if len(piece) > 2000:
                        piece = piece[:2000]
                    piece_ts = ts + j * 0.001
                    await self._add_memory(
                        sid, piece, "raw", [],
                        importance=imp, tags=item_tags,
                        narrative_time=nt, narrative_date=nd, narrative_at=narrative_at,
                        source="manual_raw", force_embed=True,
                        raw_memory=True, always_inject=True, timestamp=piece_ts,
                    )
                    mems = self._memory_cache.get(sid) or []
                    target = next((m for m in reversed(mems) if m.get("text") == piece), None)
                    if target:
                        added_ids.append(target.get("id"))
                        if target.get("_embed_failed"):
                            embed_failed += 1
            if not added_ids:
                return error_response("没有有效的原始记忆文本", status_code=400)
            return json_response({
                "success": True, "scope": sid,
                "added": len(added_ids), "ids": added_ids,
                "embed_failed": embed_failed,
                "polished": polished, "polish_failed": polish_failed,
                "split_items": split_items, "fallback_pieces": fallback_pieces,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 添加原始记忆异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_update_memory(self):
        """编辑单条记忆（文本 / 重要性）；文本变化时重新生成向量。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            mid = str(data.get("id", "") or "").strip()
            if not _validate_scope_id(sid) or not mid:
                return error_response("scope/id 参数非法", status_code=400)

            text = data.get("text")
            if text is not None:
                if not isinstance(text, str):
                    return error_response("text 必须是字符串", status_code=400)
                text = text.strip()
                if not text:
                    return error_response("记忆内容不能为空", status_code=400)
                if len(text) > 2000:
                    return error_response("单条记忆不能超过 2000 字符", status_code=400)
            importance = data.get("importance")
            if importance is not None:
                try:
                    importance = max(1, min(5, int(importance)))
                except (TypeError, ValueError):
                    return error_response("importance 必须是 1-5 的整数", status_code=400)

            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                target = next((m for m in mems if m.get("id") == mid), None)
                if target is None:
                    return error_response("该记忆不存在（可能已被删除）", status_code=404)
                old_text = target.get("text", "") or ""
                changed_text = text is not None and text != old_text
                if text is not None:
                    target["text"] = text
                if importance is not None:
                    target["importance"] = importance
                if changed_text:
                    target.pop("embedding", None)
                    target["_embed_failed"] = True  # 先标记，下面尝试立即补嵌
                    target["last_edited"] = time.time()
                await self._save_memories_internal(sid, mems)
                new_text = target.get("text", "")
                cur_importance = target.get("importance", 3)

            embedded = False
            if changed_text:
                try:
                    emb = await asyncio.wait_for(
                        self._embed_text(new_text), timeout=_EMBED_RETRY_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    emb = None
                if emb:
                    async with self._get_memory_lock(sid):
                        mems = await self._load_memories_internal(sid)
                        for m in mems:
                            if m.get("id") == mid:
                                m["embedding"] = emb
                                m.pop("_embed_failed", None)
                                await self._save_memories_internal(sid, mems)
                                embedded = True
                                break
                    if embedded and self._get_config("chromadb_enabled", False):
                        try:
                            await self._chroma_upsert_memory(
                                sid, mid, new_text, emb, "summary", cur_importance,
                                [], time.time(), "",
                            )
                        except Exception:
                            pass
                if not embedded:
                    logger.warning(f"[长期记忆] 编辑后补嵌失败，已标记待补嵌 (id={mid[:8]})")
            return json_response({
                "success": True, "id": mid,
                "text_changed": changed_text, "reembedded": embedded,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 编辑记忆异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_regenerate_profile(self):
        """从现有记忆重建画像（后台任务）。

        用途：修复旧版"保存时就截断"导致的残缺画像——画像由记忆推导而来，
        所以只要记忆还在，就能重新生成一份完整的。
        """
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            job = self._job("profile")
            if job["running"]:
                return error_response("画像重建正在进行中", status_code=409)
            mems = await self._load_memories(sid)
            if not any(m.get("type") == "summary" and (m.get("text") or "").strip() for m in mems):
                return error_response("该作用域没有可用的总结记忆，无法重建画像", status_code=400)
            job.update({
                "running": True, "scope": sid, "total": 1, "done": 0, "ok": 0,
                "failed": 0, "error": "", "message": "正在从记忆重建画像…",
                "started_at": time.time(), "finished_at": 0.0,
            })
            job["task"] = asyncio.create_task(self._run_regenerate_profile(sid))
            return json_response({"started": True})
        except Exception as e:
            logger.warning(f"[长期记忆] 启动画像重建异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _run_regenerate_profile(self, scope: str):
        job = self._job("profile")
        try:
            before = await self._load_profile(scope)
            await self._update_profile(scope, None, max_items=_PROFILE_REGEN_ITEMS)
            after = await self._load_profile(scope)
            if after and after != before:
                job["ok"] = 1
                job["message"] = f"画像已重建：{len(before)} → {len(after)} 字符"
            elif after:
                job["ok"] = 1
                job["message"] = f"画像已重建（内容与之前相同，{len(after)} 字符）"
            else:
                job["failed"] = 1
                job["message"] = "未能生成画像，请检查 LLM Provider"
        except Exception as e:
            job["failed"] = 1
            job["error"] = str(e)
            logger.warning(f"[长期记忆] 画像重建失败: {e}")
        finally:
            job["running"] = False
            job["done"] = 1
            job["finished_at"] = time.time()

    async def _api_sleep(self):
        """睡眠式整理：合并近重复 + 归档低价值（不删除，可恢复）。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            report = await self._sleep_consolidate(sid, auto=False)
            logger.info(
                f"[长期记忆] 手动睡眠整理 {sid}: 合并 {report.get('merged', 0)} / "
                f"归档 {report.get('archived', 0)}"
            )
            return json_response(report)
        except Exception as e:
            logger.warning(f"[长期记忆] 睡眠整理异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_archive_memory(self):
        """手动归档/恢复一条记忆；归档只隐藏，不删除。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            mid = str(data.get("id", "") or "").strip()
            if not _validate_scope_id(sid) or not mid:
                return error_response("scope/id 参数非法", status_code=400)
            want = bool(data.get("archived", True))
            changed = False
            target = None
            async with self._get_memory_lock(sid):
                mems = await self._load_memories_internal(sid)
                for m in mems:
                    if isinstance(m, dict) and str(m.get("id")) == mid:
                        target = m
                        m["archived"] = want
                        if want:
                            m["archived_at"] = time.time()
                            m["archive_reason"] = "manual"
                        else:
                            m.pop("archived_at", None)
                            m.pop("archive_reason", None)
                        changed = True
                        break
                if changed:
                    await self._save_memories_internal(sid, mems)
            if not changed:
                return error_response("记忆不存在", status_code=404)
            if self._get_config("chromadb_enabled", False) and target:
                try:
                    if want:
                        await self._chroma_delete_memory(sid, mid)
                    elif target.get("embedding"):
                        await self._chroma_upsert_memory(
                            sid, mid, target.get("text", ""), target["embedding"],
                            target.get("type", "summary"), target.get("importance", 3),
                            target.get("tags", []), target.get("timestamp", time.time()),
                            target.get("narrative_time", ""),
                        )
                except Exception as e:
                    logger.debug(f"[长期记忆] 归档同步 Chroma 失败（忽略）: {e}")
            return json_response({"success": True, "id": mid, "archived": want})
        except Exception as e:
            logger.warning(f"[长期记忆] 归档记忆异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_reorganize(self):
        """重整记忆（合并同话题碎片 / 拆分混合话题），后台执行，可回滚。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            mode = str(data.get("mode", "full") or "full").lower()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            if mode not in ("full", "resume"):
                return error_response("mode 只能是 full 或 resume", status_code=400)
            for name, j in (getattr(self, "_jobs", None) or {}).items():
                if j.get("running"):
                    return error_response(f"后台任务「{name}」正在运行，请等待完成", status_code=409)

            if mode == "resume":
                pending = await self.get_kv_data(self._KV_REORG_PENDING_PREFIX + sid, None)
                texts = (pending or {}).get("texts") if isinstance(pending, dict) else None
                count = len([t for t in (texts or []) if isinstance(t, str) and t.strip()])
                if count == 0:
                    return error_response("没有待重试的批次", status_code=400)
                start_msg = f"准备重试 {count} 条失败记忆…"
            else:
                mems = await self._load_memories(sid)
                count = sum(1 for m in mems if m.get("type") == "summary" and (m.get("text") or "").strip())
                if count < 2:
                    return error_response("可重整的总结记忆不足 2 条", status_code=400)
                start_msg = f"准备重整 {count} 条记忆…"

            job = self._job("reorg")
            await self._bump_scope_epoch(sid)
            job.update({
                "running": True, "scope": sid, "total": 0, "done": 0, "ok": 0,
                "failed": 0, "error": "", "message": start_msg,
                "started_at": time.time(), "finished_at": 0.0,
            })
            job["task"] = asyncio.create_task(self._run_reorganize(sid, job, mode == "resume"))
            return json_response({"started": True, "count": count, "mode": mode})
        except Exception as e:
            logger.warning(f"[长期记忆] 启动记忆重整异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _run_reorganize(self, scope: str, job: dict, resume: bool = False):
        try:
            res = await self._reorganize_memories(scope, job, resume=resume)
            if res.get("ok"):
                job["ok"] = 1
                failed = res.get("failed_batches") or 0
                job["message"] = (
                    f"重整完成：{res['before']} 条 → {res['after']} 条"
                    + (f"；{failed} 批失败（可点「重试失败批次」）" if failed else "")
                )
                job["failed_batches"] = failed
            else:
                job["failed"] = 1
                job["message"] = job.get("message") or "重整未生效，原数据已保留"
        except Exception as e:
            job["failed"] = 1
            job["error"] = str(e)
            logger.warning(f"[长期记忆] 记忆重整失败: {e}")
        finally:
            job["running"] = False
            job["finished_at"] = time.time()

    async def _api_export_backup(self):
        """导出全部作用域的记忆/画像/亲密度为 JSON。

        重要性：AstrBot 卸载插件时会调用 sp.clear_async("plugin", plugin_id)
        **清空该插件的全部 KV**（记忆就存在 KV 里）。导出的文件在用户自己的磁盘上，
        卸载/重装插件都不会丢，是唯一可靠的自保手段。
        """
        try:
            scopes = await self._get_all_scopes()
            data = {}
            total = 0
            truncated = False
            for sid in scopes[:_EXPORT_MAX_SCOPES]:
                if not _validate_scope_id(sid):
                    continue
                try:
                    mems = await self._load_memories(sid)
                except Exception:
                    continue
                if not mems:
                    continue
                if total + len(mems) > _EXPORT_MAX_MEMORIES:
                    truncated = True
                    logger.warning(
                        f"[长期记忆] 导出超过 {_EXPORT_MAX_MEMORIES} 条上限，已截断；请分作用域多次导出"
                    )
                    break
                prof = ""
                aff = {}
                try:
                    prof = await self._load_profile(sid) or ""
                except Exception:
                    pass
                try:
                    a = await self._load_affection(sid)
                    aff = {k: a.get(k) for k in (
                        "score", "level", "level_cn", "total_interactions",
                        "positive_count", "negative_count", "history",
                    )}
                except Exception:
                    pass
                data[sid] = {"memories": mems, "profile": prof, "affection": aff}
                total += len(mems)
            return json_response({
                "format": "astrbot_plugin_longterm_memory.backup",
                "format_version": 1,
                "exported_at": time.time(),
                "scope_count": len(data),
                "memory_count": total,
                "truncated": truncated,
                "scopes": data,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 导出备份异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    @staticmethod
    def _sanitize_memory_entry(m) -> dict:
        """校验并规范化导入的单条记忆；无法修复时返回空 dict（调用方丢弃）。

        导入的是外部 JSON，不能直接信任：字段类型可能错、文本可能超长、
        时间戳可能是字符串、向量可能是残缺数组。这里做白名单收敛，
        避免把脏数据写进 KV 后污染检索与统计。
        """
        if not isinstance(m, dict):
            return {}
        text = m.get("text")
        if not isinstance(text, str):
            return {}
        text = text.strip()
        if not text or len(text) > _MAX_IMPORT_TEXT_LEN:
            return {}

        typ = m.get("type")
        typ = typ if typ in ("summary", "raw") else "summary"
        try:
            imp = max(1, min(5, int(m.get("importance", 3))))
        except (TypeError, ValueError):
            imp = 3
        if typ == "summary":
            imp = max(imp, _importance_floor_for_text(text))
        try:
            ts = float(m.get("timestamp"))
            if not math.isfinite(ts):
                ts = time.time()
        except (TypeError, ValueError):
            ts = time.time()

        tags = m.get("tags")
        tags = [str(x) for x in tags if isinstance(x, str)] if isinstance(tags, list) else []
        dialog_ids = m.get("dialog_ids")
        dialog_ids = ([str(x) for x in dialog_ids if isinstance(x, str)]
                      if isinstance(dialog_ids, list) else [])
        nt = m.get("narrative_time")
        nd = m.get("narrative_date")
        mid = m.get("id")
        # 旧版备份只有 narrative_time：导入时按记忆时间锚定出绝对日期
        narrative_date = normalize_narrative_date(nd) if isinstance(nd, str) else ""
        if not narrative_date and isinstance(nt, str) and nt.strip():
            narrative_date = resolve_narrative_date(nt, ts)

        out = {
            "id": mid if isinstance(mid, str) and mid else str(uuid.uuid4()),
            "text": text,
            "type": typ,
            "timestamp": ts,
            "importance": imp,
            "tags": tags,
            "dialog_ids": dialog_ids,
            "narrative_time": nt[:200] if isinstance(nt, str) else "",
            "narrative_date": narrative_date,
            "narrative_at": str(m.get("narrative_at") or "")[:40],
            "narrative_mode": str(m.get("narrative_mode") or "")[:20],
            "raw_memory": bool(m.get("raw_memory")),
            "always_inject": bool(m.get("always_inject")),
        }

        # 旧备份里的类脑字段不能丢：导出/导入必须保留稳定性、链接、情绪等，
        # 否则一次备份恢复就会把“越用越牢”的记忆打回初始状态。
        def _num(v, lo, hi, default=0.0):
            try:
                n = float(v)
            except (TypeError, ValueError):
                return default
            if not math.isfinite(n):
                return default
            return max(lo, min(hi, n))

        try:
            out["schema_version"] = max(1, min(99, int(m.get("schema_version", 2))))
        except (TypeError, ValueError):
            out["schema_version"] = 2
        out["salience"] = _num(m.get("salience"), 0.0, 1.0, 0.0)
        out["arousal"] = _num(m.get("arousal"), 0.0, 1.0, 0.0)
        out["valence"] = _num(m.get("valence"), -1.0, 1.0, 0.0)
        out["stability"] = _num(m.get("stability"), 0.0, 3650.0, 0.0)
        out["difficulty"] = _num(m.get("difficulty"), 0.0, 1.0, 0.3)
        out["last_access"] = _num(m.get("last_access"), 0.0, 1e12, ts)
        out["confidence"] = _num(m.get("confidence"), 0.0, 1.0,
                                 0.9 if typ == "raw" else 0.75)
        try:
            out["access_count"] = max(0, min(1_000_000, int(m.get("access_count", 0))))
        except (TypeError, ValueError):
            out["access_count"] = 0
        try:
            out["evidence_count"] = max(1, min(1_000_000, int(m.get("evidence_count", 1))))
        except (TypeError, ValueError):
            out["evidence_count"] = 1
        out["consolidated"] = (m.get("consolidated")
                               if isinstance(m.get("consolidated"), bool)
                               else (typ != "episode"))
        src = m.get("source")
        out["source"] = src[:32] if isinstance(src, str) else ("user" if typ == "raw" else "summary")
        out["entities"] = ([str(x)[:64] for x in (m.get("entities") or []) if isinstance(x, str)]
                           if isinstance(m.get("entities"), list) else [])[:32]

        links = []
        raw_links = m.get("links")
        if isinstance(raw_links, list):
            for link in raw_links[:64]:
                if not isinstance(link, dict):
                    continue
                to = link.get("to")
                if not isinstance(to, str) or not to:
                    continue
                links.append({
                    "to": to[:128],
                    "w": _num(link.get("w"), 0.0, 1.0, 0.0),
                    "last": _num(link.get("last"), 0.0, 1e12, ts),
                })
        out["links"] = links

        revisions = []
        raw_rev = m.get("revisions")
        if isinstance(raw_rev, list):
            for rev in raw_rev[-20:]:
                if isinstance(rev, dict):
                    revisions.append({
                        k: rev[k] for k in ("at", "kind", "count", "merged_ids", "merged_texts")
                        if k in rev
                    })
        out["revisions"] = revisions
        out["merged_from"] = ([str(x)[:128] for x in (m.get("merged_from") or []) if isinstance(x, str)]
                              if isinstance(m.get("merged_from"), list) else [])[-50:]
        raw_archived = m.get("archived")
        out["archived"] = (raw_archived is True or raw_archived == 1)
        if out["archived"]:
            out["archived_at"] = _num(m.get("archived_at"), 0.0, 1e12, ts)
            reason = m.get("archive_reason")
            out["archive_reason"] = reason[:32] if isinstance(reason, str) else "imported"
        def _clean_vec(raw):
            if not isinstance(raw, list) or not raw or len(raw) > _MAX_EMBED_DIM:
                return None
            outv = []
            for x in raw:
                if isinstance(x, bool) or not isinstance(x, (int, float)):
                    return None
                try:
                    fx = float(x)
                except (TypeError, ValueError):
                    return None
                if not math.isfinite(fx):
                    return None
                outv.append(fx)
            return outv

        emb = _clean_vec(m.get("embedding"))
        if emb:
            out["embedding"] = emb
        else:
            out["_embed_failed"] = True
        facts = []
        raw_facts = m.get("facts")
        if isinstance(raw_facts, list):
            for f in raw_facts[:12]:
                if not isinstance(f, dict):
                    continue
                ft = f.get("text")
                if not isinstance(ft, str) or not ft.strip() or len(ft) > 200:
                    continue
                fv = _clean_vec(f.get("embedding"))
                if fv:
                    facts.append({"text": ft.strip(), "embedding": fv})
        if facts:
            out["facts"] = facts
        return out
    @staticmethod
    def _sanitize_affection_entry(a):
        """兼容 2.9.17 / 当前备份里的 affection 段。"""
        if not isinstance(a, dict):
            return {}
        try:
            score = float(a.get("score", 0.0))
            if not math.isfinite(score):
                score = 0.0
        except (TypeError, ValueError):
            score = 0.0
        score = max(-1000.0, min(1000.0, score))
        def _int(v):
            try:
                return max(0, min(1_000_000, int(v)))
            except (TypeError, ValueError):
                return 0
        history = []
        raw_history = a.get("history")
        if isinstance(raw_history, list):
            for h in raw_history[-100:]:
                if not isinstance(h, dict):
                    continue
                try:
                    delta = float(h.get("delta", 0.0))
                    if not math.isfinite(delta):
                        delta = 0.0
                except (TypeError, ValueError):
                    delta = 0.0
                history.append({
                    "delta": max(-10.0, min(10.0, delta)),
                    "reason": str(h.get("reason") or "")[:200],
                    "timestamp": h.get("timestamp") if isinstance(h.get("timestamp"), (int, float)) else time.time(),
                    "score_after": h.get("score_after") if isinstance(h.get("score_after"), (int, float)) else score,
                    "level_after": str(h.get("level_after") or "")[:32],
                })
        level = compute_level(score)
        out = {
            "score": score,
            "level": level.get("level", "stranger"),
            "level_cn": level.get("level_cn", "陌生人"),
            "total_interactions": _int(a.get("total_interactions")),
            "positive_count": _int(a.get("positive_count")),
            "negative_count": _int(a.get("negative_count")),
            "history": history,
            "last_update": a.get("last_update") if isinstance(a.get("last_update"), (int, float)) else 0.0,
            "last_eval_time": a.get("last_eval_time") if isinstance(a.get("last_eval_time"), (int, float)) else 0.0,
        }
        if not (out["total_interactions"] or out["history"] or out["score"]):
            return {}
        return out

    async def _api_import_backup(self):
        """从导出的 JSON 恢复数据。先完整校验/清洗，再对每个作用域写回。"""
        try:
            payload = await self._read_json()
            if not isinstance(payload, dict):
                return error_response("导入内容必须是 JSON 对象", status_code=400)
            blob = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            mode = str(payload.get("mode", "merge") or "merge").lower()
            if mode not in ("merge", "replace"):
                return error_response("mode 只能是 merge 或 replace", status_code=400)
            if not isinstance(blob, dict) or blob.get("format") != "astrbot_plugin_longterm_memory.backup":
                return error_response("不是本插件导出的备份文件", status_code=400)
            scopes = blob.get("scopes")
            if not isinstance(scopes, dict) or not scopes:
                return error_response("备份里没有任何作用域数据", status_code=400)
            if len(scopes) > _MAX_IMPORT_SCOPES:
                return error_response(f"作用域数量超过上限 {_MAX_IMPORT_SCOPES}", status_code=400)
            raw_total = 0
            for item in scopes.values():
                if isinstance(item, dict) and isinstance(item.get("memories"), list):
                    raw_total += len(item["memories"])
            if raw_total > _MAX_IMPORT_MEMORIES:
                return error_response(f"记忆数量超过上限 {_MAX_IMPORT_MEMORIES}", status_code=400)

            # 第一阶段：只在内存里校验/清洗，不写 KV。
            plan = []
            skipped = 0
            warnings = []
            for sid, item in scopes.items():
                if not _validate_scope_id(sid) or not isinstance(item, dict):
                    skipped += 1
                    warnings.append(f"跳过非法作用域：{str(sid)[:60]}")
                    continue
                mems = item.get("memories")
                if not isinstance(mems, list):
                    skipped += 1
                    warnings.append(f"跳过无 memories 列表的作用域：{sid[-40:]}")
                    continue
                cleaned = []
                for m in mems:
                    c = self._sanitize_memory_entry(m)
                    if c:
                        cleaned.append(c)
                    else:
                        skipped += 1
                if not cleaned:
                    warnings.append(f"作用域无有效记忆：{sid[-40:]}")
                    continue
                prof = item.get("profile")
                if prof is not None and not isinstance(prof, str):
                    warnings.append(f"忽略非法 profile 类型：{sid[-40:]}")
                    prof = ""
                if isinstance(prof, str):
                    prof = prof.strip()
                    if len(prof) > _MAX_IMPORT_PROFILE_LEN:
                        prof = prof[:_MAX_IMPORT_PROFILE_LEN]
                        warnings.append(f"profile 超长已截断：{sid[-40:]}")
                aff = self._sanitize_affection_entry(item.get("affection"))
                plan.append((sid, cleaned, prof, aff))
            if not plan:
                return error_response("没有可导入的有效记忆", status_code=400)

            done = 0
            mem_total = 0
            chroma_done = 0
            chroma_indexed = 0
            chroma_missing = 0
            affection_scopes = 0
            # 第二阶段：预检通过后才备份并写入。
            for sid, cleaned, prof, aff in plan:
                existing_ids = set()
                if mode == "merge":
                    try:
                        existing_ids = {str(x.get("id")) for x in await self._load_memories(sid)
                                        if isinstance(x, dict) and x.get("id")}
                    except Exception:
                        existing_ids = set()
                id_map = {}
                used_ids = set()
                for c in cleaned:
                    old_id = str(c.get("id") or "")
                    if not old_id or old_id in existing_ids or old_id in used_ids:
                        c["id"] = str(uuid.uuid4())
                    used_ids.add(str(c["id"]))
                    if old_id:
                        id_map[old_id] = str(c["id"])
                for c in cleaned:
                    links = []
                    for link in (c.get("links") or []):
                        if not isinstance(link, dict):
                            continue
                        to = id_map.get(str(link.get("to") or ""), str(link.get("to") or ""))
                        if to and to != c["id"]:
                            links.append({**link, "to": to})
                    c["links"] = links
                await self._backup_memories_snapshot(sid, "导入前自动备份")
                await self._bump_scope_epoch(sid)
                if mode == "replace":
                    final_mems = cleaned
                else:
                    cur = await self._load_memories(sid)
                    existing = {(m.get("text") or "").strip() for m in cur}
                    add = []
                    for m in cleaned:
                        t = m["text"]
                        if t in existing:
                            continue
                        existing.add(t)
                        add.append(m)
                    final_mems = cur + add
                await self._save_memories(sid, final_mems)
                chroma_info = await self._chroma_rebuild_scope(sid, final_mems)
                if chroma_info.get("enabled"):
                    chroma_done += 1
                    chroma_indexed += int(chroma_info.get("indexed") or 0)
                    chroma_missing += int(chroma_info.get("missing") or 0)
                mem_total += len(cleaned)
                if isinstance(prof, str) and prof:
                    if mode == "replace":
                        await self._save_profile(sid, prof)
                    elif not (await self._load_profile(sid)):
                        await self._save_profile(sid, prof)
                if aff:
                    try:
                        cur_aff = await self._load_affection(sid)
                        has_aff = bool(cur_aff.get("total_interactions") or cur_aff.get("history") or cur_aff.get("score"))
                        if mode == "replace" or not has_aff:
                            await self._save_affection(sid, aff)
                            affection_scopes += 1
                    except Exception as e:
                        warnings.append(f"affection 写入失败：{sid[-40:]} {e}")
                done += 1

            logger.info(
                f"[长期记忆] 已导入备份：{done} 个作用域 / {mem_total} 条记忆（mode={mode}）"
                + (f"；跳过 {skipped} 条" if skipped else "")
            )
            return json_response({
                "scopes": done, "memories": mem_total,
                "affection_scopes": affection_scopes,
                "skipped": skipped, "mode": mode,
                "warnings": warnings[:20],
                "chroma_scopes": chroma_done,
                "chroma_indexed": chroma_indexed,
                "chroma_missing": chroma_missing,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 导入备份异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)
    async def _api_migrate_memories(self):
        """把记忆从一个作用域迁移/复制到另一个作用域。

        典型用途：从 user 作用域切到 conversation 作用域后，把历史记忆搬到某个对话。
        注意：记忆条目本身**不记录来源对话**（只有 dialog_ids，不含 cid），
        因此只能整体迁移到指定作用域，无法自动还原到"原来那个对话"。
        """
        try:
            payload = await self._read_json()
            src = str(payload.get("from", "") or "").strip()
            dst = str(payload.get("to", "") or "").strip()
            mode = str(payload.get("mode", "move") or "move").strip().lower()
            if not _validate_scope_id(src) or not _validate_scope_id(dst):
                return error_response("作用域参数非法", status_code=400)
            if src == dst:
                return error_response("源与目标作用域相同", status_code=400)
            if mode not in ("move", "copy"):
                return error_response("mode 只能是 move 或 copy", status_code=400)

            src_mems = await self._load_memories(src)
            if not src_mems:
                return error_response("源作用域没有记忆", status_code=400)
            dst_mems = await self._load_memories(dst)
            dst_before = [dict(m) for m in dst_mems]  # 备份用：迁移前的目标状态

            existing = {(m.get("text") or "").strip() for m in dst_mems}
            added = 0
            id_map = {}
            added_items = []
            for m in src_mems:
                text = (m.get("text") or "").strip()
                if not text or text in existing:
                    continue
                item = dict(m)
                old_id = str(m.get("id") or "")
                new_id = str(uuid.uuid4())  # 重新分配，避免与目标已有 id 冲突
                item["id"] = new_id
                if old_id:
                    id_map[old_id] = new_id
                dst_mems.append(item)
                added_items.append(item)
                existing.add(text)
                added += 1

            # 迁移后 id 变了：把联想边里的旧 id 指向新 id，
            # 指向“未迁移条目”的边直接丢弃，避免目标作用域出现悬空链接。
            for item in added_items:
                links = []
                for link in (item.get("links") or []):
                    if not isinstance(link, dict):
                        continue
                    to = id_map.get(str(link.get("to") or ""))
                    if not to or to == item["id"]:
                        continue
                    links.append({**link, "to": to})
                item["links"] = links

            if added:
                # 迁移前备份目标作用域，便于回滚
                try:
                    await self._save_memory_backup(dst, {
                        "timestamp": time.time(),
                        "memories": dst_before,
                    })
                except Exception as e:
                    logger.warning(f"[长期记忆] 迁移前备份失败，已中止: {e}")
                    return error_response("备份目标作用域失败，已中止迁移", status_code=500)
                await self._bump_scope_epoch(dst)
                await self._save_memories(dst, dst_mems)

                # 可选向量后端：把有向量的记忆同步进目标集合
                if self._get_config("chromadb_enabled", False):
                    for m in dst_mems[-added:]:
                        emb = m.get("embedding")
                        if not emb:
                            continue
                        try:
                            await self._chroma_upsert_memory(
                                dst, m.get("id"), m.get("text", ""), emb,
                                m.get("type", "summary"), m.get("importance", 3),
                                m.get("tags", []) or [], m.get("timestamp", time.time()),
                                m.get("narrative_time", ""),
                            )
                        except Exception:
                            pass

            if mode == "move" and added:
                # 移动会清空源作用域——必须先给源也留一份快照，
                # 否则"迁移到错误目标"就没有回头路。
                await self._bump_scope_epoch(src)
                await self._backup_memories_snapshot(src, f"迁移到 {dst}")
                await self._save_memories(src, [])

            logger.info(
                f"[长期记忆] 记忆{mode == 'move' and '迁移' or '复制'} ({src} → {dst}): "
                f"新增 {added} 条，跳过重复 {len(src_mems) - added} 条"
            )
            return json_response({
                "added": added,
                "skipped": len(src_mems) - added,
                "mode": mode,
                "from": src,
                "to": dst,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 记忆迁移异常: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)

    async def _api_restore_backup(self):
        """回滚到最近一次记忆重整前的备份。"""
        try:
            data = await self._read_json()
            sid = str(data.get("scope", "") or "").strip()
            if not _validate_scope_id(sid):
                return error_response("scope 参数非法", status_code=400)
            backup = await self.get_kv_data(self._KV_MEMORIES_BACKUP_PREFIX + sid, None)
            if not isinstance(backup, dict) or not isinstance(backup.get("memories"), list):
                return error_response("没有可用的重整备份", status_code=404)
            await self._bump_scope_epoch(sid)
            await self._save_memories(sid, backup["memories"])
            chroma_info = await self._chroma_rebuild_scope(sid, backup["memories"])
            # 刻意**不删**备份：误操作后可能需要多次回滚，保留一份兜底更安全
            logger.info(f"[长期记忆] 已从备份恢复 ({sid})，备份保留；Chroma 重建={chroma_info}")
            logger.info(f"[长期记忆] 已回滚记忆重整 ({sid}): 恢复 {len(backup['memories'])} 条")
            return json_response({
                "success": True,
                "restored": len(backup["memories"]),
                "backup_time": backup.get("timestamp", 0),
                "chroma": chroma_info,
            })
        except Exception as e:
            logger.warning(f"[长期记忆] 回滚失败: {e}")
            return error_response(_SAFE_ERROR_MSG, status_code=500)
