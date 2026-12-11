# 去重合并的补丁机制 · 设计稿

> 状态：**设计稿 · 一行代码未动** · 日期：2026-12-11 · 作者：大肥鱼 🐋
>
> 一句话：去重命中时不再吞掉新内容的差异，而是让 AI 从新条目里挑出「补丁」挂在老条目上；
> 补丁溢出（>5）时把新内容存成独立记忆，老条目走失效链退场，老补丁去留由与新记忆的重复/冲突决定。
>
> **实施决策**：主人明确「这种更新的效果我自己都拿不准，不能直接在 develop 分支做」，
> 后续找时间单独开分支实施。本文只记录结论与决策沿革，不含任何已落地代码。

---

## 状态速览

| 主题 | 结论 | 代码现状 |
| --- | --- | --- |
| 加「摘要」字段提高去重精度 | ❌ 否决：摘要删细节，方向相反 | 无改动 |
| 用 `meta.variants` 存差异 | ❌ 不够：输出层不读 meta，召回看不见 | 无改动 |
| 向量判定「更新 vs 补充」 | ❌ 否决：语义活，纯向量分不清 | 无改动 |
| **AI 挑补丁 + 扁平补丁列表 + 溢出升级** | ✅ 设计闭合，待实施 | **一行未动** |

---

# 第一部分 · 起因与现状诊断

## 1.1 起因

写入两条记忆时触发了去重合并，原本要写入的内容没有新建，而是变成了 `x_d4dcfa06f1bf`
加活跃度。两条记忆主题高度重叠，但**细节侧重不同**：

| 来源 | 独有细节 |
| --- | --- |
| 被拦下的那条 | 旧条目给明确报错、自动复用、"连壳一并删除"的迁移兼容处理；落点带 `src/` 前缀 |
| 库里保留的那条 | 硬约束写进 `CORE_RULES.md`、当前注册 27 个工具、取代旧的"记忆空洞/软链"结论 |

问题不是"判错了"——两条核心结论确实是同一个（跨项目共享记忆 = 建库时绑定同一库，
不做事后 `memory_promote`）。按库的纪律，同一结论不该存两份。
真正的问题是：**合并后差异细节没了落点**，只剩一条 id 加活跃度。

## 1.2 去重实际怎么判的

| 环节 | 代码位置 | 行为 |
| --- | --- | --- |
| 取文本 | `store.py:710` | 把 content 全文送 embedding（上限 6000 字，`embeddings.py:17`） |
| 找候选 | `store.py:656` | 经验向量表 top-3 余弦检索，wal 只比活着且未归档的 |
| 判重 | `store.py:667` | `sim = (1+cos)/2`，最高分 ≥ `dup_floor = 0.90` 即命中 |
| 命中后 | `store.py:719-749` | **正文一字不改**，只 `activity += max(dup_bonus=0.30, inherited)`，返回既有条目 |
| 新内容去哪 | `store.py:736-744` | 完整写进 `memory_events.meta.source_content`，只进审计日志 |

有个容易踩的坑：`dup_floor = 0.90` 听着很严，映射回原始余弦其实只有 **cos ≥ 0.80**。
同一主题、不同措辞的两段文字达到这个值非常容易——这次实测相似度 0.9391。

## 1.3 三处 meta，别混了

| 位置 | 内容 | 现状 |
| --- | --- | --- |
| 经验条目的 `meta` 列（`knowledge` 表） | 由 `write_experience(meta=...)` 传入 | **225 条全是 `{}`**。MCP 的 `memory_write` 签名没有 `meta` 参数，复盘写入也没传 |
| 审计事件的 `meta` 列（`memory_events` 表） | dedup / compress / verify 等事件补充 | 有货，见下 |
| 库级 `meta` 表 | `schema_version=5`、`BAAI/bge-m3`、1024 维、`vec_source`、`last_judge_at` | 正常 |

`memory_events.meta` 的实际分布：

| 事件 | 条数 | meta 字段 |
| --- | --- | --- |
| `level` | 756 | 全空 `{}` |
| `verify` | 65 | 全空 `{}` |
| `dedup`（老格式） | 8 | 全空 `{}`，相似度只能从 `reason` 抠 |
| `dedup`（新格式） | 2 | `source_content`、`source_kind`、`match`、`similarity`、`dup_floor`、`bonus_floor`、`inherited` |
| `compress` | 3 | `before_len`、`after_len`、`compression_level`、`target_level` |
| `recall_feedback` | 2 | `hits` |

老格式那 8 条的 `reason` 被截断到 80 字，历史细节已无法完整捞回；新写入的没问题。

