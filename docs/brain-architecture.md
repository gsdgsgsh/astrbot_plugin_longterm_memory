# 类脑长期记忆架构设计

> 目标：让 `astrbot_plugin_longterm_memory` 从「**向量库 + 定时总结**」进化成「**有激活、有联想、会遗忘、受情绪调制、会离线巩固**」的记忆系统。
>
> 基线：v2.9.17（`main.py` 1060 行 / `core.py` 1126 行 / `engine.py` 1059 行 / `affection.py` 753 行 / `web.py` 1456 行）
> 状态：**P0 + P1 已实现（v2.10.0）**——`brain.py` 算法内核、`core.py` 检索/遗忘/建边/提取强化/工作记忆、`main.py` 注入与 `/ltm_why`、配置三处同步；P2（睡眠巩固）/ P3（情绪调制）/ P4（置信度与可视化）仍为设计。
> 所有行号以 v2.9.17 基线为准（实现后行号已偏移，函数名不变）。
> 阅读顺序：§1 结论 → §2 机制 → §3 差距 → §4 架构 → §5 数据 → §6 算法 → §7 改动点 → §8 配置 → §9 路线图。

---

## 1. 结论先行

### 1.1 不要模拟神经元，要补齐 LLM 缺的三个「器官」

LLM 本身已经承担了**大脑皮层**的角色：它拥有参数化的语义知识、语言生成与抽象能力。
插件真正缺的不是「更聪明的模型」，而是 LLM **天然没有**的三样东西：

| 器官 | 职责 | 为什么插件必须补 |
|---|---|---|
| **海马体** | 情景记忆的快速编码、索引、模式分离/补全 | LLM 无状态：这次对话说了什么，下次它不知道 |
| **前额叶工作记忆** | 容量有限的「当前激活集」 | 决定「此刻想到什么」；现在的做法是每轮重新 top-k，没有连续性 |
| **杏仁核 + 神经调质** | 显著性、情绪标记、全局增益 | 决定「什么值得记、什么值得想」；现在的 importance 只是 LLM 随手打的分 |

在此之上再加两个「运维器官」：**睡眠**（离线巩固/重组）与**遗忘**（有损但可控的资源管理），以及一个**联想网络**（记忆之间的边）。

一句话：**不是造一个大脑，是给 LLM 配一个海马体 + 一套调质系统。**

### 1.2 三个可观测的验收目标

改造完成后，应能观察到下面这些行为（而不是「代码里多了几个字段」）：

1. **会忘**：30 天前的琐事问起来想不起；重要/高唤醒事件仍能召回。
2. **越用越牢**：同一条记忆被反复用到后，衰减变慢（间隔效应）。
3. **会联想**：说「上次那件事」，即使字面不相似，也能沿关联边召回另一条相关记忆。
4. **有情绪偏置**：情绪唤醒高的事件优先被巩固；当前心情影响召回倾向。
5. **记得来源**：能区分「用户亲口说的」和「我自己总结/推断的」，并给出置信度。
6. **会睡觉**：离线任务把白天的零散情节压成语义记忆，管理页能看到「整理日志」。
7. **更省 token**：工作记忆让连续几轮复用同一批记忆，而不是每轮把 top-k 塞一遍。

---

## 2. 人脑里真正值得抄的机制

不是教科书式罗列，只保留**能翻译成代码**的部分。分三类：编码存储、提取遗忘、调制控制。

### 2.1 编码与存储

| 机制 | 神经基础 | 计算抽象 | 在插件里变成什么 |
|---|---|---|---|
| **预测误差编码** | 皮层预测加工（Rao & Ballard 1999；Friston 2010） | 只编码「与预期不符」的部分，冗余信息不记 | 总结时优先抽取与画像/既有记忆**不一致**的新信息；`salience ∝ 新颖度` |
| **模式分离 vs 模式补全** | 海马 DG 分离相似输入，CA3 用残缺线索补全整体（Yassa & Stark 2011） | 相似但不同的事件要**分开存**；线索不全时靠联想补 | 现在的「相似就 merge」是**过度补全**，会抹掉差异。应改为：先分离存 + 建边，只有语义层才合并 |
| **互补学习系统 CLS** | 海马快速学具体，皮层慢速抽统计规律，交错回放防止灾难性遗忘（McClelland et al. 1995） | 快存储 + 慢存储 + 交错训练 | 拆成 **episode 层（快，原始情节）** 与 **semantic 层（慢，事实/图式）**；实时只写 episode，抽象放离线 |
| **睡眠回放与重组** | 海马 sharp-wave ripple 回放白天的序列（Wilson & McNaughton 1994）；睡眠促进洞察与规则抽取（Wagner et al. 2004） | 离线重放 + 重组 + 抽象 | 新增**睡眠巩固任务**：重放高显著 episode → 压缩成事实 → 去重合并 → 建图 |
| **突触可塑性 / STDP** | Hebb 1949；LTP（Bliss & Lømo 1973）；STDP（Markram et al. 1997） | 共激活的单元连接增强；先后顺序也有影响 | 「一起被召回」的记忆之间加边并增强（Hebbian），长期不用则衰减 |

