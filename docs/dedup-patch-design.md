# 去重合并的补丁机制 · 设计稿

> 状态：**设计稿 · 一行代码未动** · 日期：2026-12-11 · 作者：大肥鱼 🐋
>
> 一句话：去重命中时不再吞掉新内容的差异，而是让 AI 从新条目里挑出「补丁」挂在老条目上；
> 补丁溢出（>5）时把新内容存成独立记忆，老条目走失效链退场，老补丁去留由与新记忆的重复/冲突决定。
>
> **实施决策**：主人明确「这种更新的效果我自己都拿不准，不能直接在 develop 分支做」，
> 后续找时间单独开分支实施。本文只记录结论，不含任何已落地代码。

## 决策速览

| 方案 | 状态 | 一句话理由 |
| --- | --- | --- |
| **AI 挑补丁 + 扁平补丁列表 + 溢出升级** | ✅ 定稿，待实施 | 见下方规则集 |
| 加「摘要」字段提高去重精度 | ❌ 否决 | 摘要删细节，而细节正是要保的东西；判据没变，反而更容易合并 |
| `meta.variants` 存差异 | ❌ 不够 | 输出层不读 meta，召回看不见；只写不读等于白写 |
| 向量判定「更新 vs 补充」 | ❌ 否决 | 语义活，纯向量分不清同义更新与整段重写 |
| 补丁嵌套（补丁再打补丁） | ❌ 禁止 | 补丁永远相对原文，结构必须扁平 |

---

# 一、规则集（核心）

## 1.1 补丁的产生

- dedup 命中时，由 **AI** 从新条目 X 中挑出 E（含其补丁）尚未包含的信息，作为补丁
- **纯向量不参与判定**——语义活交给 AI，它看得到上下文
- 扁平结构，**补丁不能打补丁**：补丁永远是相对于原文的差异，精简老补丁只能删除或替换，
  不能生成「针对老补丁的补丁」

## 1.2 补丁的写入

- **优先覆盖**：新补丁与老补丁重复或冲突 → 老补丁直接丢弃；其余追加
- 上限默认 **5**，可配置
- 替换按「删一加一」计，不增加总数；只有净追加才占用名额

## 1.3 溢出路径（结果 > 5）

1. 放弃打补丁，X 强制存为新记忆 N
2. N 继承 E 的活跃度；E 走失效链失效（`invalidated_by = N.id`）
3. E 的补丁逐个对照 N：**重复或冲突 → 原地丢弃；都不沾 → 转给 N**
   （不能留在 E 上，E 失效后默认检索不返回，补丁会被一起隐藏）
4. E 的正文和已丢弃的补丁仍在库中，默认检索不返回，可用 `include_invalid=true` 查历史

## 1.4 召回

- 补丁跟随记忆召回一起返回，AI 收到**原文 + 补丁**

## 1.5 经历不参与

经历不查重，自然没有补丁，不纳入本机制。

---

# 二、接口与数据契约

## 2.1 两阶段工具链

`write_experience`（`store.py:678`）的查重是同步、纯向量的，全项目无 LLM 调用
（`store.py:2273` 明写「模型零参与」，只有 `/v1/embeddings`）。因此「AI 挑补丁」
塞不进现有的一次写入调用，必须拆两段：

1. `memory_write(X)` 命中后照常返回 `deduped=True`，但**额外带上 `patch_context`**
   （X 全文 + E 正文 + E 的补丁），供 AI 判定
2. AI 判完调 `memory_patch(item_id, patches=[...])`，由它做覆盖/追加/计数/溢出

- **好处**：`memory_write` 语义不变，不写补丁时行为与现在完全一致
- **代价**：多一次往返、多一个工具面

## 2.2 数据落点

`meta.patches`（扁平数组）。经验条目的 `meta` 列目前 225 条全为 `{}`，是干净的命名空间，无需迁移存量。

## 2.3 输出分工

- `to_dict()`（`format="full"`）：输出补丁全文
- `to_line()`（默认 `lines`）：只显示「另含 N 条补丁」的预览行，避免省 token 的设计被撑爆

---

# 三、实施落点（待开分支后）