## 1.4 实测记录

库位置：`Z:\AI_Memory\libraries\humanitymemory\workspace.db`（registry.json 登记）。

- `x_d4dcfa06f1bf` 正文：图2那条（"没有事后提升路径…当前注册 27 个工具"）
- 该条 `activity=0.3`、`forget_level=4`、`confidence=0.9`
- dedup 事件：`similarity=0.9391`、`dup_floor=0.9`、`bonus_floor=0.3`、`inherited=0.0`、`match=vector`
- 被吞的图1全文完整躺在 `source_content` 里，一字不差

## 1.5 recall 带不带这些东西

**都不带。**

| 东西 | recall 可见 | 原因 |
| --- | --- | --- |
| 审计事件的 `source_content` | ❌ | `recall()` 只调 `search()`，不查 `memory_events` 表 |
| 经验条目的 `meta` | ❌ | `mcp_server.py:668` 默认 `lines` 走 `to_line()`，只拼 `[id] (项目经验) content`；`format="full"` 走 `to_dict()`，而 `Experience.to_dict()`（`models.py:166-201`）没有 meta 字段 |

`memory_list` 也走 `to_dict()`——**当前所有对外接口都不输出 meta**。
所以只写 `meta.patches` 而不改输出层，等于白写。

---

# 第二部分 · 为什么"加摘要"不行

| 理由 | 说明 |
| --- | --- |
| 摘要的本质是删细节 | 在乎的恰恰是细节。正文 embed 可能 0.88（勉强不合并），摘要化后都变成"跨项目共享记忆方案变更"，反而升到 0.93 → 更容易合并，方向正好相反 |
| 判据没变 | 还是 `sim ≥ 0.90`，只是换了段文本去 embed。换包装不换尺子 |
| 循环论证 | 摘要要写好，得先知道"什么是关键差异"——正是要解决的那个判断 |
| 成本不对 | 还要改 schema、索引、排序，收益为负 |

---

# 第三部分 · 方案演进（决策沿革）

## 3.1 `meta.variants` 提议 → 不够

第一版建议：命中时把新内容差异追加到既有条目的 `meta.variants`，返回结果带上 `source_content`。
核对输出层后发现**只写不读等于白写**（见 §1.5），必须同时改 `to_line()` / `to_dict()`。

## 3.2 补丁机制 → 方向正确

主人提出完整设计：从新条目中挑出不同内容打成补丁；补丁跟随召回回归，AI 收到原文 + 补丁；
补丁写入也查重，重复内容精简掉，直到没有新信息。

关键洞察（主人原话精神）：能触发 dedup 的两条语义同向，差异是补充而非否定，所以补丁不会互相打架。

## 3.3 "补丁不能打补丁" → 结构约束

补丁永远是**相对于原文的差异**，不是相对于其他补丁的差异。精简老补丁只能删除或替换，
不能生成"针对老补丁的补丁"。`patches` 永远是扁平数组：

```
原文
├── 补丁 A        ✅
├── 补丁 B        ✅
└── 补丁 C        ✅

原文
└── 补丁 A
    └── 补丁 A 的补丁   ❌ 禁止
```

## 3.4 向量替换规则 → 主人否决

我曾提议用 0.95 相似度阈值判定"27→28 的同义更新"并替换老补丁。
主人否决：**写补丁需要 AI 处理，目前无法依靠纯向量化判定**。
语义活交给 AI——它看得到上下文，能分清"更新"和"整段重写"。

## 3.5 覆盖优先 + 溢出升级 → 定稿

- 补丁优先覆盖，不是优先保留：**老补丁直接丢弃**
- 上限默认 5，可配置
- 超过 5（替换按删一加一计）→ 强制保存为新记忆条目，继承老条目活跃度

## 3.6 失效链 → 最后一块

主人补充：强制创建时老记忆**按失效链失效**（`invalidated_by = N.id`）。

这个选择顺手解决一个技术坑：`store.py:613` 里 `invalidates` 会自动绕过查重
（`allow_duplicate or bool(invalidates)`）。溢出时 X 和 E 必然高度相似，
走普通写入 N 会被再次拦下；走失效链天然不会。

E 的补丁去留（主人明确）：**按是否与 N 的内容重复/冲突判定——重复的/冲突的原地丢弃，
其余转给 N**。不能留在 E 上，否则 E 失效后默认检索不返回，补丁等于被一起隐藏。

---

# 第四部分 · 最终规则集（已确认）

## 4.1 补丁的产生

- dedup 命中时，由 **AI** 从新条目 X 中挑出 E（含其补丁）尚未包含的信息，作为补丁
- **纯向量不参与判定**——语义活交给 AI
- 扁平结构，**补丁不能打补丁**