### 2.2 提取与遗忘

| 机制 | 神经基础 | 计算抽象 | 在插件里变成什么 |
|---|---|---|---|
| **工作记忆瓶颈** | PFC 持续放电；容量约 4 个组块（Cowan 2001，不是旧说的 7±2） | 容量有限 + 激活衰减 + 竞争 | **激活槽位**（默认 4）：每轮衰减、被检索结果充电、注入时按激活选 |
| **扩散激活** | 语义网络，激活沿连接扩散（Collins & Loftus 1975） | 图上的传播 + 衰减 | 向量召回当种子，沿边传播 1~2 跳，得到「联想召回」 |
| **遗忘曲线与间隔效应** | Ebbinghaus 1885；间隔重复（Cepeda et al. 2006）；FSRS 记忆模型 | 保持率 `R(t,S)` 随间隔下降，**成功提取会延长稳定性 S** | 用 FSRS-lite 替代单一 `exp(-λt)`：每条记忆有 `stability`、`difficulty`，被召回则更牢 |
| **再巩固** | 提取后记忆进入短暂可塑期，需重新稳定（Nader et al. 2000） | 读操作会打开一个可写窗口 | 召回后的 N 分钟内，该记忆允许被本轮对话修正；窗口外只能新增或建边 |
| **提取诱导遗忘 / 抑制控制** | 回忆会抑制竞争项（Anderson et al. 1994）；PFC 抑制无关信息 | 竞争抑制 | 同一话题的近重复记忆被召回后短期降权，避免反复挤占 token |
| **来源记忆 / 现实监控** | 记住「信息从哪来」才不容易混淆（Johnson et al. 1993） | 来源 + 置信度元数据 | 每条记忆带 `source`（user / summary / inference）与 `confidence`；注入时提示模型不要笃定低置信记忆 |

### 2.3 调制与控制

| 机制 | 神经基础 | 计算抽象 | 在插件里变成什么 |
|---|---|---|---|
| **情绪唤醒增强巩固** | 杏仁核在唤醒状态下调节海马巩固（McGaugh 2004） | 唤醒度 → 学习率/巩固优先级 | `arousal` 字段：初始稳定性更高、睡眠任务优先处理 |
| **心境一致性回忆** | 当前情绪与记忆效价一致时更容易想起（Bower 1981） | 状态与记忆的效价匹配加成 | 记忆带 `valence`；当前情绪与记忆同号时，检索分加成 |
| **奖赏预测误差 / 神经调质** | 多巴胺编码奖励预测误差（Schultz et al. 1997）；ACh/NE/5-HT 调全局增益 | 全局学习率、阈值、增益 | 可选「调质状态」：影响写入强度、检索阈值、遗忘速度（P3 再做，避免过度工程） |

### 2.4 不该抄的部分（反模式）

- **不模拟脉冲/皮层柱/逐层网络**：在 Python 插件里复现这些既跑不动也没收益。
- **不自己训练模型**：语义能力交给 LLM；插件只做记忆的「索引与动力学」。
- **不追求无限记忆**：人脑的记忆是**有损压缩**。插件若什么都留，只会让检索变慢、成本变高、噪声变多。
- **不模拟「意识/自我」**：那是人设层（persona）的活，容易做出恐怖谷效果。
- **不把「拟人」做成「不可控」**：所有新机制默认可配置、可关闭、可回滚。

---

## 3. 现有插件的人脑对照与差距

| 维度 | 当前实现 | 人脑对应 | 差距（也就是要补的） |
|---|---|---|---|
| 工作记忆 | KV 缓冲区全量存 `{role, content, buf_id, timestamp}`（`main.py:642-651`），满了触发总结（`engine.py:502-555`） | PFC 约 4 槽 + 激活衰减 | 无容量上限、无激活值、无衰减、无竞争，只是「攒够就压」 |
| 情景/语义分层 | 只有 `type: summary / raw` 两类条目（`core.py:1017-1083`） | 海马 / 皮层 | 没有独立 episode 层；实时总结等于跳过「快速编码」，直接做了「慢巩固」 |
| 巩固 | 在线 LLM 总结，触发即压（`engine.py:200-378`）；`_reorganize_memories` 仅手动（`engine.py:578`） | 睡眠回放 + 交错训练 | 无离线任务、无重组、无跨会话整合；夜间和白天一个样 |
| 检索 | 向量余弦 + `exp(-λ·年龄)` + 重要性加权 + 近重复剔除 + MMR（`core.py:807-932`） | 线索提取 + 扩散激活 | 纯「最近邻」，没有联想；线索换词就完全 miss（缓存 key 是 query 的 sha1） |
| 遗忘 | **只在读路径乘系数**（`core.py:893-903`），不落盘；淘汰按 `0.55×重要性+0.45×新鲜度`（`core.py:510-544`） | 遗忘曲线 + 间隔效应 | 记忆从不真正「变弱」或「变稳」；没有提取强化，`access_count` 都不存在 |
| 情绪 | 单一标量 `score` + 8 档 + 语气提示（`affection.py:458-554, 717-753`） | 杏仁核调制编码/巩固 | 情绪**不影响**写入、巩固、检索排序，只影响说话语气 |
| 可解释性 | 无来源/置信度字段 | 来源记忆 | 分不清「用户原话」「模型总结」「推断」；幻觉记忆与事实同权 |
| 元认知 | `/ltm_stats` 只有计数（`main.py:823`） | 元记忆 | 不能回答「我为什么想起这条」 |