| 文件 | 改什么 |
| --- | --- |
| `src/humanity_memory/store.py` | `write_experience` 命中分支返回 `patch_context`；新增补丁写入与溢出升级逻辑；`invalidate` 联动 |
| `src/humanity_memory/mcp_server.py` | `memory_write` 输出 `patch_context`；新增 `memory_patch` 工具 |
| `src/humanity_memory/models.py` | `Experience.to_dict()` 输出补丁全文；`to_line()` 加预览行 |
| `src/humanity_memory/memory.default.toml` | `[dedup]` 下加 `patch_limit`（默认 5）等配置 |
| `tests/test_dedup.py` | 补用例：新补丁追加、重复补丁剔除、同义覆盖、补丁不嵌套、溢出升级 + 活跃度继承、失效链、补丁去留、召回输出带补丁 |

## 3.1 三个必须绕开的坑

| 坑 | 位置 | 处理 |
| --- | --- | --- |
| 活跃度 clamp | `store.py:784` 把传入的 `activity` 钳在 `[0,1]`；E 经 dedup 每次 +0.3，很容易超 1 | 不传 `activity` 参数，创建 N 后直接 `UPDATE activity = E.activity` |
| 溢出时 N 被二次拦下 | `store.py:613`：`allow_duplicate or bool(invalidates)` | 走失效链创建 N，`invalidates` 自动绕过查重 |
| 只写不读 | `mcp_server.py:668` 默认 `lines` 走 `to_line()`；`full` 走 `to_dict()`，两者都不输出 meta（`models.py:166-210`），`memory_list` 同理 | 必须同步改 `to_line()` / `to_dict()`，否则补丁召回不可见 |

---

# 四、实施前置与效果验证

- **不在 develop 分支做**，单独开分支（主人明确要求）
- 先在测试库验证，不直接对生产库动手
- 改动只留工作区，不擅自 add/commit/push

效果验证要点（这套改动的风险在于「效果拿不准」）：

- 补丁是否真的比「整条吞掉」保留了更多细节（用本次这两条记忆做回归样本）
- 补丁跟随召回后，AI 是否真的读到了补丁（检查 `lines` 和 `full` 两种格式）
- 溢出升级是否频繁——若经常触发，说明 `dup_floor = 0.90` 本身太松，该先调阈值而不是加补丁
- 老补丁转移给 N 后，是否出现「补丁正文与 N 正文重复」（转移判定的漏网）

---

# 附录 · 事实依据

## A. 现状诊断（结论所依据的事实）

**去重怎么判**：`store.py:643-749` 取 content 全文 embed（上限 6000 字）→ 经验向量表 top-3 余弦 →
`sim = (1+cos)/2 ≥ dup_floor = 0.90` 命中 → 正文一字不改，只 `activity += max(0.30, inherited)`，
新内容完整写进 `memory_events.meta.source_content`。

- `dup_floor = 0.90` 映射回原始余弦其实只有 **cos ≥ 0.80**，同主题不同措辞极易达到；本次实测 `similarity=0.9391`
- 三处 meta：经验条目 `meta` 列全空；审计事件 `memory_events.meta` 有货但 recall 不查；库级 `meta` 表正常
- 老格式 8 条 dedup 事件的 `reason` 被截断到 80 字，历史细节已无法完整捞回；新写入的没问题

**为什么 recall 看不到 meta**：`recall()` 只调 `search()`，不查 `memory_events`；输出层 `to_line()` /
`to_dict()` 都不输出 meta。所以「只写 `meta.patches`」无效。

## B. 实测样本

- `x_d4dcfa06f1bf` 正文为图2那条（「没有事后提升路径…当前注册 27 个工具」），`activity=0.3`、`forget_level=4`、`confidence=0.9`
- 被吞的图1全文完整躺在 dedup 事件的 `source_content` 里，一字不差
- 两条主题同一结论，差异在细节侧重——合并方向没错，错在差异没有落点

## C. 事实来源

- 去重实现：`src/humanity_memory/store.py:643-749`
- 输出层：`src/humanity_memory/models.py:166-210, 372-411`
- MCP 工具面：`src/humanity_memory/mcp_server.py:376, 640-683`
- 配置：`src/humanity_memory/memory.default.toml:245-252`
- 实测库：`Z:\AI_Memory\libraries\humanitymemory\workspace.db`（只读查询）