## 4.2 补丁的写入

- **优先覆盖**：新补丁与老补丁重复或冲突 → 老补丁直接丢弃；其余追加
- 上限默认 **5**，可配置
- 替换按"删一加一"计，不增加总数；只有净追加才占用名额

## 4.3 溢出路径（结果 > 5）

1. 放弃打补丁，X 强制存为新记忆 N
2. N 继承 E 的活跃度；E 走失效链失效（`invalidated_by = N.id`）
3. E 的补丁逐个对照 N：**重复或冲突 → 原地丢弃；都不沾 → 转给 N**
4. E 的正文和已丢弃的补丁仍在库中，但默认检索不返回，可用 `include_invalid=true` 查历史

## 4.4 召回

- 补丁跟随记忆召回一起返回，AI 收到**原文 + 补丁**

---

# 第五部分 · 实现备注（不需要拍板）

| 项 | 说明 |
| --- | --- |
| 活跃度继承的 clamp | `store.py:784` 把传入的 `activity` 钳在 `[0,1]`。E 的活跃度经 dedup 每次 +0.3，很容易超 1，直接传参会截断。实施时不传 `activity` 参数，创建 N 后直接 `UPDATE activity = E.activity` |
| `lines` / `full` 分工 | `to_dict()` 出全文补丁；`to_line()` 只显示"另含 N 条补丁"的预览行，避免省 token 的设计被撑爆 |
| 经历不参与 | 经历不查重（`store.py` 明确"同一天做两次同样的排查是两件事"），自然没有补丁 |

## 5.1 结构性约束：AI 不在 `memory_write` 里面

`write_experience`（`store.py:678`）的查重是同步、纯向量的，全项目没有任何 LLM 调用
（`store.py:2273` 明写"模型零参与"，只有 `/v1/embeddings` 服务）。
所以"AI 挑补丁"塞不进现有的一次写入调用，必须拆两段：

1. `memory_write(X)` 命中后照常返回 `deduped=True`，但**额外带上 `patch_context`**
   （X 全文 + E 正文 + E 的补丁），让 AI 有东西可判
2. AI 判完再调一次 `memory_patch(item_id, patches=[...])`，由它做覆盖/追加/计数/溢出

好处：`memory_write` 语义不变，不写补丁时行为和现在完全一样。
代价：多一次往返、多一个工具面。

---

# 第六部分 · 实施落点（待开分支后）

| 文件 | 改什么 |
| --- | --- |
| `src/humanity_memory/store.py` | `write_experience` 命中分支返回 `patch_context`；新增补丁写入与溢出升级逻辑；`invalidate` 联动 |
| `src/humanity_memory/mcp_server.py` | `memory_write` 输出 `patch_context`；新增 `memory_patch` 工具 |
| `src/humanity_memory/models.py` | `Experience.to_dict()` 输出补丁全文；`to_line()` 加预览行 |
| `src/humanity_memory/memory.default.toml` | `[dedup]` 下加 `patch_limit`（默认 5）等配置 |
| `tests/test_dedup.py` | 补用例：新补丁追加、重复补丁剔除、同义覆盖、补丁不嵌套、溢出升级 + 活跃度继承、失效链、补丁去留、召回输出带补丁 |

## 6.1 实施前置条件

- **不在 develop 分支做**，单独开分支（主人明确要求）
- 先在测试库验证，不直接对生产库（`Z:\AI_Memory\libraries\humanitymemory`）动手
- 改动只留工作区，不擅自 add/commit/push

## 6.2 效果验证要点

这套改动的风险在于"效果拿不准"，实施后至少验证：

- 补丁是否真的比"整条吞掉"保留了更多细节（用本次这两条记忆做回归样本）
- 补丁跟随召回后，AI 是否真的读到了补丁（检查 `lines` 和 `full` 两种格式）
- 溢出升级频繁吗——如果经常触发，说明 `dup_floor = 0.90` 本身太松，该先调阈值而不是加补丁
- 老补丁转移给 N 后，是否出现"补丁正文与 N 正文重复"（转移判定的漏网）

---

## 附：本次讨论的基础事实来源

- 去重实现：`src/humanity_memory/store.py:643-749`
- 输出层：`src/humanity_memory/models.py:166-210, 372-411`
- MCP 工具面：`src/humanity_memory/mcp_server.py:376, 640-683`
- 配置：`src/humanity_memory/memory.default.toml:245-252`
- 实测库：`Z:\AI_Memory\libraries\humanitymemory\workspace.db`（只读查询）