**结论：三个最大空缺是「提取强化」「离线巩固」「联想检索」。** 它们都不需要新增 LLM 调用（前两个甚至不需要），性价比最高。

---

## 4. 目标架构

```
                    ┌────────────── 对话流（每轮） ──────────────┐
                    │  用户消息 / 助手回复                        │
                    └───────────────────┬────────────────────────┘
                                        ▼
        ┌────────────────── ① 注意门控 Attention Gate ──────────────────┐
        │ 显著性 S = f(新颖度, 情绪唤醒, 自我相关, 目标相关, 信息密度)     │
        └──────────┬───────────────────────────────────┬───────────────┘
                   ▼                                   ▼
        ┌────────────────────┐             ┌──────────────────────────┐
        │ ② 工作记忆 WM       │◄── 激活充电 ─│ ③ 检索 = 向量种子 + 扩散   │
        │  4 槽 / 指数衰减    │             │   激活 + 抑制 + 再巩固窗口 │
        └─────────┬──────────┘             └────────────┬─────────────┘
                  │ 按激活注入 prompt                   │ 提取强化 / 建边
                  ▼                                     ▼
        ┌────────────────────┐  ④ 睡眠巩固   ┌──────────────────────────┐
        │ ⑥ LLM（=皮层，推理）│◄── replay ───│ ⑤ 海马体：episode 情节层   │
        └────────────────────┘               │  原始情节 + 联想边(links)  │
                                             └────────────┬─────────────┘
                                                          ▼ 抽象/合并
                                             ┌──────────────────────────┐
                                             │ ⑦ 语义层：事实 / 图式 /    │
                                             │   用户画像 / 关系模型      │
                                             └──────────────────────────┘

  ⑧ 调制层（横切）：情绪 valence/arousal ＋ 可选调质状态 → 影响 ①③④⑤ 的增益
  ⑨ 遗忘层（横切）：FSRS-lite 稳定性 + 容量淘汰 + 低价值修剪 → 控制总量与成本
```

### 4.1 ① 注意门控（Attention Gate）

**做什么**：在「写缓冲区」和「写长期记忆」两处，给内容打一个**显著性分数**，决定它值不值得记、记多牢。

**输入**（全部零成本，复用已有数据）：
- 新颖度：与已有记忆的最大余弦的补（写入时本来就要算 embedding）
- 情绪唤醒：本轮好感度评估的 `|delta|`，或规则引擎命中强度（`affection.py:167-205`）
- 自我相关：用户是否在说自己的事（第一人称/经历/感受）
- 目标相关：与当前话题/画像的相似度
- 信息密度：长度、实体数（可用简单规则）

**为什么**：人脑不会记住每一句话。当前插件把所有 ≥100 字符的对话都拿去总结，导致低价值记忆占满 `memory_limit`，再被淘汰逻辑反复挤压。门控是**第一道降本增效**。

### 4.2 ② 工作记忆（PFC，4 槽）

**做什么**：每个 scope 维护一个容量 4（可配 3~7）的激活槽位数组：

```python
wm[scope] = [
    {"mem_id": "...", "act": 0.82, "last_touch": 1234567890.0},
    ...
]
```

- 每轮开始：`act *= exp(-Δt / τ)`（τ 默认 10 分钟）
- 检索到的记忆：`act = score`，加入槽位；超容量淘汰 `act` 最低的
- 注入 prompt 时：从槽位按 `act` 取前 k 条，而不是每轮独立 top-k
- 被注入且模型没有纠正 → 视为「成功提取」，回写强化

**收益**：
1. 连续几轮同一话题，复用同一批记忆（**省 token**，现在每轮都重新 embedding + 重新排）；
2. 记忆有了「此刻在想什么」的连续性，而不是每轮随机 top-3；
3. 为「再巩固窗口」提供数据结构。

**落点**：`core.py` 新增 `_wm_get/_wm_touch/_wm_decay`；`main.py:528-611` 注入处改为「先查 WM，WM 不足再检索」。

### 4.3 ③ 检索 = 种子 + 扩散激活

**现状**：`_retrieve_memories_uncached`（`core.py:807-885`）纯向量近邻。用户说「上次那个事」，如果字面差异大，直接 miss。

**目标**：
1. 向量召回 `top_k × 4` 作为**种子**（保留现有 similarity_threshold 与 rerank）；
2. 沿记忆的 `links` 做 1~2 跳**扩散激活**：

