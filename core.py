"""核心模块：工具函数、存储管理、向量检索。"""
import asyncio
import copy
import difflib
import hashlib
import math
import os
import re
import time
import uuid
from typing import Optional

import numpy as np

from astrbot.api import logger

from . import brain
from . import consolidation
from . import queryutil

# 错误消息特征模式，用于过滤不应存入缓冲区的 AstrBot 内部错误
_ERROR_PATTERNS = [
    r"object has no attribute",
    r"Error occurred while processing",
    r"Traceback \(most recent call last\)",
    r"File \".*\.py\", line \d+",
    r"TypeError:",
    r"AttributeError:",
    r"NameError:",
    r"ValueError:",
    r"KeyError:",
    r"ImportError:",
    r"SyntaxError:",
]
_ERROR_RE = re.compile("|".join(_ERROR_PATTERNS))

# 检索结果短期缓存（近义查询命中，避免重复 embedding API 调用 / 排序）
_RETRIEVE_CACHE_TTL = 60.0
_RETRIEVE_CACHE_MAX = 128
# 这些是身份/安全型硬事实，不能完全交给 LLM 的 1-5 打分。
# LLM 偶尔会把生日/过敏打成 3；这里给一个确定性的重要度下限。
_IMPORTANCE_FLOOR_5 = (
    "生日", "出生", "姓名", "名字", "电话", "手机号", "手机",
    "住址", "地址", "身份证", "过敏", "忌口", "高血压", "糖尿病",
    "心脏病", "癫痫", "哮喘", "怀孕", "妈妈", "爸爸", "母亲", "父亲",
    "伴侣", "女朋友", "男朋友", "妻子", "丈夫", "儿子", "女儿",
)
_IMPORTANCE_FLOOR_4 = (
    "职业", "工作", "公司", "城市", "住在", "居住", "学校", "专业",
    "目标", "计划", "宠物",
)


def _importance_floor_for_text(text: str) -> int:
    s = str(text or "")
    if any(k in s for k in _IMPORTANCE_FLOOR_5):
        return 5
    if any(k in s for k in _IMPORTANCE_FLOOR_4):
        return 4
    return 1
# on_llm_request 中记忆检索的超时（秒）：超时则跳过本次注入，绝不阻塞对话
_RETRIEVE_TIMEOUT = 2.0
# 原始记忆（人工注入的剧情事件）注入预算；不受上下文窗口触发门槛限制
_RAW_MEMORY_MAX_ITEMS = 30
_RAW_MEMORY_SINGLE_CHARS = 500
# Embedding 单次请求的最大文本条数（分片上限）
_EMBED_CHUNK = 16


def _is_closed_client_error(exc: BaseException) -> bool:
    """判断是否为"HTTP 客户端已关闭"类错误。

    AstrBot 在保存配置/重载 Provider 时会重建 Provider 实例（旧的 httpx 客户端被 close）。
    本插件缓存了 Provider 实例，继续向旧实例发请求就会抛：
        RuntimeError: Cannot send a request, as the client has been closed.
    这类错误重试同一个实例没用，必须重建并重新获取 Provider。
    """
    if not isinstance(exc, RuntimeError):
        return False
    return "closed" in str(exc).lower()
# 缓冲区硬上限（条，约 100 轮对话），防止 LLM 持续故障时无限累积
_MAX_BUFFER_ENTRIES = 200
# 每类 scope 数据缓存的最大条目数（防长期运行内存增长，超出淘汰最旧）
_MAX_SCOPE_CACHE_SIZE = 200


def _looks_like_error(text: str) -> bool:
    """检测文本是否像 AstrBot 内部错误信息（Python traceback / 异常消息）。
    返回 True 表示应该跳过，不存入缓冲区/不纳入总结。
    """
    if not text or not isinstance(text, str):
        return False
    return bool(_ERROR_RE.search(text))