```
a_j += a_i × w_ij × hop_decay        # hop_decay ≈ 0.5
```

3. **抑制**：与已入选项同话题/近重复的竞争项 `×0.6`；被用户否定过或 `confidence` 低的 `×0.5`；
4. **相关性护栏**：扩散进来的记忆仍要求 `sim >= threshold × 0.75`，否则「联想」变「跑题」；
5. 输出 `top_k`，并把命中路径记录下来，供 `/ltm_why` 与 UI 展示。

**性能**：500 条 × 平均 3 条边 = 1500 条边，纯 Python 遍历 < 1ms，不影响现有 2s 检索超时（`core.py:35`）。

### 4.4 ⑤ 海马体：episode 情节层

新增一种记忆类型 `episode`（或复用 `summary` + `is_episode` 标记，见 §5）：

```json
{
  "type": "episode",
  "text": "用户说他明天要去上海出差，担心赶不上女儿的生日",
  "timestamp": 1730000000,
  "salience": 0.78,
  "arousal": 0.6,
  "valence": -0.3,
  "entities": ["上海", "女儿", "生日"],
  "consolidated": false,
  "links": [...]
}
```

**特点**：高保真、带时间/情绪、**默认不合并**（模式分离），是睡眠任务的原料。
**写入时机**：总结触发时（现有 LLM 调用可以顺手产出 episode，不增加调用次数），或情绪快速通道（强情绪事件直接落一条 episode，绕过批处理）。

### 4.5 ⑦ 语义层：事实 / 图式 / 画像

现有 `summary` 条目与 `profile` 文本继续扮演语义层，但**内容来源改变**：
- 实时总结只写 episode；
- 睡眠任务把多个 episode 压缩成 `semantic`（事实、偏好、关系、事件线）；
- 画像更新（`engine.py:912-1017`）继续留在语义层，作为「图式」参与显著性计算。

### 4.6 联想网络（links）

**建边时机**（写入时，一次 embedding 复用）：
- 与已有记忆的相似度 `> link_threshold`（默认 0.55）→ `kind: "semantic"`，`w = sim`
- 共享实体/tag → `kind: "entity"`，`w = 0.4`
- 同一 `dialog_id` 或时间窗 10 分钟内 → `kind: "temporal"`，`w = 0.3`

**Hebbian 强化**：一次检索中共同被召回的两条记忆，`w += η·(1-w)`（η≈0.05）。
**衰减**：睡眠任务里 `w *= exp(-Δt/30d)`，`w < 0.05` 删除。

### 4.7 ⑥ 睡眠巩固

**触发**（全部满足）：
- 距上次 ≥ `brain_sleep_interval_hours`（默认 6h）
- 用户空闲 ≥ `brain_sleep_idle_minutes`（默认 15 分钟）
- 未巩固 episode 数 ≥ `brain_sleep_batch`（默认 8）

**流程**：
1. 按 `salience × (1+arousal) × 新鲜度` 排序取一批 episode；
2. 一次 LLM 调用：输入带编号的 episode，输出结构化 JSON：

```json
{
  "facts": [{"text": "...", "entities": ["..."], "confidence": 0.8,
             "supersedes": ["M12"], "merged_from": [3, 7]}],
  "links": [{"a": 3, "b": 7, "kind": "causal", "w": 0.6}],
  "schema_note": "用户近期压力源集中在工作与家庭时间冲突"
}
```

3. 写入语义层：embed → 走现有去重/冲突合并（`engine.py:380-500`）；
4. 建 episode→semantic 边，`episode.consolidated = true`；
5. 修剪：已巩固且 `salience` 低的 episode 超过 `retention_days` 后删除（**保留其 summary 文本**）；
6. 写 `ltm_sleep_log_<scope>`（KV），管理页展示「昨晚整理了 N 条 / 合并 M 条 / 新发现 2 条关联」。

**成本控制**：每次睡眠 = 1 次 LLM 调用；默认每天 1~2 次；可开关、可设每日上限；与总结任务用同一把 scope 级 guard 互斥（现有 `_summarizing_scopes` 模式，`engine.py:187-198`）。

### 4.8 再巩固与「来源 / 置信度」

- 召回注入后，把被注入的 `memory_id` 放进 `_labile[(scope, id)] = now + window`（默认 10 分钟）；
- 下一步的总结 prompt 改为**带 id** 的形式：`[M3] 用户喜欢猫……`，并允许输出 `supersedes: ["M3"]`；
- 命中 `supersedes` → 更新原文 + `confidence` + 追加 `revisions` 历史，而不是新增一条；
- 超窗口 → 只能新增或建边，不能改写（模拟「记忆固化后不易改」）；
- 每条记忆带 `source`：`user`（原话）/ `summary`（模型总结）/ `inference`（推断），注入时对低置信条目加「（不确定）」前缀。

---

## 5. 数据模型（向后兼容）

### 5.1 记忆条目 v2

```python
# 旧字段全部保留，只是新增；旧数据读取时补默认值，不改 KV 结构
{
    "id": "uuid",
    "text": "...",
    "type": "summary" | "raw" | "episode" | "semantic",
    "timestamp": 1730000000.0,
    "embedding": [...],            # 旧字段
    "dialog_ids": [...],           # 旧字段
    "importance": 3,               # 旧字段（LLM 打的 1-5）
    "tags": [],                    # 旧字段
    "narrative_time": "",          # 旧字段（角色扮演叙事时间）

    # ---- v2 新增 ----
    "schema_version": 2,
    "salience": 0.62,              # 编码显著性 0~1
    "arousal": 0.0,                # 情绪唤醒 0~1
    "valence": 0.0,                # 情绪效价 -1~1
    "stability": 2.8,              # FSRS 稳定性（天）
    "difficulty": 0.3,             # FSRS 难度 0~1
    "last_access": 1730000000.0,   # 上次成功提取
    "access_count": 0,
    "links": [{"to": "uuid", "w": 0.6, "kind": "semantic", "last": 1730000000.0}],
    "consolidated": false,         # 是否已被睡眠任务处理
    "source": "summary",           # user | summary | inference
    "confidence": 0.7,             # 0~1
    "entities": [],
    "revisions": []                # [{"ts":..., "old": "...", "why": "用户更正"}]
}
```

### 5.2 迁移策略

```python
# core.py：在 _load_memories_internal（core.py:458-475）读路径统一升级
def _upgrade_memory(m: dict) -> dict:
    if int(m.get("schema_version", 1)) >= 2:
        return m
    imp = max(1, min(5, int(m.get("importance", 3) or 3)))
    m["schema_version"] = 2
    m.setdefault("salience", imp / 5.0)
    m.setdefault("arousal", 0.0)
    m.setdefault("valence", 0.0)
    m.setdefault("stability", 1.0 + 4.0 * (imp - 1) / 4.0)
    m.setdefault("difficulty", 0.3)
    m.setdefault("last_access", float(m.get("timestamp") or time.time()))
    m.setdefault("access_count", 0)
    m.setdefault("links", [])
    m.setdefault("consolidated", m.get("type") != "summary")
    m.setdefault("source", "user" if m.get("type") == "raw" else "summary")
    m.setdefault("confidence", 0.9 if m.get("type") == "raw" else 0.7)
    m.setdefault("entities", list(m.get("tags") or []))
    m.setdefault("revisions", [])
    return m
```

要点：
- **只在内存里升级**，下一次 `_save_memories_internal`（`core.py:477-486`）自然落盘，避免一次性写放大；
- 新增全局 `ltm_schema_version` KV，便于管理页显示「哪些作用域已迁移」；
- 旧版本插件读新数据时，未知字段会原样保留（它整条 dict 存取），**降级基本安全**，但新功能字段会被忽略——需要在 README 说明。

### 5.3 ChromaDB 同步

Chroma metadata 目前是 `text/type/importance/tags/timestamp/narrative_time`，且 **add / upsert / 解析三处硬编码**（`chroma_db.py:104-111 / 130-137 / 188-197`）。建议：
- metadata 只加 `salience`、`arousal`、`consolidated`（简单标量）；
- `links`/`stability` 这些结构化的东西**只存 KV**；
- 检索时 Chroma 只返回 id + 相似度，**完整记忆体从 KV 读**（否则扩散激活拿不到 links）。代价是每次检索多一次 KV 读（本来 NumPy 路径就要读）。

---

## 6. 核心算法

### 6.1 显著性（编码门控）

```python
def compute_salience(text, max_sim, arousal, profile_sim, length) -> float:
    novelty   = 1.0 - max_sim                    # 越不像旧记忆越新颖
    self_ref  = 1.0 if _SELF_REF_RE.search(text) else 0.4
    goal      = profile_sim                       # 与画像/当前话题的相似度
    density   = min(1.0, length / 200.0)
    return clamp(0.35*novelty + 0.30*arousal + 0.20*self_ref
                 + 0.10*goal + 0.05*density, 0.0, 1.0)
```

MVP 版本（完全零新增调用）：`salience = 0.5 × importance_norm + 0.3 × arousal + 0.2 × novelty`。

### 6.2 遗忘（FSRS-lite）

```python
# 保持率：t 天后的可提取概率
def retrievability(t_days, stability):
    return (1 + (19.0 / 81.0) * t_days / max(stability, 0.1)) ** -0.5

# 初始稳定性：重要、高唤醒、高显著 → 更牢
def initial_stability(imp_norm, salience, arousal):
    return 1.0 + 4.0*imp_norm + 3.0*salience + 2.0*arousal

# 成功提取（被注入且没被纠正）→ 间隔效应：越费力想起，强化越大
def on_recall(stability, r, arousal):
    return stability * (1.0 + 0.35 * (1.0 - r) * (1.0 + arousal))

# 检索排序：把可提取性作为「因子」，不要直接乘掉相关性
score = (0.55*sim + 0.20*imp_norm + 0.15*salience + 0.10*mood_match) * (0.55 + 0.45*sqrt(r))
```