class CoreMixin:
    """提供配置读取、锁、缓存、嵌入/重排 Provider 获取、记忆存取、向量检索。"""

    # ========== 基础工具 ==========
    def _get_config(self, key: str, default=None):
        return self.config.get(key, default)

    @staticmethod
    def _cache_put(cache: dict, key: str, value, max_size: int = _MAX_SCOPE_CACHE_SIZE):
        """写入带上限的缓存；超出上限时淘汰最旧条目（dict 保持插入顺序）。
        防止长期运行下按 scope 累积的缓存无限增长。
        """
        cache[key] = value
        while len(cache) > max_size:
            try:
                cache.pop(next(iter(cache)), None)
            except StopIteration:
                break

    def _inject_extra_content(self, req, text: str) -> bool:
        """将本轮动态上下文注入 LLM 请求（extra_user_content_parts + mark_as_temp）。

        官方推荐：动态内容（记忆/画像/好感度等）应通过 extra_user_content_parts 追加，
        而不是每轮改写 system_prompt——后者会破坏模型服务端 prompt 缓存，
        显著增加请求成本与首 token 延迟。mark_as_temp 使内容只参与本轮推理、
        不持久化到会话历史（避免注入内容被再次总结的"记忆套娃"）。
        旧版 AstrBot 无法使用该机制时降级为追加 system_prompt（不丢内容）。
        返回 True 表示注入成功。
        """
        try:
            from astrbot.core.agent.message import TextPart
            part = TextPart(text=text)
            if not hasattr(part, "mark_as_temp"):
                raise TypeError("mark_as_temp 不可用（旧版 AstrBot），降级 system_prompt 注入")
            part.mark_as_temp()
            parts = getattr(req, "extra_user_content_parts", None)
            if not isinstance(parts, list):
                raise TypeError("extra_user_content_parts 不可用，降级 system_prompt 注入")
            parts.append(part)
            return True
        except Exception:
            req.system_prompt += "\n\n" + text
            return False

    async def _detect_context_window(self, event) -> int:
        """带缓存的上下文窗口检测。
        检测结果按 provider_id 缓存：否则每条消息都会重新探测并重复打印
        "检测到上下文窗口" 日志（刷屏），也浪费 Provider 查询。
        """
        provider_id = ""
        try:
            provider_id = await self.context.get_current_chat_provider_id(
                umo=event.unified_msg_origin
            ) or ""
        except Exception:
            provider_id = ""
        if not provider_id:
            provider_id = self._get_config("summary_fallback_provider_id", "") or ""
        if provider_id:
            cache = getattr(self, "_ctx_window_cache", None)
            if cache is None:
                self._ctx_window_cache = {}
                cache = self._ctx_window_cache
            if provider_id in cache:
                return cache[provider_id]
            val = await self._detect_context_window_uncached(event)
            cache[provider_id] = val
            return val
        return await self._detect_context_window_uncached(event)

    async def _detect_context_window_uncached(self, event) -> int:
        """自动检测当前会话所用模型的上下文窗口大小（tokens）。
        优先从 Provider 对象属性读取，其次根据 model_name 映射已知值，
        最后回退到用户配置的 context_window_tokens。
        返回 0 表示无法检测，应始终启用记忆检索。
        """
        try:
            umo = event.unified_msg_origin
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
            if not provider_id:
                provider_id = self._get_config("summary_fallback_provider_id", "")
            if not provider_id:
                return 0

            p = self._try_get_provider_by_id(provider_id)
            if not p:
                return 0

            # 1. 尝试直接读取 Provider 的上下文长度属性
            for attr in ("max_tokens", "context_length", "max_input_tokens",
                         "model_max_length", "max_context_length", "max_context_tokens"):
                val = getattr(p, attr, None)
                if val is not None:
                    try:
                        n = int(val)
                        if n >= 1024:
                            logger.info(f"[长期记忆] 从 Provider.{attr} 检测到上下文窗口: {n} tokens")
                            return n
                    except (ValueError, TypeError):
                        pass

            # 2. 根据 model_name 映射已知上下文窗口
            model = (getattr(p, "model_name", "") or getattr(p, "model", "") or
                     getattr(p, "deployment_name", "") or "").lower()
            if model:
                KNOWN_WINDOWS = {
                    # OpenAI
                    "gpt-3.5-turbo": 4096, "gpt-3.5": 4096,
                    "gpt-4-turbo": 128000, "gpt-4o": 128000, "gpt-4o-mini": 128000,
                    "gpt-4-32k": 32768, "gpt-4": 8192,
                    "o1": 200000, "o1-mini": 128000, "o3": 200000, "o3-mini": 200000,
                    "o4-mini": 200000,
                    # Anthropic
                    "claude-3-opus": 200000, "claude-3-sonnet": 200000,
                    "claude-3-haiku": 200000, "claude-3.5": 200000,
                    "claude-4": 200000,
                    # DeepSeek
                    "deepseek-chat": 65536, "deepseek-reasoner": 65536,
                    "deepseek-v3": 65536, "deepseek-r1": 65536,
                    # Qwen
                    "qwen-turbo": 8192, "qwen-plus": 32768, "qwen-max": 32768,
                    "qwen3": 32768, "qwen2.5": 32768,
                    # GLM
                    "glm-4": 128000, "glm-4-flash": 128000,
                    # Gemini
                    "gemini-2.0-flash": 1048576, "gemini-1.5-pro": 2097152,
                    "gemini-1.5-flash": 1048576,
                    # Moonshot
                    "moonshot-v1": 32768, "moonshot-v1-8k": 8192,
                    "moonshot-v1-32k": 32768, "moonshot-v1-128k": 128000,
                    # Yi
                    "yi-large": 32768,
                }
                for key, window in KNOWN_WINDOWS.items():
                    if key in model:
                        logger.info(
                            f"[长期记忆] 通过 model_name '{model}' 识别上下文窗口: {window} tokens"
                        )
                        return window

            # 3. 检查 provider.extra 或 provider.config 中是否有提示
            extra = getattr(p, "extra", None) or getattr(p, "config", None)
            if isinstance(extra, dict):
                for k in ("max_tokens", "context_length", "max_input_tokens"):
                    val = extra.get(k)
                    if val is not None:
                        try:
                            n = int(val)
                            if n >= 1024:
                                logger.info(f"[长期记忆] 从 Provider.extra 检测到上下文窗口: {n} tokens")
                                return n
                        except (ValueError, TypeError):
                            pass

        except Exception as e:
            logger.debug(f"[长期记忆] 检测上下文窗口异常: {e}")

        # 4. 回退到用户手动配置
        fallback = self._get_config("context_window_tokens", 0)
        if fallback > 0:
            logger.info(f"[长期记忆] 使用用户配置的上下文窗口: {fallback} tokens")
        return fallback

    async def _get_scope_id(self, event):
        """计算当前事件所属的记忆作用域。
        memory_scope:
          - user:         按 unified_msg_origin（用户）隔离（向后兼容）
          - group_user:   按 群 + 用户 隔离
          - user_bot:     按 用户 + 机器人 隔离
          - conversation: 按 AstrBot 会话（conversation cid）隔离——同一用户的不同
                          对话各自拥有独立的记忆/总结/画像/好感度
        """
        scope = self._get_config("memory_scope", "user")
        if scope == "group_user":
            group_id = event.message_obj.group_id if event.message_obj else ""
            user_id = (
                event.message_obj.sender.user_id
                if event.message_obj and event.message_obj.sender
                else ""
            )
            return f"group_user:{group_id}:{user_id}"
        if scope == "user_bot":
            # 防御：message_obj 可能为 None（部分适配器），self_id 取不到时退化为 umo 本身
            self_id = getattr(event.message_obj, "self_id", "") if event.message_obj else ""
            return f"{event.unified_msg_origin}:{self_id}"
        if scope == "conversation":
            # 按会话隔离：取当前 AstrBot 会话 cid 作为作用域后缀
            cid = ""
            try:
                conv_mgr = self.context.conversation_manager
                cid = await conv_mgr.get_curr_conversation_id(event.unified_msg_origin) or ""
            except Exception as e:
                logger.debug(f"[长期记忆] 获取会话 ID 失败，回退 user 作用域: {e}")
            if cid:
                return f"conversation:{event.unified_msg_origin}:{cid}"
            # 取不到会话 ID（异常/极旧版本）时回退到 user 作用域，避免数据丢失
            return event.unified_msg_origin
        return event.unified_msg_origin

    # ========== Provider 获取 ==========
    # 注意：AstrBot 4.2x 起 ProviderManager 已移除 get_using_providers() 与
    # get_using_provider_ids()（旧版插件依赖它们，现已失效）。当前正确的来源为：
    #   - Context.get_all_providers() / get_all_embedding_providers() 等官方方法
    #   - ProviderManager.provider_insts / embedding_provider_insts / rerank_provider_insts
    #   - ProviderManager.default_chat_provider_id / curr_provider_inst
    #   - ProviderManager.inst_map（最后兜底）
    def _provider_manager(self):
        return getattr(self.context, "provider_manager", None)

    @staticmethod
    def _provider_id_of(p) -> str:
        """从 Provider 实例上取 ID（兼容 meta() 形式）。"""
        for attr in ("id", "provider_id"):
            v = getattr(p, attr, None)
            if isinstance(v, str) and v:
                return v
        meta = getattr(p, "meta", None)
        if callable(meta):
            try:
                m = meta()
                v = getattr(m, "id", None)
                if isinstance(v, str) and v:
                    return v
            except Exception:
                pass
        return ""

    def _iter_instances(self, extra_attrs: tuple = ()) -> list:
        """按官方优先顺序收集 Provider 实例（去重），供能力嗅探使用。"""
        out, seen = [], set()

        def add(obj):
            if obj is None:
                return
            oid = id(obj)
            if oid in seen:
                return
            seen.add(oid)
            out.append(obj)

        # 1) Context 官方方法
        for m in ("get_all_providers", "get_all_embedding_providers"):
            try:
                fn = getattr(self.context, m, None)
                if callable(fn):
                    for p in (fn() or []):
                        add(p)
            except Exception:
                pass
        # 2) ProviderManager 实例列表 / 映射（官方属性）
        pm = self._provider_manager()
        if pm is not None:
            for attr in tuple(extra_attrs) + ("provider_insts", "inst_map"):
                try:
                    v = getattr(pm, attr, None)
                    if isinstance(v, dict):
                        for p in v.values():
                            add(p)
                    elif isinstance(v, (list, tuple)):
                        for p in v:
                            add(p)
                except Exception:
                    pass
        return out

    def _llm_provider_ids(self) -> list:
        """按优先级收集可用的聊天 Provider ID（官方来源优先）。"""
        ids, seen = [], set()

        def add(pid):
            pid = str(pid) if pid else ""
            if pid and pid not in seen:
                seen.add(pid)
                ids.append(pid)

        pm = self._provider_manager()
        if pm is not None:
            add(getattr(pm, "default_chat_provider_id", "") or "")
            cur = getattr(pm, "curr_provider_inst", None)
            if cur is not None:
                add(self._provider_id_of(cur))
            for p in (getattr(pm, "provider_insts", None) or []):
                add(self._provider_id_of(p))
            inst_map = getattr(pm, "inst_map", None)
            if isinstance(inst_map, dict):
                for pid, p in inst_map.items():
                    # 仅接受具备文本生成能力的实例，避免把 embedding/TTS 当成聊天模型
                    if (callable(getattr(p, "text_generate", None))
                            or callable(getattr(p, "text_chat", None))):
                        add(pid)
        return ids

    def _invalidate_embedding_provider(self):
        """丢弃缓存的 Embedding Provider 实例。

        必须提供这个入口：AstrBot 重建 Provider 后，缓存实例的 HTTP 客户端已被关闭，
        继续复用会一直报 RuntimeError（client has been closed），且无法自愈。
        """
        self._embedding_provider = None
        self._embedding_provider_loaded = False
        self._embedding_provider_loaded_at = 0.0
        self._embedding_provider_config_id = ""

    def _cache_embedding_provider(self, provider, config_id: str = ""):
        self._embedding_provider = provider
        self._embedding_provider_loaded = True
        self._embedding_provider_loaded_at = time.time()
        self._embedding_provider_config_id = str(config_id or "")
        return provider

    def _get_embedding_provider(self):
        # 缓存不是永久的：AstrBot 可能重建 Provider / 用户切换 embedding 模型。
        # 300 秒后或 embedding_provider_id 变化时重新解析；换模型全量重嵌会主动 invalidate。
        if self._embedding_provider_loaded:
            try:
                loaded_at = float(getattr(self, "_embedding_provider_loaded_at", 0.0))
            except (TypeError, ValueError):
                loaded_at = 0.0
            current_id = ""
            try:
                current_id = str(self._get_config("embedding_provider_id", "") or "")
            except Exception:
                pass
            cached_id = str(getattr(self, "_embedding_provider_config_id", "") or "")
            if (time.time() - loaded_at < 300 and cached_id == current_id):
                return self._embedding_provider
            self._invalidate_embedding_provider()
        try:
            emb_id = self._get_config("embedding_provider_id", "")
            if emb_id:
                p = self._try_get_provider_by_id(emb_id)
                if p and callable(getattr(p, "get_embeddings", None)):
                    return self._cache_embedding_provider(p, emb_id)
            # 官方来源：Context.get_all_embedding_providers() / pm.embedding_provider_insts
            for p in self._iter_instances(("embedding_provider_insts",)):
                if callable(getattr(p, "get_embeddings", None)):
                    return self._cache_embedding_provider(p, emb_id)
            # 兜底：inst_map 扫描
            p = self._try_get_embedding_from_inst_map(emb_id)
            if p:
                return self._cache_embedding_provider(p, emb_id)
            # 注意：这里**不**标记 loaded——否则启动时 Provider 尚未就绪会把 None 永久缓存
            return None
        except Exception as e:
            logger.warning(f"[长期记忆] 获取 Embedding Provider 出错: {e}")
            return None

    def _invalidate_rerank_provider(self):
        """丢弃缓存的 Rerank Provider 实例（原因同 _invalidate_embedding_provider）。"""
        self._rerank_provider = None
        self._rerank_provider_loaded = False

    def _get_rerank_provider(self):
        if not self._get_config("enable_rerank", False):
            return None
        if self._rerank_provider_loaded:
            return self._rerank_provider
        try:
            rerank_id = self._get_config("rerank_provider_id", "")
            if rerank_id:
                p = self._try_get_provider_by_id(rerank_id)
                if p and callable(getattr(p, "rerank", None)):
                    self._rerank_provider = p
                    self._rerank_provider_loaded = True
                    return p
            for p in self._iter_instances(("rerank_provider_insts",)):
                if callable(getattr(p, "rerank", None)):
                    self._rerank_provider = p
                    self._rerank_provider_loaded = True
                    return p
            return None
        except Exception as e:
            logger.warning(f"[长期记忆] 获取 Rerank Provider 出错: {e}")
            return None

    async def _get_llm_provider_id(self, umo: str) -> Optional[str]:
        try:
            pid = await self.context.get_current_chat_provider_id(umo=umo)
            if pid:
                return pid
        except Exception:
            pass  # 未配置/未找到时抛 ProviderNotFoundError，继续走回退
        fallback = self._get_config("summary_fallback_provider_id", "")
        if fallback and self._try_get_provider_by_id(fallback):
            return fallback
        ids = self._llm_provider_ids()
        return ids[0] if ids else None

    async def _check_llm_availability(self) -> Optional[str]:
        """启动时检查是否有可用的 LLM Provider（不依赖 event/umo）。
        返回 provider_id 或 None。
        """
        fallback = self._get_config("summary_fallback_provider_id", "")
        if fallback and self._try_get_provider_by_id(fallback) is not None:
            return fallback
        ids = self._llm_provider_ids()
        return ids[0] if ids else None

    def _try_get_provider_by_id(self, provider_id: str):
        try:
            if hasattr(self.context, "get_provider_by_id"):
                return self.context.get_provider_by_id(provider_id)
        except Exception: pass
        return None

    def _try_get_embedding_from_inst_map(self, preferred_id=""):
        """最后兜底：直接在 ProviderManager.inst_map 中嗅探具备 get_embeddings 的实例。"""
        try:
            pm = self._provider_manager()
            inst_map = getattr(pm, "inst_map", None) if pm is not None else None
            if isinstance(inst_map, dict):
                if preferred_id and preferred_id in inst_map:
                    p = inst_map[preferred_id]
                    if callable(getattr(p, "get_embeddings", None)):
                        return p
                for pid, p in inst_map.items():
                    if callable(getattr(p, "get_embeddings", None)):
                        return p
        except Exception: pass
        return None

    # ========== 锁管理 ==========
    def _get_buffer_lock(self, scope_id: str) -> asyncio.Lock:
        if scope_id not in self._buffer_locks:
            self._buffer_locks[scope_id] = asyncio.Lock()
        return self._buffer_locks[scope_id]

    def _get_memory_lock(self, scope_id: str) -> asyncio.Lock:
        if scope_id not in self._memory_locks:
            self._memory_locks[scope_id] = asyncio.Lock()
        return self._memory_locks[scope_id]

    def _get_profile_lock(self, scope_id: str) -> asyncio.Lock:
        if scope_id not in self._profile_locks:
            self._profile_locks[scope_id] = asyncio.Lock()
        return self._profile_locks[scope_id]

    # ========== 类脑运行时（工作记忆 / 回忆追踪 / schema 升级） ==========
    _BRAIN_RT_MAX_SCOPES = 200  # 类脑运行时按 scope 保存的条目上限（防长期运行内存增长）

    def _brain_rt(self) -> dict:
        """懒初始化类脑运行时状态（不依赖 __init__，热重载后也能自愈）。"""
        rt = getattr(self, "_brain_runtime", None)
        if rt is None:
            rt = {
                "wm": {},               # scope -> [{id, act, ts}] 工作记忆槽位
                "trace": {},            # scope -> 上次召回的"经由哪条边"说明
                "access_dirty": set(),  # 有未落盘提取强化的 scope
                "access_flush_at": {},
                "access_flushing": set(),
            }
            self._brain_runtime = rt
        return rt

    def _brain_rt_trim(self, rt: dict) -> None:
        """限制工作记忆/召回追踪/回写时间戳的 scope 条目数，防止长期运行内存增长。"""
        try:
            for key in ("wm", "trace", "access_flush_at"):
                bucket = rt.get(key)
                if not isinstance(bucket, dict) or len(bucket) <= self._BRAIN_RT_MAX_SCOPES:
                    continue
                for stale in list(bucket.keys())[:len(bucket) - self._BRAIN_RT_MAX_SCOPES]:
                    bucket.pop(stale, None)
        except Exception:
            pass

    def _brain_on(self) -> bool:
        """类脑机制总开关（关闭后所有行为回到旧版）。"""
        try:
            return bool(self._get_config("brain_enabled", True))
        except Exception:
            return True

    def _forgetting_model(self) -> str:
        """遗忘模型：fsrs（类脑，默认）/ exp（旧版指数衰减）。"""
        try:
            model = str(self._get_config("brain_forgetting_model", "fsrs") or "fsrs").lower()
        except Exception:
            model = "fsrs"
        return model if model in ("fsrs", "exp") else "fsrs"

    def _brain_rerank_enabled(self) -> bool:
        """是否需要类脑重排（工作记忆/联想任一生效）。"""
        if not self._brain_on():
            return False
        try:
            return bool(self._get_config("brain_spread_enabled", True)
                        or self._get_config("brain_link_enabled", True)
                        or self._get_config("brain_wm_enabled", True))
        except Exception:
            return False

    def _upgrade_loaded_memories(self, memories: list) -> list:
        """把旧格式记忆就地升级到类脑 schema v2（只补字段默认值，不额外写盘）。"""
        try:
            n = brain.upgrade_memories(memories)
            if n:
                logger.debug(f"[长期记忆] 已升级 {n} 条旧记忆到类脑 schema v2（下次写入时落盘）")
        except Exception as e:
            logger.debug(f"[长期记忆] 记忆 schema 升级失败（忽略）: {e}")
        # 身份/健康类硬事实设重要度下限；旧数据也会即时在页面上体现。
        if self._get_config("memory_importance_enabled", True):
            for m in memories:
                if not isinstance(m, dict) or m.get("type") != "summary":
                    continue
                try:
                    cur = max(1, min(5, int(m.get("importance", 3))))
                except (TypeError, ValueError):
                    cur = 3
                floor = _importance_floor_for_text(m.get("text", ""))
                if floor > cur:
                    m["importance"] = floor
        # 旧数据只有 narrative_date 时补 narrative_at；不改变原日期
        for m in memories:
            if not isinstance(m, dict):
                continue
            nd = str(m.get("narrative_date") or "").strip()
            if nd and not str(m.get("narrative_at") or "").strip():
                m["narrative_at"] = nd
        return memories

    # ========== 故事时间状态 ==========
    def _astrbot_datetime_enabled(self, umo: str = "") -> bool:
        """读取 AstrBot 的「现实世界时间感知」开关（provider_settings.datetime_system_prompt）。"""
        try:
            cfg = self.context.get_config(umo or None)
            ps = cfg.get("provider_settings", {}) if hasattr(cfg, "get") else {}
            if not isinstance(ps, dict):
                return True
            return bool(ps.get("datetime_system_prompt", True))
        except Exception:
            return True

    def _effective_story_mode(self, state: dict, umo: str = "") -> str:
        """auto 模式下跟随 AstrBot 的真实时间开关；显式 real/story 不被覆盖。"""
        mode = str((state or {}).get("mode") or "auto").lower()
        if mode == "auto" and self._astrbot_datetime_enabled(umo):
            return "real"
        return mode

    def _story_key(self, scope_id: str) -> str:
        return "ltm_story_clock_" + str(scope_id or "")

    async def _load_story_state(self, scope_id: str) -> dict:
        try:
            raw = await self.get_kv_data(self._story_key(scope_id), {})
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        mode = str(raw.get("mode") or "auto").lower()
        if mode not in ("auto", "real", "story"):
            mode = "auto"
        date = str(raw.get("date") or "").strip()
        try:
            from .timeutil import normalize_narrative_date
            date = normalize_narrative_date(date)
        except Exception:
            date = ""
        return {
            "mode": mode,
            "date": date,
            "time": str(raw.get("time") or "").strip(),
            "updated": float(raw.get("updated") or 0),
            "reset_at": float(raw.get("reset_at") or 0),
        }

    async def _save_story_state(self, scope_id: str, state: dict) -> None:
        payload = {
            "mode": str((state or {}).get("mode") or "auto"),
            "date": str((state or {}).get("date") or ""),
            "time": str((state or {}).get("time") or ""),
            "updated": float((state or {}).get("updated") or time.time()),
            "reset_at": float((state or {}).get("reset_at") or 0),
        }
        await self.put_kv_data(self._story_key(scope_id), payload)

    async def _clear_story_state(self, scope_id: str) -> None:
        try:
            await self.delete_kv_data(self._story_key(scope_id))
        except Exception:
            pass

    # ========== 记忆存取 ==========
    async def _load_memories_internal(self, scope_id: str) -> list:
        if scope_id in self._memory_cache:
            return list(self._memory_cache[scope_id])
        key = self._KV_MEMORIES_PREFIX + scope_id
        data = await self.get_kv_data(key, None)
        if data is None:
            self._cache_put(self._memory_cache, scope_id, [])
            return []
        if isinstance(data, dict) and "memories" in data:
            memories = self._upgrade_loaded_memories(list(data["memories"]))
            self._cache_put(self._memory_cache, scope_id, memories)
            await self._register_scope(scope_id)
            return list(memories)
        if isinstance(data, list):
            memories = self._upgrade_loaded_memories(list(data))
            self._cache_put(self._memory_cache, scope_id, memories)
            await self._register_scope(scope_id)
            return list(memories)
        self._cache_put(self._memory_cache, scope_id, [])
        return []

    async def _save_memories_internal(self, scope_id: str, memories: list):
        key = self._KV_MEMORIES_PREFIX + scope_id
        await self.put_kv_data(key, {"memories": memories})
        # 落盘即登记：避免"有数据但从未被读过"的作用域不出现在管理页下拉框
        await self._register_scope(scope_id)
        self._cache_put(self._memory_cache, scope_id, list(memories))
        # 记忆变更后使检索结果缓存失效（新增/删除/合并/补嵌都会经过这里）
        rc = getattr(self, "_retrieval_cache", None)
        if rc:
            rc.clear()
        pc = getattr(self, "_page_api_cache", None)
        if isinstance(pc, dict):
            pc.clear()
        self._overview_dirty = True

    async def _load_scope_epoch(self, scope_id: str) -> str:
        try:
            key = getattr(self, "_KV_SUMMARY_EPOCH_PREFIX", "ltm_summary_epoch_") + scope_id
            return str(await self.get_kv_data(key, "") or "")
        except Exception:
            return ""

    async def _bump_scope_epoch(self, scope_id: str) -> str:
        """作用域被清空/替换时递增代际；旧总结任务据此丢弃写回。"""
        token = uuid.uuid4().hex
        try:
            key = getattr(self, "_KV_SUMMARY_EPOCH_PREFIX", "ltm_summary_epoch_") + scope_id
            await self.put_kv_data(key, token)
        except Exception as e:
            logger.debug(f"[长期记忆] 递增作用域代际失败: {e}")
        return token

    def _backup_meta_key(self, scope_id: str) -> str:
        prefix = getattr(self, "_KV_MEMORIES_BACKUP_META_PREFIX", "ltm_memories_backup_meta_")
        return prefix + scope_id

    async def _save_memory_backup(self, scope_id: str, payload: dict):
        """写完整备份，并写一份轻量元数据供 /memories 判断是否存在备份。

        完整备份里含 embedding，2~3MB 很常见；管理页只需知道“有没有备份、时间”，
        不能每次列表都读取整份备份（否则 JSON 解码+deepcopy 会卡事件循环）。
        """
        await self.put_kv_data(getattr(self, "_KV_MEMORIES_BACKUP_PREFIX", "ltm_memories_backup_") + scope_id, payload)
        try:
            await self.put_kv_data(self._backup_meta_key(scope_id), {
                "timestamp": float(payload.get("timestamp") or time.time()),
                "count": len(payload.get("memories") or []),
                "reason": str(payload.get("reason") or ""),
            })
        except Exception as e:
            logger.debug(f"[长期记忆] 备份元数据写入失败（不影响备份）: {e}")

    async def _backup_memories_snapshot(self, scope_id: str, reason: str = "") -> int:
        """清空/迁移前把记忆快照到备份键，供「↩ 回滚到备份」恢复。

        返回快照条数（0 表示本来就没有记忆，无需备份）。
        背景：此前清空作用域（管理页清空 / 聊天里的 /new /del）是**不可恢复**的，
        一次误操作就永久丢数据。
        """
        try:
            mems = await self._load_memories(scope_id)
            if not mems:
                return 0
            await self._save_memory_backup(scope_id, {
                "timestamp": time.time(),
                "memories": mems,
                "reason": reason or "clear",
            })
            logger.info(f"[长期记忆] 已备份 {len(mems)} 条记忆（{scope_id}，原因：{reason or 'clear'}）")
            return len(mems)
        except Exception as e:
            logger.warning(f"[长期记忆] 备份记忆失败: {e}")
            return 0

    def _select_retained(self, memories: list, limit: int) -> list:
        """挑选要保留的记忆，保持原有时间顺序。

        留存价值：
          · 类脑模式：0.45×重要性 + 0.25×显著性 + 0.30×可提取性（FSRS-lite）× 类型权重
          · 旧模式  ：(0.55×重要性归一 + 0.45×新鲜度) × 类型权重
          类型权重：summary 1.0，raw 原始记录 0.6（总结比原始流水更有留存价值）
        """
        if len(memories) <= limit:
            return list(memories)
        try:
            decay_lambda = float(self._get_config("memory_decay_lambda", 0.02))
        except (TypeError, ValueError):
            decay_lambda = 0.02
        brain_on = self._brain_on()
        model = self._forgetting_model() if brain_on else "exp"
        now = time.time()
        scored = []
        for idx, m in enumerate(memories):
            try:
                imp = max(1, min(5, int(m.get("importance", 3))))
            except (TypeError, ValueError):
                imp = 3
            imp_norm = (imp - 1) / 4.0
            try:
                ts = float(m.get("timestamp") or now)
            except (TypeError, ValueError):
                ts = now
            type_w = 1.0 if (m.get("type") == "summary" or m.get("raw_memory") or m.get("always_inject")) else 0.6
            if brain_on:
                recency = brain.recency_factor(m, now, model, decay_lambda)
                try:
                    salience = max(0.0, min(1.0, float(m.get("salience") or imp_norm)))
                except (TypeError, ValueError):
                    salience = imp_norm
                value = (0.45 * imp_norm + 0.25 * salience + 0.30 * recency) * type_w
            else:
                age_days = max(0.0, (now - ts) / 86400.0)
                recency = math.exp(-decay_lambda * age_days)
                value = (0.55 * imp_norm + 0.45 * recency) * type_w
            scored.append((value, idx))
        # 价值高的优先保留；价值并列时保留较新的（idx 大）
        scored.sort(key=lambda x: (-x[0], -x[1]))
        keep_idx = {idx for _v, idx in scored[:limit]}
        return [m for i, m in enumerate(memories) if i in keep_idx]

    async def _load_memories(self, scope_id: str) -> list:
        async with self._get_memory_lock(scope_id):
            return await self._load_memories_internal(scope_id)

    async def _save_memories(self, scope_id: str, memories: list):
        async with self._get_memory_lock(scope_id):
            await self._save_memories_internal(scope_id, memories)

    # ========== 缓冲区存取 ==========
    async def _load_buffer_internal(self, scope_id: str) -> list:
        if scope_id in self._buffer_cache:
            return list(self._buffer_cache[scope_id])
        key = self._KV_BUFFER_PREFIX + scope_id
        data = await self.get_kv_data(key, None)
        if data is None or not isinstance(data, list):
            self._cache_put(self._buffer_cache, scope_id, [])
            return []
        self._cache_put(self._buffer_cache, scope_id, list(data))
        await self._register_scope(scope_id)
        return list(data)

    async def _save_buffer_internal(self, scope_id: str, buffer: list):
        # 缓冲区硬上限：LLM 持续故障时防止无限累积（丢弃最旧）
        if len(buffer) > _MAX_BUFFER_ENTRIES:
            buffer = buffer[-_MAX_BUFFER_ENTRIES:]
        # 只有缓冲区数据的新会话也要能被登记，否则管理页看不到它
        if buffer:
            await self._register_scope(scope_id)
        key = self._KV_BUFFER_PREFIX + scope_id
        await self.put_kv_data(key, buffer)
        self._cache_put(self._buffer_cache, scope_id, list(buffer))
        pc = getattr(self, "_page_api_cache", None)
        if isinstance(pc, dict):
            pc.clear()
        self._overview_dirty = True

    async def _load_buffer(self, scope_id: str) -> list:
        async with self._get_buffer_lock(scope_id):
            return await self._load_buffer_internal(scope_id)

    async def _save_buffer(self, scope_id: str, buffer: list):
        async with self._get_buffer_lock(scope_id):
            await self._save_buffer_internal(scope_id, buffer)

    # ========== 画像存取 ==========
    async def _load_profile_internal(self, scope_id: str) -> str:
        if scope_id in self._profile_cache:
            return self._profile_cache[scope_id]
        key = self._KV_PROFILE_PREFIX + scope_id
        data = await self.get_kv_data(key, "")
        if isinstance(data, str):
            self._cache_put(self._profile_cache, scope_id, data)
            return data
        self._cache_put(self._profile_cache, scope_id, "")
        return ""

    async def _save_profile_internal(self, scope_id: str, text: str):
        key = self._KV_PROFILE_PREFIX + scope_id
        await self.put_kv_data(key, text)
        self._cache_put(self._profile_cache, scope_id, text)

    async def _load_profile(self, scope_id: str) -> str:
        async with self._get_profile_lock(scope_id):
            return await self._load_profile_internal(scope_id)

    async def _save_profile(self, scope_id: str, text: str):
        async with self._get_profile_lock(scope_id):
            await self._save_profile_internal(scope_id, text)

    # ========== 神经调质（压力 / 亲近，慢状态） ==========
    def _hormone_settings(self):
        """返回 (stress_half_life, bond_half_life) 或 None（关闭）。"""
        if not (self._brain_on()
                and bool(self._get_config("brain_hormone_enabled", True))
                and bool(self._get_config("brain_amygdala_enabled", True))):
            return None
        try:
            stress_hl = float(self._get_config("brain_hormone_stress_half_life_hours", 6.0))
        except (TypeError, ValueError):
            stress_hl = 6.0
        try:
            bond_hl = float(self._get_config("brain_hormone_bond_half_life_hours", 48.0))
        except (TypeError, ValueError):
            bond_hl = 48.0
        return max(0.5, stress_hl), max(1.0, bond_hl)

    async def _load_hormones(self, scope_id: str) -> dict:
        settings = self._hormone_settings()
        now = time.time()
        if settings is None:
            return brain.hormone_default(now)
        cache = getattr(self, "_hormone_cache", None)
        if cache is None:
            cache = {}
            self._hormone_cache = cache
        raw = cache.get(scope_id)
        if raw is None:
            prefix = getattr(self, "_KV_HORMONE_PREFIX", "ltm_hormones_")
            raw = await self.get_kv_data(prefix + scope_id, {})
        state = brain.decay_hormones(raw, now, settings[0], settings[1])
        self._cache_put(cache, scope_id, state, max_size=200)
        return state

    async def _save_hormones(self, scope_id: str, state: dict) -> None:
        if self._hormone_settings() is None:
            return
        cache = getattr(self, "_hormone_cache", None)
        if cache is None:
            cache = {}
            self._hormone_cache = cache
        await self.put_kv_data(getattr(self, "_KV_HORMONE_PREFIX", "ltm_hormones_") + scope_id, state)
        self._cache_put(cache, scope_id, state, max_size=200)

    async def _load_sleep_report(self, scope_id: str) -> dict:
        raw = await self.get_kv_data(
            getattr(self, "_KV_SLEEP_REPORT_PREFIX", "ltm_sleep_report_") + scope_id, {})
        return raw if isinstance(raw, dict) else {}

    async def _sleep_consolidate(self, scope_id: str, auto: bool = False) -> dict:
        """执行一次睡眠式整理；auto=True 时受 brain_sleep_enabled 控制。"""
        if auto and not bool(self._get_config("brain_sleep_enabled", False)):
            return {"skipped": True, "reason": "disabled"}
        started = time.time()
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
        protect_imp = max(1, min(5, protect_imp))

        removed_ids = []
        async with self._get_memory_lock(scope_id):
            mems = await self._load_memories_internal(scope_id)
            # consolidate 是纯 CPU（近重复聚类 + 大规模向量），放到线程里，
            # 否则 200+ 条记忆时会阻塞 AstrBot 事件循环十几秒。
            if hasattr(asyncio, "to_thread"):
                new_mems, report = await asyncio.to_thread(
                    consolidation.consolidate, mems, started,
                    duplicate_threshold=dup_thr,
                    archive_days=archive_days,
                    protect_importance=protect_imp,
                )
            else:
                new_mems, report = consolidation.consolidate(
                    mems, started, duplicate_threshold=dup_thr,
                    archive_days=archive_days, protect_importance=protect_imp,
                )
            removed_ids = list(report.get("removed_ids") or [])
            if report.get("changed"):
                # 睡眠整理会合并/归档记忆：先留一份原样快照，便于管理页回滚。
                # 不覆盖已有的清空/迁移/重整备份，避免自动任务破坏更早的恢复点。
                backup_key = getattr(self, "_KV_MEMORIES_BACKUP_PREFIX", "ltm_memories_backup_") + scope_id
                meta_key = self._backup_meta_key(scope_id)
                meta = await self.get_kv_data(meta_key, None)
                has_existing = isinstance(meta, dict)
                if not has_existing:
                    existing = await self.get_kv_data(backup_key, None)
                    has_existing = isinstance(existing, dict)
                    if has_existing:
                        try:
                            await self.put_kv_data(meta_key, {
                                "timestamp": float(existing.get("timestamp") or 0),
                                "count": len(existing.get("memories") or []),
                                "reason": str(existing.get("reason") or ""),
                            })
                        except Exception:
                            pass
                if not has_existing:
                    try:
                        snapshot = await asyncio.to_thread(copy.deepcopy, mems)
                    except Exception:
                        snapshot = copy.deepcopy(mems)
                    await self._save_memory_backup(scope_id, {
                        "timestamp": started,
                        "reason": "睡眠整理前自动备份",
                        "memories": snapshot,
                    })
                    report["backup"] = True
                await self._save_memories_internal(scope_id, new_mems)
            report["duration_ms"] = int((time.time() - started) * 1000)
            prefix = getattr(self, "_KV_SLEEP_REPORT_PREFIX", "ltm_sleep_report_")
            last_prefix = getattr(self, "_KV_SLEEP_LAST_PREFIX", "ltm_sleep_last_")
            await self.put_kv_data(prefix + scope_id, report)
            await self.put_kv_data(last_prefix + scope_id, started)
        chroma_ids = removed_ids + list(report.get("archived_ids") or [])
        if chroma_ids and self._get_config("chromadb_enabled", False):
            try:
                await self._chroma_delete_memories(scope_id, chroma_ids)
            except Exception as e:
                logger.debug(f"[长期记忆] 睡眠整理清理 Chroma 失败（忽略）: {e}")
        return report

    async def _load_last_summary_time(self, scope_id: str) -> float:
        key = self._KV_LAST_SUMMARY_PREFIX + scope_id
        val = await self.get_kv_data(key, 0.0)
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    async def _save_last_summary_time(self, scope_id: str, t: float):
        key = self._KV_LAST_SUMMARY_PREFIX + scope_id
        await self.put_kv_data(key, t)

    # ========== 画像间隔更新 ==========
    async def _load_profile_last_update(self, scope_id: str) -> float:
        key = self._KV_PROFILE_LAST_UPDATE_PREFIX + scope_id
        val = await self.get_kv_data(key, 0.0)
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    async def _save_profile_last_update(self, scope_id: str, t: float):
        key = self._KV_PROFILE_LAST_UPDATE_PREFIX + scope_id
        await self.put_kv_data(key, t)

    async def _load_profile_anchor(self, scope_id: str) -> float:
        key = self._KV_PROFILE_ANCHOR_PREFIX + scope_id
        val = await self.get_kv_data(key, 0.0)
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    async def _save_profile_anchor(self, scope_id: str, t: float):
        key = self._KV_PROFILE_ANCHOR_PREFIX + scope_id
        await self.put_kv_data(key, t)

    # ========== 待确认人设变更存取 ==========
    async def _load_pending_persona(self, scope_id: str) -> dict:
        key = self._KV_PENDING_PERSONA + scope_id
        data = await self.get_kv_data(key, None)
        if isinstance(data, dict):
            return data
        return {}

    async def _save_pending_persona(self, scope_id: str, data: dict):
        key = self._KV_PENDING_PERSONA + scope_id
        await self.put_kv_data(key, data)

    async def _clear_pending_persona(self, scope_id: str):
        await self.delete_kv_data(self._KV_PENDING_PERSONA + scope_id)


    # ========== 向量计算与检索 ==========
    @staticmethod
    def _normalize_vector(vec):
        """L2 归一化向量，使模长为 1。返回 list，零向量原样返回。"""
        try:
            arr = np.array(vec, dtype=np.float32)
            n = np.linalg.norm(arr)
            if n > 0:
                arr = arr / n
            return arr.tolist()
        except Exception:
            return vec

    @staticmethod
    def _batch_dot_product(query_vec, memory_vecs):
        """预归一化向量的批量点积（等价于余弦相似度）。所有向量必须已 L2 归一化。"""
        if not memory_vecs:
            return []
        try:
            q = np.array(query_vec, dtype=np.float32).reshape(1, -1)
            m = np.array(memory_vecs, dtype=np.float32)
            return (m @ q.T).flatten().tolist()
        except Exception:
            return [float(np.dot(np.array(query_vec, dtype=np.float32),
                                 np.array(mv, dtype=np.float32))) for mv in memory_vecs]

    @staticmethod
    def _cosine_similarity(a, b):
        """兜底：单对向量余弦相似度（无需预归一化）。"""
        try:
            a = np.array(a, dtype=np.float32)
            b = np.array(b, dtype=np.float32)
            na, nb = np.linalg.norm(a), np.linalg.norm(b)
            return float(np.dot(a, b) / (na * nb)) if na and nb else 0.0
        except Exception:
            return 0.0

    async def _embed_text(self, text: str, max_retries=2):
        """单条嵌入（内部走批量实现，命中缓存时不发请求）。"""
        res = await self._embed_texts([text], max_retries=max_retries)
        return res[0] if res else None

    async def _embed_texts(self, texts: list, max_retries: int = 2) -> list:
        """批量嵌入：命中缓存的不重复请求，未命中的合并为**一次** API 调用。

        返回与输入等长的列表，失败项为 None。
        同时记录最近一次失败原因（self._embed_last_error），供管理页诊断展示。
        """
        if not texts:
            return []
        cache = getattr(self, "_embed_cache", None)
        if cache is None:
            self._embed_cache = {}
            cache = self._embed_cache

        now = time.time()
        out = [None] * len(texts)
        miss_idx, miss_keys = [], []
        for i, t in enumerate(texts):
            key = (t or "").strip()
            if not key:
                continue
            hit = cache.get(key)
            if hit and now - hit[1] < 300:  # 5 分钟 TTL（命中即滑动续期）
                cache[key] = (hit[0], now)
                out[i] = hit[0]
            else:
                miss_idx.append(i)
                miss_keys.append(key)

        if not miss_idx:
            return out

        provider = self._get_embedding_provider()
        if not provider:
            self._embed_last_error = "未找到可用的 Embedding Provider（请检查 embedding_provider_id 或嵌入模型配置）"
            return out

        payload = [texts[i] for i in miss_idx]
        # 分片请求：多数 Embedding 服务对单次批量有上限（常见 32/64/128），
        # 一次性提交上百条很容易超限或被服务端截断，导致"数量不匹配"。
        failed_chunks = 0
        rebuilt = False  # Provider 被重建过只需重建一次，避免死循环
        for start in range(0, len(payload), _EMBED_CHUNK):
            chunk = payload[start:start + _EMBED_CHUNK]
            got = None
            attempt = 0
            while attempt <= max_retries:
                try:
                    res = await provider.get_embeddings(list(chunk))
                    if res and len(res) == len(chunk):
                        got = res
                        break
                    self._embed_last_error = (
                        f"Provider 返回数量不匹配（收到 {len(res) if res else 0} / 请求 {len(chunk)}）"
                    )
                except Exception as e:
                    self._embed_last_error = f"{type(e).__name__}: {e}"
                    if _is_closed_client_error(e) and not rebuilt:
                        rebuilt = True
                        self._invalidate_embedding_provider()
                        provider = self._get_embedding_provider()
                        if provider is None:
                            logger.warning(
                                "[长期记忆] Embedding 客户端已关闭且重建 Provider 失败，跳过本次嵌入"
                            )
                            break
                        logger.warning(
                            "[长期记忆] Embedding 客户端已被关闭（AstrBot 重建过 Provider），"
                            "已重新获取 Provider 并重试同一批"
                        )
                        continue  # 不消耗重试次数
                    logger.warning(f"[长期记忆] Embedding 批次失败 (attempt {attempt+1}): {e}")
                    if attempt < max_retries:
                        await asyncio.sleep(1)
                attempt += 1
            if not got:
                failed_chunks += 1
                continue
            for j, vec in enumerate(got):
                idx = start + j
                v = CoreMixin._normalize_vector(vec)
                out[miss_idx[idx]] = v
                cache[miss_keys[idx]] = (v, time.time())

        if failed_chunks == 0:
            self._embed_last_error = ""
        if len(cache) > 256:  # 缓存淘汰：丢掉最旧的一半
            stale = sorted(cache.items(), key=lambda x: x[1][1])[:128]
            for k, _ in stale:
                cache.pop(k, None)
        return out

    # ========== 类脑检索：工作记忆 + 联想扩散 + 提取强化 ==========
    def _brain_rerank(self, scope_id: str, query_vec, scored: list,
                      memories: list, threshold: float) -> tuple:
        """工作记忆激活 + 联想扩散：给候选记忆加成，返回 (scored, via_map)。

        三个来源的激活：
          1. 向量命中（当前查询直接相似）
          2. 工作记忆（最近几轮被召回的余温，要求与当前查询仍有最低相似度）
          3. 联想边扩散（沿 links 走 1~2 跳，带相似度护栏防止跑题）
        """
        via_map: dict = {}
        try:
            now = time.time()
            sim_pairs = brain.cosine_scores(query_vec, memories) if query_vec else []
            sim_map = {}
            by_id = {}
            for mem, sim in sim_pairs:
                mid = mem.get("id") if isinstance(mem, dict) else None
                if mid:
                    sim_map[mid] = float(sim)
                    by_id[mid] = mem
            for mem in memories or []:
                if isinstance(mem, dict) and mem.get("id") and mem["id"] not in by_id:
                    by_id[mem["id"]] = mem
            try:
                threshold_v = float(threshold or 0.0)
            except (TypeError, ValueError):
                threshold_v = 0.0
            guard = threshold_v * 0.55

            # ---- 种子：向量命中 + 工作记忆 ----
            seeds = {}
            for mem, score in scored:
                mid = mem.get("id") if isinstance(mem, dict) else None
                if mid:
                    try:
                        seeds[mid] = max(float(score), 0.0)
                    except (TypeError, ValueError):
                        continue
            wm_act = {}
            vector_seed_ids = set(seeds)
            if self._get_config("brain_wm_enabled", True):
                try:
                    wm_items = brain.wm_decay(
                        [dict(it) for it in (self._brain_rt()["wm"].get(scope_id) or [])],
                        now, self._get_config("brain_wm_tau_minutes", 10) or 10,
                    )
                except Exception:
                    wm_items = []
                for it in wm_items:
                    mid = it.get("id")
                    if not mid or mid not in by_id:
                        continue
                    # 工作记忆是"上下文"而非"直接命中"：与当前查询相似度太低的不参与
                    if sim_map.get(mid, 0.0) >= guard:
                        wm_act[mid] = float(it.get("act") or 0.0)
                        seeds[mid] = max(seeds.get(mid, 0.0), float(it.get("act") or 0.0) * 0.6)

            # ---- 扩散激活 ----
            act, via = {}, {}
            if self._get_config("brain_spread_enabled", True) and seeds:
                try:
                    hops = int(self._get_config("brain_spread_hops", 2) or 2)
                except (TypeError, ValueError):
                    hops = 2
                try:
                    decay = float(self._get_config("brain_spread_decay", 0.5) or 0.5)
                except (TypeError, ValueError):
                    decay = 0.5
                act, via = brain.spread_activation(
                    seeds, by_id, sim_map, hops=max(1, min(3, hops)),
                    decay=decay, guard=guard, now=now,
                )
            else:
                act = dict(seeds)
                via = {mid: ("vector" if mid in vector_seed_ids else "wm") for mid in seeds}
            for mid, a in wm_act.items():
                act[mid] = max(float(act.get(mid) or 0.0), float(a))
                if mid not in vector_seed_ids:
                    via[mid] = "wm"

            # ---- 候选合并：原候选 + 联想激活且过相似度护栏的记忆 ----
            merged = {}
            for mem, score in scored:
                mid = mem.get("id") if isinstance(mem, dict) else None
                if mid:
                    try:
                        merged[mid] = (mem, float(score))
                    except (TypeError, ValueError):
                        merged[mid] = (mem, 0.0)
            for mid, _a in act.items():
                if mid in merged or mid not in by_id:
                    continue
                if sim_map.get(mid, 0.0) >= guard:
                    merged[mid] = (by_id[mid], float(sim_map.get(mid, 0.0)))
            try:
                gain = float(self._get_config("brain_assoc_boost", 0.25) or 0.0)
            except (TypeError, ValueError):
                gain = 0.25
            return brain.boost_scores(list(merged.values()), act, gain=gain), via
        except Exception as e:
            logger.debug(f"[长期记忆] 类脑重排失败，回退普通排序: {e}")
            return scored, via_map

    def _record_recall_trace(self, scope_id: str, memories: list, via: dict,
                             pool: list = None) -> None:
        """记录本轮召回路径（供 /ltm_why 查看"我是怎么想起这条的"）。"""
        try:
            id_text = {}
            for mem in (pool or memories) or []:
                if isinstance(mem, dict) and mem.get("id"):
                    id_text[mem["id"]] = (mem.get("text") or "")[:24]
            trace = []
            for mem in memories or []:
                if not isinstance(mem, dict):
                    continue
                mid = mem.get("id")
                raw_via = (via or {}).get(mid, "vector")
                if raw_via in ("wm", "vector"):
                    via_cn = "工作记忆余温" if raw_via == "wm" else "向量相似"
                else:
                    via_cn = f"联想自「{id_text.get(raw_via, raw_via)}」"
                trace.append({
                    "id": mid,
                    "text": (mem.get("text") or "")[:60],
                    "via": via_cn,
                    "salience": round(float(mem.get("salience") or 0.0), 2),
                    "stability": round(float(mem.get("stability") or 0.0), 2),
                })
            rt = self._brain_rt()
            rt["trace"][scope_id] = trace
            self._brain_rt_trim(rt)
        except Exception:
            pass

    def _update_working_memory(self, scope_id: str, memories: list) -> None:
        """本轮召回的记忆进入工作记忆（激活余温，供下一轮检索加成）。"""
        if not self._brain_on():
            return
        try:
            if not self._get_config("brain_wm_enabled", True):
                return
            rt = self._brain_rt()
            now = time.time()
            items = brain.wm_decay(
                [dict(it) for it in (rt["wm"].get(scope_id) or [])], now,
                self._get_config("brain_wm_tau_minutes", 10) or 10,
            )
            ids = [m.get("id") for m in memories or []
                   if isinstance(m, dict) and m.get("id")]
            rt["wm"][scope_id] = brain.wm_activate(
                items, ids, now, self._get_config("brain_wm_capacity", 4) or 4)
            self._brain_rt_trim(rt)
        except Exception as e:
            logger.debug(f"[长期记忆] 工作记忆更新失败: {e}")

    def _touch_access(self, scope_id: str, memories: list) -> None:
        """提取强化：被召回 = 成功提取 → 刷新 last_access / access_count，强化稳定性。

        这是"越用越牢"的核心：同一条记忆被反复召回后，FSRS 稳定性上升、衰减变慢；
        一起被召回的記憶之间还会加强联想边（Hebbian）。
        """
        if not self._brain_on() or not memories:
            return
        try:
            now = time.time()
            amygdala_on = bool(self._get_config("brain_amygdala_enabled", True))
            try:
                boost = float(self._get_config("brain_access_boost", 0.35) or 0.0)
            except (TypeError, ValueError):
                boost = 0.35
            touched = []
            for mem in memories:
                if not isinstance(mem, dict) or not mem.get("id"):
                    continue
                try:
                    last = float(mem.get("last_access") or mem.get("timestamp") or now)
                except (TypeError, ValueError):
                    last = now
                age_days = max(0.0, (now - last) / 86400.0)
                try:
                    stability = float(mem.get("stability") or 0.0)
                except (TypeError, ValueError):
                    stability = 0.0
                if stability <= 0:
                    stability = brain.initial_stability(
                        brain.importance_norm(mem.get("importance")),
                        float(mem.get("salience") or 0.0),
                        float(mem.get("arousal") or 0.0),
                    )
                r = brain.retrievability(age_days, stability)
                try:
                    arousal_mem = float(mem.get("arousal") or 0.0) if amygdala_on else 0.0
                except (TypeError, ValueError):
                    arousal_mem = 0.0
                mem["stability"] = round(brain.reinforce_stability(
                    stability, r, boost, arousal_mem), 4)
                mem["last_access"] = now
                try:
                    mem["access_count"] = int(mem.get("access_count") or 0) + 1
                except (TypeError, ValueError):
                    mem["access_count"] = 1
                touched.append(mem)
            if self._get_config("brain_link_enabled", True) and len(touched) >= 2:
                try:
                    link_cap = int(self._get_config("brain_link_cap", 8) or 8)
                except (TypeError, ValueError):
                    link_cap = 8
                for i, mem_i in enumerate(touched):
                    for j, mem_j in enumerate(touched):
                        if i == j:
                            continue
                        brain.hebbian_strengthen(mem_i, mem_j.get("id"), 0.05, now, cap=link_cap)
            self._schedule_access_flush(scope_id)
        except Exception as e:
            logger.debug(f"[长期记忆] 提取强化失败（忽略）: {e}")

    def _schedule_access_flush(self, scope_id: str) -> None:
        """提取强化是高频写：按 brain_access_flush_seconds 合并落盘，避免每轮全量 KV 写。"""
        rt = self._brain_rt()
        try:
            flush_s = max(10, int(self._get_config("brain_access_flush_seconds", 300) or 300))
        except (TypeError, ValueError):
            flush_s = 300
        now = time.time()
        rt["access_dirty"].add(scope_id)
        self._brain_rt_trim(rt)
        if scope_id in rt["access_flushing"]:
            return
        try:
            last = float(rt["access_flush_at"].get(scope_id) or 0.0)
        except (TypeError, ValueError):
            last = 0.0
        if now - last < flush_s:
            return
        rt["access_flushing"].add(scope_id)
        try:
            asyncio.create_task(self._flush_access(scope_id))
        except RuntimeError:
            rt["access_flushing"].discard(scope_id)

    async def _flush_access(self, scope_id: str) -> None:
        rt = self._brain_rt()
        try:
            await asyncio.sleep(0)
            async with self._get_memory_lock(scope_id):
                mems = await self._load_memories_internal(scope_id)
                await self._save_memories_internal(scope_id, mems)
            rt["access_flush_at"][scope_id] = time.time()
            rt["access_dirty"].discard(scope_id)
        except Exception as e:
            logger.debug(f"[长期记忆] 回写提取强化失败: {e}")
        finally:
            rt["access_flushing"].discard(scope_id)

    async def _load_pinned_raw_memories(self, scope_id: str) -> list:
        """返回必须注入的原始记忆（人工注入的当前剧情事件）。

        不受上下文窗口 75% 门槛和相似度阈值限制；按事件时间升序，取最近 N 条。
        """
        try:
            memories = await self._load_memories(scope_id)
        except Exception:
            return []
        raw = [
            m for m in memories
            if isinstance(m, dict)
            and m.get("type") == "raw"
            and (m.get("raw_memory") or m.get("always_inject"))
            and not m.get("archived")
        ]
        try:
            raw.sort(key=lambda m: float(m.get("timestamp") or 0))
        except (TypeError, ValueError):
            pass
        return raw[-_RAW_MEMORY_MAX_ITEMS:]

    async def _retrieve_memories(self, scope_id: str, query_text: str):
        """带短期缓存的记忆检索：近义查询直接命中缓存，避免重复 embedding API 调用与排序。
        记忆写入（_save_memories_internal）会使缓存失效。
        """
        top_k = self._get_config("retrieve_top_k", 3)
        threshold = self._get_config("similarity_threshold", 0.7)

        cache = getattr(self, "_retrieval_cache", None)
        if cache is None:
            self._retrieval_cache = {}
            cache = self._retrieval_cache
        cache_key = f"{scope_id}|{hashlib.sha1(query_text.strip().encode('utf-8')).hexdigest()}"
        hit = cache.get(cache_key)
        if hit and time.time() - hit[1] < _RETRIEVE_CACHE_TTL:
            return list(hit[0])

        result = await self._retrieve_memories_uncached(scope_id, query_text, top_k, threshold)
        # 类脑：本轮召回结果进入工作记忆（下一轮检索的激活余温）
        self._update_working_memory(scope_id, result)

        # 缓存结果（含空结果，避免高频冷查询反复打 embedding API）
        cache[cache_key] = (result, time.time())
        while len(cache) > _RETRIEVE_CACHE_MAX:
            try:
                cache.pop(next(iter(cache)), None)
            except StopIteration:
                break
        return result

    async def _retrieve_memories_uncached(self, scope_id: str, query_text: str,
                                           top_k: int, threshold: float) -> list:
        hormones = await self._load_hormones(scope_id)
        variants = queryutil.split_query_facets(query_text)
        # ---- ChromaDB 路径（优先） ----
        if self._get_config("chromadb_enabled", False):
            try:
                query_vecs = await self._embed_texts(variants, max_retries=1)
            except Exception:
                query_vecs = []
            query_vecs = [self._normalize_vector(v) for v in query_vecs if v]
            if query_vecs:
                # 多个子查询分别召回，按 id 取最高相似度，避免复合问题被平均
                fetch_k = max(top_k * 4, 12)
                merged = {}
                for qv in query_vecs:
                    chroma_results = await self._chroma_search(
                        scope_id, qv, fetch_k, max(0.0, float(threshold) - 0.15))
                    for item in chroma_results:
                        mid = item.get("id")
                        if mid not in merged or item.get("similarity", 0) > merged[mid].get("similarity", 0):
                            merged[mid] = item
                chroma_results = list(merged.values())
                if chroma_results:
                    for item in chroma_results:
                        lex = max(queryutil.lexical_boost(v, item.get("text", ""))
                                  for v in variants)
                        item["similarity"] = min(
                            1.0, float(item.get("similarity") or 0.0) + 0.12 * lex)
                    query_vec = query_vecs[0]
                    # 类脑字段（links/stability/salience）只存在 KV 里，不在 Chroma metadata 中，
                    # 因此做类脑重排时要回读 KV 拿完整记忆体，用它替换 Chroma 的精简条目。
                    memories_full = None
                    full_map = {}
                    if self._brain_rerank_enabled():
                        memories_full = await self._load_memories(scope_id)
                        full_map = {m.get("id"): m for m in memories_full if isinstance(m, dict)}
                    scored = []
                    for item in chroma_results:
                        base = full_map.get(item.get("id")) or {
                            "id": item["id"], "text": item["text"], "type": item["type"],
                            "timestamp": item["timestamp"], "importance": item.get("importance", 3),
                            "tags": item.get("tags", []),
                            # 透传向量，使近重复剔除与 MMR 在 ChromaDB 路径同样生效
                            "embedding": item.get("embedding"), "dialog_ids": [],
                        }
                        scored.append((base, item["similarity"]))
                    via = {}
                    if memories_full is not None:
                        scored, via = self._brain_rerank(
                            scope_id, query_vec, scored, memories_full, threshold)
                    final = self._rank_and_truncate(scored, top_k, threshold, hormones)
                    self._record_recall_trace(scope_id, final, via, memories_full or [])
                    return final
            logger.debug("[长期记忆] ChromaDB 未返回结果，回退 NumPy 检索")

        # ---- NumPy 路径（回退 / 默认） ----
        memories = await self._load_memories(scope_id)
        searchable = [m for m in memories
                      if m.get("type") == "summary"
                      and not m.get("_embed_failed")
                      and not m.get("archived")]
        if not searchable:
            return []

        query_vecs = []
        try:
            query_vecs = await self._embed_texts(variants, max_retries=1)
        except Exception:
            query_vecs = []
        query_vecs = [self._normalize_vector(v) for v in query_vecs if v]
        if not query_vecs:
            single = await self._embed_text(query_text)
            if single:
                query_vecs = [self._normalize_vector(single)]
        if not query_vecs:
            return []
        query_vec = query_vecs[0]

        valid, valid_vecs = [], []
        for m in searchable:
            emb = m.get("embedding")
            if emb and isinstance(emb, (list, tuple)):
                valid.append(m)
                valid_vecs.append(emb)
        if not valid_vecs:
            return []

        dim = len(query_vec)
        filtered, filtered_vecs = [], []
        for m, v in zip(valid, valid_vecs):
            if len(v) == dim:
                filtered.append(m)
                filtered_vecs.append(v)
            else:
                if scope_id not in self._dim_check_triggered:
                    self._dim_check_triggered.add(scope_id)
                    asyncio.create_task(self._fix_dim_mismatch(scope_id, m, v, dim))

        if not filtered_vecs:
            return []

        # 每个子查询各算一遍，取最大相似度；事实级索引再取该记忆内最相关的一条事实。
        fact_vecs = []
        fact_owner = []
        fact_texts = {}
        for i, m in enumerate(filtered):
            for f in (m.get("facts") or []):
                if not isinstance(f, dict):
                    continue
                v = f.get("embedding")
                if isinstance(v, (list, tuple)) and len(v) == dim:
                    fact_vecs.append(v)
                    fact_owner.append(i)
                    fact_texts.setdefault(i, []).append(str(f.get("text") or ""))
        per_query = [self._batch_dot_product(qv, filtered_vecs) for qv in query_vecs]
        fact_best = {}
        if fact_vecs:
            for qv in query_vecs:
                try:
                    fscores = self._batch_dot_product(qv, fact_vecs)
                except Exception:
                    continue
                for j, s in enumerate(fscores):
                    owner = fact_owner[j]
                    if float(s) > fact_best.get(owner, -1.0):
                        fact_best[owner] = float(s)
        base_scored = []
        for i, m in enumerate(filtered):
            best = max(float(col[i]) for col in per_query)
            if i in fact_best:
                best = max(best, fact_best[i])
            texts = [m.get("text", "")] + fact_texts.get(i, [])
            lex = max(queryutil.lexical_boost(v, t) for v in variants for t in texts)
            base_scored.append((m, min(1.0, best + 0.12 * lex)))
        # 类脑模式把候选池放宽到 threshold×0.75，让联想扩散/提取强化有发挥空间
        cut = float(threshold) * 0.75 if self._brain_rerank_enabled() else threshold
        scored = [(m, s) for m, s in base_scored if s >= cut]

        # 重排（异步）
        rerank = self._get_rerank_provider()
        if rerank and len(scored) > 1:
            docs = [it[0]["text"] for it in scored[:top_k * 2]]
            try:
                try:
                    rr = await rerank.rerank(query=query_text, documents=docs)
                except Exception as _re:
                    if _is_closed_client_error(_re):
                        # Rerank Provider 的 HTTP 客户端也被重建过：重建后重试一次
                        self._invalidate_rerank_provider()
                        rerank = self._get_rerank_provider()
                        if rerank is None:
                            raise
                        logger.warning(
                            "[长期记忆] Rerank 客户端已被关闭（AstrBot 重建过 Provider），已重新获取并重试"
                        )
                        rr = await rerank.rerank(query=query_text, documents=docs)
                    else:
                        raise
                if rr and hasattr(rr, "results"):
                    reranked = []
                    for r in rr.results:
                        idx = r.index if hasattr(r, "index") else r.get("index", 0)
                        if idx < len(scored):
                            reranked.append((scored[idx][0],
                                r.relevance_score if hasattr(r, "relevance_score")
                                else r.get("relevance_score", 0)))
                    reranked.sort(key=lambda x: x[1], reverse=True)
                    scored = reranked
            except Exception:
                pass

        # 类脑：工作记忆激活 + 联想扩散（失败时静默回退普通排序）
        via = {}
        if self._brain_rerank_enabled():
            scored, via = self._brain_rerank(scope_id, query_vec, scored, filtered, threshold)

        final = self._rank_and_truncate(scored, top_k, threshold, hormones)
        self._record_recall_trace(scope_id, final, via, filtered)
        return final

    def _rank_and_truncate(self, scored: list, top_k: int, threshold: float,
                           hormones: dict = None) -> list:
        """排序管线：遗忘 → 显著性/重要性 → 排序 → 截断。返回记忆对象列表。

        类脑模式（brain_enabled）：
          · 遗忘用 FSRS-lite：score × (0.55 + 0.45·√R)，被成功提取过的旧记忆更牢
          · 排序权重混入 salience（编码显著性）
        关闭后回退旧行为（exp(-λ·天) + 纯重要性加权）。
        """
        if not scored:
            return []
        scored = [(m, s) for m, s in scored
                  if not (isinstance(m, dict) and m.get("archived"))]
        if not scored:
            return []
        brain_on = self._brain_on()
        model = self._forgetting_model() if brain_on else "exp"
        if brain_on and hormones:
            try:
                hw = float(self._get_config("brain_hormone_weight", 0.12))
            except (TypeError, ValueError):
                hw = 0.12
            scored = [(m, s * brain.hormone_score_multiplier(hormones, m, hw))
                      for m, s in scored]

        # 关闭衰减时，旧的阈值过滤发生在检索阶段（候选池 = sim ≥ threshold）；
        # 类脑重排会放宽候选池并允许联想加分，这里补回相关性下限，避免低相关记忆被注入。
        if brain_on and self._brain_rerank_enabled() and not self._get_config("memory_decay_enabled", True):
            try:
                thr = float(threshold)
            except (TypeError, ValueError):
                thr = 0.0
            if thr > 0:
                scored = [(m, s) for m, s in scored if s >= thr]

        # ---- 遗忘 ----
        if self._get_config("memory_decay_enabled", True):
            now = time.time()
            decayed = []
            if brain_on and model == "fsrs":
                for mem, score in scored:
                    rec = brain.recency_factor(mem, now, "fsrs")
                    adjusted = score * (0.55 + 0.45 * math.sqrt(max(0.0, rec)))
                    decayed.append((mem, adjusted))
                scored = [(m, s) for m, s in decayed if s >= threshold]
            else:
                try:
                    decay_lambda = float(self._get_config("memory_decay_lambda", 0.02))
                except (TypeError, ValueError):
                    decay_lambda = 0.02
                if decay_lambda > 0:
                    for mem, score in scored:
                        age_days = (now - mem.get("timestamp", now)) / 86400.0
                        decay = math.exp(-decay_lambda * max(age_days, 0))
                        decayed.append((mem, score * decay))
                    scored = [(m, s) for m, s in decayed if s >= threshold]

        # ---- 显著性 / 重要性加权 ----
        if self._get_config("memory_importance_enabled", True):
            try:
                imp_weight = float(self._get_config("memory_importance_weight", 0.3))
            except (TypeError, ValueError):
                imp_weight = 0.3
            if imp_weight > 0:
                salience_on = brain_on and bool(self._get_config("brain_salience_enabled", True))
                imp_scored = []
                for mem, score in scored:
                    try:
                        imp = max(1, min(5, int(mem.get("importance", 3))))
                    except (TypeError, ValueError):
                        imp = 3
                    imp_norm = (imp - 1) / 4.0
                    if salience_on:
                        try:
                            sal = max(0.0, min(1.0, float(mem.get("salience") or imp_norm)))
                        except (TypeError, ValueError):
                            sal = imp_norm
                        priority = 0.7 * imp_norm + 0.3 * sal
                    else:
                        priority = imp_norm
                    adjusted = score * (1 - imp_weight) + priority * imp_weight
                    imp_scored.append((mem, adjusted))
                scored = imp_scored

        scored.sort(key=lambda x: x[1], reverse=True)

        # ---- 近重复过滤：同一件事被存成多条时，只保留最相关的一条 ----
        scored = self._drop_near_duplicates(scored)

        # ---- MMR 多样性选择：避免 top_k 全是同一话题的不同说法 ----
        lam = self._get_config("retrieve_diversity_lambda", 0.7)
        try:
            lam = float(lam)
        except (TypeError, ValueError):
            lam = 0.7
        lam = max(0.0, min(1.0, lam))
        if lam >= 1.0 or len(scored) <= 1:
            return [it[0] for it in scored[:top_k]]

        return self._mmr_select(scored, top_k, lam)

    def _drop_near_duplicates(self, scored: list) -> list:
        """丢掉与已保留项高度相似的候选（向量余弦 >=0.95 或文本 2-gram Jaccard >=0.9）。

        这类候选几乎总是「同一件事被重复总结」，占满 top_k 只会挤掉别的话题。
        """
        kept = []
        for mem, score in scored:
            dup = False
            for km, _ks in kept:
                if self._pair_similarity(mem, km) >= 0.95:
                    dup = True
                    break
                # 同一事实被不同总结拆成多条时，父向量可能只有 0.85~0.94；
                # 事实级向量命中 0.86 就应让位，避免 top_k 被同一件事占满。
                try:
                    if self._fact_pair_similarity(mem, km) >= 0.86:
                        dup = True
                        break
                except Exception:
                    pass
            if not dup:
                kept.append((mem, score))
        return kept

    def _mmr_select(self, scored: list, top_k: int, lam: float) -> list:
        """最大边际相关（MMR）贪心选择。

        每轮挑选「lam × 相关性 - (1-lam) × 与已选项的最大相似度」最大的候选，
        在「相关」和「不重复」之间折中。lam=1 退化为纯相关性排序。
        """
        pool = list(scored)
        selected = []
        while pool and len(selected) < top_k:
            best_i, best_val = 0, None
            for i, (mem, score) in enumerate(pool):
                max_sim = 0.0
                for sel_mem in selected:
                    s = self._pair_similarity(mem, sel_mem)
                    if s > max_sim:
                        max_sim = s
                val = lam * score - (1.0 - lam) * max_sim
                if best_val is None or val > best_val:
                    best_val, best_i = val, i
            selected.append(pool.pop(best_i)[0])
        return selected

    @classmethod
    def _pair_similarity(cls, m1: dict, m2: dict) -> float:
        """两条记忆的相似度：父向量/文本 + 事实级单元的最大相似度。"""
        base = 0.0
        v1, v2 = m1.get("embedding"), m2.get("embedding")
        if (isinstance(v1, (list, tuple)) and isinstance(v2, (list, tuple))
                and v1 and len(v1) == len(v2)):
            try:
                a = np.array(v1, dtype=np.float32)
                b = np.array(v2, dtype=np.float32)
                base = max(0.0, min(1.0, float(a @ b)))
            except Exception:
                base = 0.0
        else:
            base = cls._text_similarity(m1.get("text", ""), m2.get("text", ""))
        try:
            fact_sim = cls._fact_pair_similarity(m1, m2)
        except Exception:
            fact_sim = 0.0
        return max(base, fact_sim)

    @classmethod
    def _fact_pair_similarity(cls, m1: dict, m2: dict) -> float:
        """比较两条记忆内部的事实单元；用于压制同一事实被拆成多条的情况。"""
        f1 = [f for f in (m1.get("facts") or []) if isinstance(f, dict)]
        f2 = [f for f in (m2.get("facts") or []) if isinstance(f, dict)]
        if not f1 or not f2:
            return 0.0
        best = 0.0
        for a in f1:
            ta = str(a.get("text") or "").strip()
            if len(ta) < 4:
                continue
            va = a.get("embedding")
            for b in f2:
                tb = str(b.get("text") or "").strip()
                if len(tb) < 4:
                    continue
                vb = b.get("embedding")
                if (isinstance(va, (list, tuple)) and isinstance(vb, (list, tuple))
                        and va and len(va) == len(vb)):
                    try:
                        sim = float(np.array(va, dtype=np.float32) @ np.array(vb, dtype=np.float32))
                    except Exception:
                        sim = 0.0
                else:
                    sim = cls._text_similarity(ta, tb)
                if sim > best:
                    best = min(1.0, max(0.0, sim))
        return best


    @staticmethod
    def _text_similarity(t1: str, t2: str) -> float:
        """字符 2-gram Jaccard 相似度（无需向量，ChromaDB 路径同样可用）。"""
        a = (t1 or "").strip()
        b = (t2 or "").strip()
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0

        def grams(s: str) -> set:
            g = {s[i:i + 2] for i in range(len(s) - 1)}
            return g or {s}

        ga, gb = grams(a), grams(b)
        if not ga or not gb:
            return 0.0
        return len(ga & gb) / float(len(ga | gb))

    async def _fix_dim_mismatch(self, scope_id, mem, vec, expected_dim):
        try:
            async with self._get_memory_lock(scope_id):
                mems = await self._load_memories_internal(scope_id)
                for m in mems:
                    if m.get("id") == mem["id"] and not m.get("_embed_failed"):
                        m["_embed_failed"] = True
                        asyncio.create_task(self._retry_embed(scope_id, m["id"]))
                await self._save_memories_internal(scope_id, mems)
        except Exception:
            pass

    async def _fact_entries_for_text(self, text: str) -> list:
        """把一条总结拆成事实级检索单元（带独立 embedding）。

        原文仍然完整保留；事实只用于提高“一句话里包含多个事实”时的召回率。
        单事实文本不重复建索引，父记忆的 embedding 已足够。
        """
        try:
            parts = queryutil.split_facts(text)
        except Exception:
            return []
        parts = [p for p in parts if str(p).strip()]
        if len(parts) <= 1:
            return []
        try:
            vecs = await self._embed_texts(parts, max_retries=1)
        except Exception:
            return []
        out = []
        for p, v in zip(parts, vecs):
            if v:
                out.append({"text": p, "embedding": self._normalize_vector(v)})
        return out

    async def _index_fact_memories(self, scope_id: str) -> dict:
        """为指定作用域补齐事实索引；用于旧数据和第一次开启。"""
        stats = {"indexed": 0, "skipped": 0, "errors": 0}
        try:
            async with self._get_memory_lock(scope_id):
                mems = await self._load_memories_internal(scope_id)
                pending = []
                for m in mems:
                    if not isinstance(m, dict):
                        continue
                    text = str(m.get("text") or "").strip()
                    if m.get("type") != "summary" or not text:
                        stats["skipped"] += 1
                        continue
                    facts = m.get("facts")
                    if isinstance(facts, list) and facts and all(
                            isinstance(f, dict) and f.get("embedding") for f in facts):
                        stats["skipped"] += 1
                        continue
                    pending.append((m, text))
                if not pending:
                    return stats
                all_parts = []
                owner = []
                for m, text in pending:
                    try:
                        parts = queryutil.split_facts(text)
                    except Exception:
                        parts = []
                    parts = [p for p in parts if str(p).strip()]
                    if len(parts) <= 1:
                        stats["skipped"] += 1
                        continue
                    for p in parts:
                        all_parts.append(p)
                        owner.append(m)
                if not all_parts:
                    return stats
                try:
                    vecs = await self._embed_texts(all_parts, max_retries=1)
                except Exception:
                    stats["errors"] += 1
                    return stats
                by_mem = {}
                for p, v, m in zip(all_parts, vecs, owner):
                    if v:
                        by_mem.setdefault(id(m), []).append(
                            {"text": p, "embedding": self._normalize_vector(v)})
                for m, _text in pending:
                    entries = by_mem.get(id(m)) or []
                    if entries:
                        m["facts"] = entries
                        stats["indexed"] += 1
                await self._save_memories_internal(scope_id, mems)
        except Exception as e:
            logger.warning(f"[长期记忆] 事实索引失败 ({scope_id}): {e}")
            stats["errors"] += 1
        return stats

    async def _add_memory(self, scope_id, text, mem_type, dialog_ids=None,
                          importance: int = 3, tags: list = None, narrative_time: str = "",
                          narrative_date: str = "", narrative_at: str = "",
                          narrative_mode: str = "",
                          arousal: float = 0.0, valence: float = 0.0, source: str = "",
                          scope_epoch: str = None,
                          force_embed: bool = False,
                          raw_memory: bool = False,
                          always_inject: bool = False,
                          timestamp: float = None):
        need_embed = mem_type != "raw" or bool(force_embed)
        embedding = None
        failed = False
        if need_embed:
            embedding = await self._embed_text(text)
            if embedding is None:
                failed = True
        fact_entries = []
        if mem_type == "summary" and embedding and not failed:
            fact_entries = await self._fact_entries_for_text(text)
        if mem_type == "summary" and self._get_config("memory_importance_enabled", True):
            try:
                importance = max(1, min(5, int(importance)))
            except (TypeError, ValueError):
                importance = 3
            importance = max(importance, _importance_floor_for_text(text))
        mem_id = str(uuid.uuid4())
        evicted_ids = []
        try:
            now = float(timestamp) if timestamp is not None else time.time()
            if not math.isfinite(now) or now <= 0:
                now = time.time()
        except (TypeError, ValueError):
            now = time.time()
        brain_on = self._brain_on()
        salience_on = brain_on and bool(self._get_config("brain_salience_enabled", True))
        link_on = brain_on and bool(self._get_config("brain_link_enabled", True))
        try:
            link_threshold = float(self._get_config("brain_link_threshold", 0.55))
        except (TypeError, ValueError):
            link_threshold = 0.55
        try:
            link_cap = max(1, int(self._get_config("brain_link_cap", 8)))
        except (TypeError, ValueError):
            link_cap = 8
        try:
            arousal_v = max(0.0, min(1.0, float(arousal or 0.0)))
        except (TypeError, ValueError):
            arousal_v = 0.0
        try:
            valence_v = max(-1.0, min(1.0, float(valence or 0.0)))
        except (TypeError, ValueError):
            valence_v = 0.0
        # 杏仁核开关：关闭时强制情绪为 0，完全回退旧行为
        amygdala_on = brain_on and bool(self._get_config("brain_amygdala_enabled", True))
        try:
            amygdala_weight = float(self._get_config("brain_amygdala_weight", 0.2))
        except (TypeError, ValueError):
            amygdala_weight = 0.2
        amygdala_weight = max(0.0, min(0.4, amygdala_weight)) if amygdala_on else 0.0
        if not amygdala_on:
            arousal_v = 0.0
            valence_v = 0.0
        # 神经调质（慢状态）：压力/亲近影响本次编码的显著度
        hormone_on = amygdala_on and bool(self._get_config("brain_hormone_enabled", True))
        hormones = await self._load_hormones(scope_id) if hormone_on else None
        try:
            hormone_weight = float(self._get_config("brain_hormone_weight", 0.12))
        except (TypeError, ValueError):
            hormone_weight = 0.12
        hormone_weight = max(0.0, min(0.3, hormone_weight)) if hormone_on else 0.0
        async with self._get_memory_lock(scope_id):
            if scope_epoch is not None and await self._load_scope_epoch(scope_id) != scope_epoch:
                logger.info(f"[长期记忆] 总结代际已失效，丢弃写回 (scope={scope_id})")
                return False
            memories = await self._load_memories_internal(scope_id)
            # 海马体式编码：先看新信息与既有记忆有多像（新颖度）——
            # 同一批向量结果既用于显著性打分，也用于建立联想边（不额外调 embedding）
            # 编码门控：只和活跃且未归档的记忆比较；近似重复不新增，改为强化旧痕迹。
            active_memories = [m for m in memories
                               if isinstance(m, dict) and not m.get("archived")]
            max_sim = 0.5
            sims = []
            if embedding and active_memories:
                try:
                    sims = brain.cosine_scores(embedding, active_memories)
                    if sims:
                        max_sim = max(0.0, min(1.0, float(sims[0][1])))
                except Exception:
                    sims = []
            if mem_type == "summary" and embedding and sims:
                try:
                    gate_thr = float(self._get_config("memory_encoding_gate_threshold", 0.94))
                except (TypeError, ValueError):
                    gate_thr = 0.94
                gate_thr = max(0.85, min(0.99, gate_thr))
                if max_sim >= gate_thr:
                    best = sims[0][0]
                    # 向量相似不等于“同一事实”：猫 vs 两只猫、成都 vs 重庆都可能很高。
                    # 再加文本序列相似度，只拦截真正的近重复，避免把相关但不同的新事实吞掉。
                    try:
                        text_ratio = difflib.SequenceMatcher(
                            None, str(best.get("text") or ""), str(text or ""),
                            autojunk=False).ratio()
                    except Exception:
                        text_ratio = 0.0
                    # 0.86 以上视为近重复；数字相同且文本也较像的（如“每周3次/5公里”）
                    # 也合并，但“喜欢猫/喜欢狗”这种只差一个实体词的不能误杀。
                    if text_ratio < 0.86:
                        try:
                            nums_old = set(re.findall(r"\d+(?:\.\d+)?", str(best.get("text") or "")))
                            nums_new = set(re.findall(r"\d+(?:\.\d+)?", str(text or "")))
                        except Exception:
                            nums_old, nums_new = set(), set()
                        if not (text_ratio >= 0.55 and nums_old & nums_new):
                            logger.debug(
                                f"[长期记忆] 编码门控放行相关但不同的事实 "
                                f"(sim={max_sim:.2f}, text={text_ratio:.2f}): {text[:40]}"
                            )
                            best = None
                    if best is not None:
                        best["evidence_count"] = int(best.get("evidence_count") or 1) + 1
                        best["access_count"] = int(best.get("access_count") or 0) + 1
                        best["last_access"] = now
                        try:
                            best["stability"] = min(
                                365.0, float(best.get("stability") or 1.0) * 1.05)
                        except (TypeError, ValueError):
                            pass
                        await self._save_memories_internal(scope_id, memories)
                        logger.info(
                            f"[长期记忆] 编码门控：近似重复不再新增（sim={max_sim:.2f}，"
                            f"evidence={best['evidence_count']}）: {text[:50]}"
                        )
                        return False
            salience = (brain.compute_salience(importance, max_sim, arousal_v, amygdala_weight)
                        if salience_on else brain.importance_norm(importance))
            if hormones:
                try:
                    stress_v = float(hormones.get("stress") or 0.0)
                    bond_v = float(hormones.get("bond") or 0.0)
                except (TypeError, ValueError):
                    stress_v, bond_v = 0.0, 0.0
                # 压力强化负性高唤醒记忆，亲近强化正性高唤醒记忆
                hormone_bonus = hormone_weight * (
                    stress_v * max(0.0, -valence_v) * arousal_v
                    + bond_v * max(0.0, valence_v) * arousal_v
                )
                salience = max(0.0, min(1.0, salience + hormone_bonus))
            mem = {
                "id": mem_id,
                "text": text,
                "type": mem_type,
                "timestamp": now,
                "embedding": embedding,
                "facts": fact_entries,
                "dialog_ids": dialog_ids or [],
                "importance": importance,
                "tags": tags or [],
                "narrative_time": narrative_time or "",
                "narrative_date": str(narrative_date or "").strip(),
                "narrative_at": str(narrative_at or "").strip(),
                "narrative_mode": str(narrative_mode or "").strip(),
                # ---- v2 类脑字段 ----
                "schema_version": brain.SCHEMA_VERSION,
                "salience": round(float(salience), 4),
                "arousal": round(arousal_v, 4),
                "valence": round(valence_v, 4),
                "stability": round(brain.initial_stability(
                    brain.importance_norm(importance), float(salience), arousal_v), 4),
                "difficulty": 0.3,
                "last_access": now,
                "access_count": 0,
                "evidence_count": 1,
                "links": [],
                "consolidated": mem_type != "episode",
                "source": source or ("user" if mem_type == "raw" else "summary"),
                "confidence": 0.9 if mem_type == "raw" else 0.75,
                "raw_memory": bool(raw_memory or always_inject),
                "always_inject": bool(always_inject or raw_memory),
                "entities": list(tags or []),
                "revisions": [],
            }
            if failed:
                mem["_embed_failed"] = True
                asyncio.create_task(self._retry_embed(scope_id, mem["id"]))
            # 建联想边（双向）：相似/同实体记忆之间形成可扩散激活的图
            if link_on and embedding and sims:
                try:
                    brain.connect_memory(mem, memories, sims=sims,
                                         threshold=link_threshold, top_n=3,
                                         cap=link_cap, now=now)
                except Exception as e:
                    logger.debug(f"[长期记忆] 建立联想边失败（忽略）: {e}")
            memories.append(mem)
            # 边界保护：0/负数会让切片语义失效（memories[:-0] 为空、memories[-0:] 为全量），
            # 导致淘汰逻辑静默失效，故强制至少保留 1 条
            try:
                limit = int(self._get_config("memory_limit", 500))
            except (TypeError, ValueError):
                limit = 500
            limit = max(1, limit)
            if len(memories) > limit:
                strategy = self._get_config("memory_eviction_strategy", "importance")
                if strategy == "fifo":
                    keep = memories[-limit:]
                else:
                    # 按"留存价值"（重要性 + 新鲜度 + 类型）淘汰：
                    # 纯 FIFO 会让一条姓名/生日这类关键记忆被无关的新记忆挤掉。
                    keep = self._select_retained(memories, limit)
                keep_ids = {id(m) for m in keep}
                evicted = [m for m in memories if id(m) not in keep_ids]
                memories = keep
                evicted_ids = [m.get("id") for m in evicted if m.get("id")]
                if evicted and strategy != "fifo":
                    dropped_important = sum(
                        1 for m in evicted if max(1, min(5, m.get("importance", 3))) >= 4
                    )
                    logger.info(
                        f"[长期记忆] 超出上限 {limit}，按留存价值淘汰 {len(evicted)} 条"
                        f"（其中高重要性 {dropped_important} 条）"
                    )
            await self._save_memories_internal(scope_id, memories)

        if hormones and (arousal_v > 0.0 or abs(valence_v) > 0.0):
            try:
                await self._save_hormones(
                    scope_id,
                    brain.update_hormones(hormones, arousal_v, valence_v, now),
                )
            except Exception as e:
                logger.debug(f"[长期记忆] 神经调质更新失败（忽略）: {e}")

        # 同步写入 ChromaDB（锁外执行）
        if embedding and not failed and self._get_config("chromadb_enabled", False):
            asyncio.create_task(
                self._chroma_add_memory(scope_id, mem_id, text, embedding,
                                        mem_type, importance, tags, time.time(),
                                        narrative_time)
            )
        # FIFO 淘汰的记忆同步从 ChromaDB 删除，避免幽灵记忆
        if evicted_ids and self._get_config("chromadb_enabled", False):
            asyncio.create_task(self._chroma_delete_memories(scope_id, evicted_ids))
        return True

    async def _retry_embed(self, scope_id, mem_id):
        async with self._embed_retry_semaphore:
            max_retries = 3
            for attempt in range(max_retries):
                await asyncio.sleep(5 * (attempt + 1))  # 5s, 10s, 15s 递增延迟
                meta = None
                async with self._get_memory_lock(scope_id):
                    mems = await self._load_memories_internal(scope_id)
                    target = next((m for m in mems if m["id"] == mem_id and m.get("_embed_failed")), None)
                    if not target:
                        return  # 已被其他任务修复或删除
                    text = target["text"]
                    meta = {
                        "type": target.get("type", "summary"),
                        "importance": target.get("importance", 3),
                        "tags": target.get("tags", []) or [],
                        "timestamp": target.get("timestamp", time.time()),
                        "narrative_time": target.get("narrative_time", ""),
                    }
                emb = await self._embed_text(text)
                if emb:
                    found = False
                    async with self._get_memory_lock(scope_id):
                        mems = await self._load_memories_internal(scope_id)
                        for m in mems:
                            if m["id"] == mem_id:
                                m["embedding"] = emb
                                m.pop("_embed_failed", None)
                                await self._save_memories_internal(scope_id, mems)
                                logger.info(f"[长期记忆] 后台补嵌成功 (id={mem_id[:8]}, attempt={attempt+1})")
                                found = True
                                break
                    # 同步更新 ChromaDB 中的 embedding
                    if found and self._get_config("chromadb_enabled", False) and meta:
                        await self._chroma_upsert_memory(
                            scope_id, mem_id, text, emb,
                            meta["type"], meta["importance"], meta["tags"],
                            meta["timestamp"], meta["narrative_time"],
                        )
                    return
                logger.debug(f"[长期记忆] 补嵌失败 (id={mem_id[:8]}, attempt={attempt+1}/{max_retries})")
            logger.warning(f"[长期记忆] 补嵌最终失败 (id={mem_id[:8]}, 已重试 {max_retries} 次)")