> 为什么不直接把 `r` 乘到分数上：会让 30 天前的记忆几乎不可能被召回，即使用户明确问起。用 `0.55 + 0.45r` 的下界保留「老但相关」的记忆。

### 6.3 检索管线 v2

```python
async def _retrieve_v2(scope_id, query):
    # 1) 种子：现有向量检索（保留 threshold / rerank）
    seeds = await _vector_seeds(scope_id, query, k=top_k*4)
    if not graph_enabled or not seeds:
        return _rank_and_truncate(seeds, ...)

    # 2) 加载完整记忆体（Chroma 路径也读 KV，拿 links/字段）
    memories = {m["id"]: m for m in await _load_memories(scope_id)}

    # 3) 扩散激活
    act = {m["id"]: s for m, s in seeds}
    for _ in range(hops):                       # 默认 2
        delta = defaultdict(float)
        for mid, a in act.items():
            for e in memories[mid].get("links", []):
                nid = e["to"]
                if nid in memories and e["w"] >= 0.1:
                    delta[nid] += a * e["w"] * hop_decay   # 0.5
        for nid, d in delta.items():
            act[nid] = act.get(nid, 0.0) + d

    # 4) 相关性护栏 + 抑制
    scored = [(memories[mid], a) for mid, a in act.items()
              if _sim_to_query(memories[mid], query) >= threshold * 0.75]
    scored = _apply_inhibition(scored)          # 近重复 ×0.6，低置信 ×0.5
    return _rank_and_truncate(scored, top_k, threshold)
```

### 6.4 建边与 Hebbian 更新

```python
# _add_memory 内（锁内，纯本地计算）
async def _link_new_memory(scope_id, new_mem, memories):
    for m in _top_k_similar(memories, new_mem["embedding"], 3):
        if sim > link_threshold:
            _add_link(new_mem, m, kind="semantic", w=sim)
    for m in memories:
        if set(m["entities"]) & set(new_mem["entities"]):
            _add_link(new_mem, m, kind="entity", w=0.4)

# 检索后（锁外异步，不阻塞回复）
async def _hebbian_reinforce(scope_id, co_retrieved_ids):
    for a, b in combinations(co_retrieved_ids, 2):
        w = _get_link_weight(a, b) + 0.05 * (1 - w)
```

### 6.5 睡眠巩固

```python
async def _sleep_consolidate(scope_id):
    if not await _should_sleep(scope_id): return
    episodes = await _pick_unconsolidated(scope_id, batch=8,
                                          key=lambda e: e["salience"]*(1+e["arousal"]))
    result = await llm_consolidate(episodes)        # 唯一新增 LLM 调用
    for fact in result["facts"]:
        await _upsert_semantic(scope_id, fact)     # 复用冲突合并
    for e in episodes:
        e["consolidated"] = True
    await _link_episode_to_facts(...)
    await _prune_and_decay(scope_id)               # 修剪 + 边衰减
    await _write_sleep_log(scope_id, result)
```

### 6.6 情绪调制

```python
# affection.py 的 _apply_affection_delta 内扩展（不新增 LLM 调用）
aff["valence"] = ema(aff.get("valence", 0.0), delta / 3.0, 0.3)      # -1~1
aff["arousal"] = ema(aff.get("arousal", 0.0), abs(delta) / 3.0, 0.3) # 0~1

# 检索加成：当前心情与记忆效价同号
mood_match = 1.0 if aff["valence"] * mem["valence"] > 0 else 0.0
score += brain_mood_congruence * mood_match * sim

# 注入文本扩展：在语气提示后加一行「此刻心情」
```

### 6.7 再巩固窗口

```python
_labile[(scope_id, mem_id)] = time.time() + brain_reconsolidation_window_minutes * 60

# 总结 prompt 里把召回的记忆带上 id：
# [M3] 用户喜欢猫，但不喜欢猫毛
# 模型可输出 {"supersedes": ["M3"], "merged_text": "..."}
# 只有 M3 在窗口内才允许覆盖，否则降级为「新增 + 建边」
```

---

## 7. 落地改动点（精确到函数）

| 阶段 | 改动 | 文件:位置 | 说明 |
|---|---|---|---|
| P0 | 记忆字段升级 | `core.py:458-475`（读路径）+ `1017-1083`（写） | `_upgrade_memory`，不改 KV 结构 |
| P0 | 遗忘模型 | `core.py:887-932`（`_rank_and_truncate`）、`510-544`（`_select_retained`） | `exp(-λt)` 换成 FSRS-lite；淘汰价值也用新稳定性 |
| P0 | 提取强化 | `core.py:780-805`（`_retrieve_memories` 命中后异步回写）、`main.py:601-608`（注入后） | `last_access`/`access_count`/`stability` 更新，锁外落盘、合并写 |
| P0 | 显著性 | `core.py:1017`、`engine.py:331`（调用处） | 复用已有 similarity/importance/affection delta |
| P1 | 建边 | `core.py:1017-1083` | 写入时与 top-3 相似记忆建边 |
| P1 | 扩散检索 | `core.py:807-885` | 种子 + 1~2 跳 + 抑制 |
| P1 | 召回路径调试 | `main.py` 命令区 | 新增 `/ltm_why <序号>`：显示「经由哪条边想起」 |
| P2 | episode 层 | `engine.py:200-378`、`core.py:1017` | 总结产出 episode，实时不再直接语义化 |
| P2 | 睡眠任务 | `main.py:400-413`（注册后台循环）+ 新文件 `sleep.py` | 复用 `engine.py:578` 的批处理/回滚模式与 `_summarizing_scopes` guard |
| P3 | 情绪扩展 | `affection.py:275-288`、`458-554`、`717-753` | valence/arousal + 心情注入 |
| P3 | 再巩固 | `engine.py:380-500` + 总结 prompt | 带 id 的召回记忆进入 prompt，支持 `supersedes` |
| P4 | 来源/置信度 | `core.py:1017`、注入文本（`main.py:1020-1040`） | `source`/`confidence` 与「不确定」标注 |
| P4 | 可视化 | `web.py:75-104`（新路由）、`app.js` 新 Tab、`index.html:17-23` | 遗忘曲线 / 联想网络 / 睡眠日志，纯 SVG 手绘（不引 CDN） |

> 新配置项按 AGENTS.md 的 checklist 六处同步：`_conf_schema.json` → `web.py:_ALLOWED_KEYS`(`407-428`) / `_CONFIG_KEYS`(`455-476`) / 类型集(`429-448`) → `app.js:CFG_FIELDS`(`884-942`) → `README.md` → `changelog.md`。
> 新增 Web API 三处：`web.py` 路由表（`75-104`）+ handler（仿 `_api_stats` `127-176`）+ `app.js` 调用。
> ChromaDB 新增 metadata 字段时，`chroma_db.py` 的 add/upsert/解析**三处都要改**。

---

## 8. 新增配置项（建议）

统一前缀 `brain_`，前端 `cfgGroup` 增加一条 `^brain_ → 🧠 类脑`（`app.js:948-956`）。

| key | 类型 | 默认 | 说明 |
|---|---|---|---|
| `brain_enabled` | bool | true | 类脑机制总开关（关掉 = 完全旧行为） |
| `brain_forgetting_model` | str | `fsrs` | `exp`=旧指数衰减 / `fsrs`=稳定性模型 |
| `brain_access_boost` | float | 0.35 | 每次召回对稳定性的增益上限 |
| `brain_salience_enabled` | bool | true | 编码显著性门控 |
| `brain_link_enabled` | bool | true | 写入时建联想边 |
| `brain_link_threshold` | float | 0.55 | 建边的最低相似度 |
| `brain_spread_enabled` | bool | true | 检索时扩散激活 |
| `brain_spread_hops` | int | 2 | 扩散跳数（1~2，别超过 2） |
| `brain_spread_decay` | float | 0.5 | 每跳衰减 |
| `brain_wm_enabled` | bool | true | 工作记忆槽位 |
| `brain_wm_capacity` | int | 4 | 槽位数（3~7） |
| `brain_wm_tau_minutes` | int | 10 | 激活衰减时间常数 |
| `brain_sleep_enabled` | bool | false | 睡眠巩固（涉及新增 LLM 调用，默认关） |
| `brain_sleep_interval_hours` | float | 6 | 睡眠间隔 |
| `brain_sleep_batch` | int | 8 | 每批 episode 数 |
| `brain_sleep_idle_minutes` | int | 15 | 用户空闲多久才整理 |
| `brain_mood_enabled` | bool | false | 情绪调制记忆 |
| `brain_mood_congruence` | float | 0.15 | 心境一致性加成 |
| `brain_reconsolidation_window_minutes` | int | 10 | 再巩固窗口 |
| `brain_confidence_enabled` | bool | true | 来源/置信度展示与注入提示 |

---

## 9. 路线图

| 阶段 | 内容 | 新增 LLM 调用 | 预估 | 风险 | 验收 |
|---|---|---|---|---|---|
| **P0 记忆会忘也会牢** | schema 升级 + FSRS-lite + 提取强化 + 显著性 | 0 | 2~3 天 | 低（纯本地计算，可开关） | 同一事实重复出现稳定性上升；30 天琐事不再召回、重要事件仍召回 |
| **P1 记忆会联想** | links 建边 + 扩散激活 + 抑制 + `/ltm_why` | 0 | 2~3 天 | 中（排序变化需调参） | 「上次那件事」类模糊指代召回到跨话题相关记忆；`/ltm_why` 能显示路径 |
| **P2 记忆会睡觉** | episode 层 + 睡眠任务 + 巩固日志 + 修剪 | +1/次，默认 1~2 次/天 | 3~5 天 | 中高（后台任务、并发、成本） | 睡眠日志可见；episode 被压成语义记忆；总量受控 |
| **P3 记忆有情绪** | valence/arousal + mood-congruent + 唤醒优先巩固 | 0（复用现有情绪评估） | 2~3 天 | 中（可能过拟合人设） | 高唤醒事件更牢；心情影响召回倾向 |
| **P4 记忆可解释** | source/confidence + 再巩固窗口 + 管理页脑图/遗忘曲线 | 0 | 2~3 天 | 低 | UI 能看到遗忘曲线、联想网络、来源标注 |

**最小可行脑（MVP）= P0 + P1**：不增加任何 LLM 调用、不改数据存储格式、只改排序与元数据，就能得到「会忘、越用越牢、会联想」三个最像人的行为。建议先做这两个阶段。

---

## 10. 风险与约束

1. **LLM 成本**：唯一显著增量是睡眠任务。用「批处理 + 每日上限 + 只在有未巩固 episode 时跑 + 默认关」控制。
2. **性能**：记忆条目含 embedding，KV 是全量读改写（`core.py:555-567`）。扩散激活本身很便宜，但要避免每轮多次全量读——用 `_memory_cache` + 检索缓存（`_retrieval_cache`，`core.py:780-805`）。若中期条目变大，可把「向量」与「元数据」拆成两个 KV 前缀，减少写放大（P2 再评估）。
3. **并发**：睡眠任务与在线总结必须互斥（沿用 `_summarizing_scopes` 的 scope 级 guard）；已知坑：锁 dict 只在 `/new` `/del` 时清理，运行中任务会重建新锁（`main.py:698-701`），新任务的 guard 要放在**进程级 set** 里而不是锁对象上。
4. **一致性**：ChromaDB 只做向量索引，图与稳定性只存 KV；Chroma 路径检索后要回读 KV 拿完整记忆体。
5. **降级安全**：旧版本读新字段会保留但忽略；新版本读旧数据自动补默认值。所有新机制挂在一个总开关下。
6. **幻觉风险**：睡眠任务会「归纳」，可能产生用户没说过的事实。必须：`source` 标注 + 保留 `revisions` + 不自动删除用户原话 + 管理页可回滚（复用 `ltm_memories_backup_` 备份机制，`core.py:488-508`）。
7. **过度拟人**：情绪状态注入要克制（只给一行语气提示，不给数值），否则会破坏人设一致性。
8. **参数别一次全开**：先把 P0 的 `brain_access_boost`、`brain_salience_enabled` 调稳，再上 P1 的扩散系数；每加一个机制都要有「关掉后回到旧行为」的开关。

---

## 11. 参考文献（便于核对机制）

- Hebb, D. O. (1949). *The Organization of Behavior*.
- Bliss, T. V. P., & Lømo, T. (1973). Long-lasting potentiation of synaptic transmission in the dentate area. *J Physiol*.
- Markram, H., Lübke, J., Frotscher, M., & Sakmann, B. (1997). Regulation of synaptic efficacy by coincidence of postsynaptic APs and EPSPs. *Science*.
- McClelland, J. L., McNaughton, B. L., & O'Reilly, R. C. (1995). Why there are complementary learning systems in the hippocampus and neocortex. *Psychological Review*.
- Wilson, M. A., & McNaughton, B. L. (1994). Reactivation of hippocampal ensemble memories during sleep. *Science*.
- Wagner, U., Gais, S., Haider, H., Verleger, R., & Born, J. (2004). Sleep inspires insight. *Nature*.
- Nader, K., Schafe, G. E., & LeDoux, J. E. (2000). Fear memories require protein synthesis in the amygdala for reconsolidation after retrieval. *Nature*.
- Anderson, M. C., Bjork, R. A., & Bjork, E. L. (1994). Remembering can cause forgetting: retrieval dynamics in long-term memory. *JEP:LMC*.
- McGaugh, J. L. (2004). The amygdala modulates the consolidation of memories of emotionally arousing experiences. *Annu Rev Neurosci*.
- Bower, G. H. (1981). Mood and memory. *American Psychologist*.
- Schultz, W., Dayan, P., & Montague, P. R. (1997). A neural substrate of prediction and reward. *Science*.
- Cowan, N. (2001). The magical number 4 in short-term memory. *Behavioral and Brain Sciences*.
- Collins, A. M., & Loftus, E. F. (1975). A spreading-activation theory of semantic processing. *Psychological Review*.
- Rao, R. P. N., & Ballard, D. H. (1999). Predictive coding in the visual cortex. *Nature Neuroscience*.
- Friston, K. (2010). The free-energy principle: a unified brain theory? *Nature Reviews Neuroscience*.
- Yassa, M. A., & Stark, C. E. L. (2011). Pattern separation in the hippocampus. *Trends in Neurosciences*.
- Johnson, M. K., Hashtroudi, S., & Lindsay, D. S. (1993). Source monitoring. *Psychological Bulletin*.
- Ebbinghaus, H. (1885). *Über das Gedächtnis*；Cepeda et al. (2006). Distributed practice in verbal recall tasks. *Psychological Bulletin*.
- Ye, J. et al. (2022). A Stochastic Shortest Path Algorithm for Optimizing Spaced Repetition Scheduling (FSRS). *KDD*.
