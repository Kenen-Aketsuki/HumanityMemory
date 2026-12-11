# 记忆库自动化：预取、反馈、Harness 适配与日志自动整理 · 设计记录

> 状态：设计记录 · 日期：2026-12-09 ~ 2026-12-11 · 作者：大肥鱼 🐋
>
> 一句话：把「记忆怎么用」从**靠 AI 自觉**改成**系统自动**——每轮输入前自动预取（已实现）、
> 用完由 AI 打分决定活跃度（已实现）、会话结束时自动整理日志（纯调研，待实现）。
>
> 本文只记录三段讨论的结论与决策沿革。**前两部分代码已落地**（给出落点与验证结果），
> **第三部分一行代码未动**，是主人明确要求「先不改代码」的待办设计稿。
> 前两部分的适配器编写指南见 `docs/WRITING_HARNESS_ADAPTERS.md`，本文不重复其操作细节。

---

## 状态速览

| 主题 | 状态 | 代码落点 |
| --- | --- | --- |
| weak_recall 每轮预取 + 0~10 反馈 | ✅ 已实现并验证 | `uid.py` / `store.py` / `mcp_server.py` / `cli.py` |
| Harness 抽象层（WorkBuddy / DSH 内置 + 用户自写） | ✅ 已实现并验证 | `harness/` 包 + `memory.default.toml` 的 `[harness]` 段 |
| 日志自动整理（触发 + 提炼全托管） | 🔬 纯调研，未实现 | 无；本文 §3 是待拍板设计稿 |

三段是同一条思路的递进：**先让记忆主动找到 AI**（预取），**再让 AI 的反馈有据可依**（打分），
**最后连整理都不用 AI 操心**（自动 consolidate）。

---

# 第一部分 · weak_recall 每轮预取 + 反馈闭环（已实现）

## 1.1 起因

主人想在「一轮会话开始时预 recall 一轮，直接给 AI 看本次可能关联的记忆」。
平台侧确认可行：WorkBuddy 桌面端有 `UserPromptSubmit` 钩子，能在 AI 看到输入前跑脚本，
把结果塞进 `additionalContext`；项目也已有 CLI 召回入口。缺的只是自动触发这一层。

## 1.2 三道坎（为什么不能「每轮无脑 recall」）

| 坎 | 后果 |
| --- | --- |
| 记忆库自己的指南反对 | `recall-guide.md` 把「每次对话无脑召回一次」明确列为不该召回，理由是无关内容稀释注意力 |
| 活跃度被污染 | `memory_recall` 内部会 `_reinforce` + `_log_retrieval`，每轮召回等于给命中项续命，遗忘曲线失真 |
| 裸 `search` 被闸门挡 | 复盘时间窗外裸 `search` 返回 `REVIEW_REQUIRED`，只读预取没有现成 CLI 入口 |

## 1.3 核心设计：职责三分

主人的思路是把「这次召回算不算真实使用」交给 AI 判断，绕开无脑续命的死结。最终形态：

| 角色 | 负责 | 不负责 |
| --- | --- | --- |
| hook / 适配器 | **何时召回**（每轮输入前，确定性） | 不碰活跃度、不打分 |
| AI | **召回有没有用**（0~10 分判断） | **禁止自己调 weak_recall** |
| 工具 | **加多少活跃度**（公式换算） | 不做判断 |

「AI 禁止调用 weak_recall」是承重墙：weak_recall 只做 CLI 子命令，**不注册进 MCP 工具集**，
AI 在工具列表里根本看不到它。feedback 是 AI 唯一能写活跃度的入口。

## 1.4 uid 设计（跨进程召回凭据）

hook（CLI 子进程）与 MCP server（常驻进程）是两个进程，反馈必须靠一个自包含的凭据串起来：

```
uid = base64url(JSON{ ts, query, lib, hits:[(db,table,rowid,sim)] })
```

- **无签名**：主人明确「自己骗自己没意思，AI 真想刷分直接重复 recall 就行」——签名只增加复杂度。
- **30 分钟时效**：旧会话的 uid 不能事后复用。
- **一次性消费**：feedback 写一行 `memory_events` 审计（reason 存 uid），第二次反馈直接拒绝。
- **库路径自愈**：uid 里带库路径，feedback 按该路径**自己开库写**，不依赖 MCP server 当前工作区。
  这是 DSH / 钩子跨进程错位的 correctness 必需——不是防作弊护栏。
- **规范路径坑**：本机库同时有 UNC `\\100.80.42.86\...` 和 `Z:` 映射两种路径，UNC 下 sqlite 探测失败
  （`probe_schema_version=unknown`）。uid 改为记 `layout.workspace_db.parent` 的 `Z:` 规范路径后解决。
- **lib 校验**：uid 里带库标识，feedback 不校验「和 MCP 当前库一致」（否则 DSH 开头忘切库就全被拒），
  而是按 uid 路径直接写。

## 1.5 活跃度修正公式

| 场景 | 工具行为 |
| --- | --- |
| `weak_recall_feedback(uid, score)` 默认 **0 分** | 经验/经历按 `score/10 × activity_contribution` 加；10 分=正常加满，0 分=不加 |
| `memory_recall`（主动召回）默认 **10 分** | 召回时已按 10 分加满；`recall_feedback` 打低分做**负向修正** `(10−score)/10 × delta`，activity 不低于 0 |
| 日志 `retrievals` | **不抹**——「被哪些查询命中过」是事实，不因评分改写 |

`memory_recall` 保留（主人：「本来就不删，保留 AI 主动回忆的入口」），
新增 `recall_feedback` 给它打分。两个 feedback 工具共用 uid 与打分逻辑，只是默认值相反。

## 1.6 主人拍板的决策沿革

| # | 决策 | 定调 |
| --- | --- | --- |
| 1 | 反馈机制可行吗 | 可行，职责三分；但只解决活跃度污染，「稀释注意力」仍在 → 短输入不召回、feedback=0 条目后续降权 |
| 2 | AI 禁止调 weak_recall | 是承重墙，weak_recall 不进 MCP 工具集 |
| 3 | memory_recall 怎么办 | 保留；另加 recall_feedback（默认 10 分，低分负向修正） |
| 4 | uid 要不要签名 | 不要——「自己骗自己没意思」 |
| 5 | lines 数量 | 与正常 recall 一致（默认 6） |
| 6 | feedback 写库 | 按 uid 里的库路径直接打开写（自愈），不依赖 MCP server 当前库 |

## 1.7 实现落点与验证

| 文件 | 改动 |
| --- | --- |
| `src/humanity_memory/uid.py`（新） | RecallUid 编解码、30 分钟时效 |
| `store.py` | `weak_recall()` 只读召回（零写入、不强化、不受复盘闸门）；`apply_feedback()` 一次性消费 + 正负修正 |
| `mcp_server.py` | `memory_recall` 返回 uid；新增 `weak_recall_feedback`（默认 0）/ `recall_feedback`（默认 10） |
| `cli.py` | `weak-recall` 子命令；`harness` 命令组；`hook run` |
| `~/.workbuddy/settings.json` | 真装 `UserPromptSubmit` 钩子（timeout 15），未碰 `.codebuddy`（已卸） |

**实测**：0 分活跃度不变 ✓ / 10 分真实 +0.22 ✓ / 重复反馈被拒 ✓ / 端到端 hook 注入真实记忆 ✓。
**测试**：新增套件 29 个全绿；全量 486 通过 / 3 失败（3 个 `test_webtool` 依赖外部真实库
ISLAND/LILITH 内容变化，与本次改动无关，webtool 代码零改动）。

---

# 第二部分 · Harness 抽象层（已实现）

## 2.1 兼容性调研：三家钩子矩阵

| 层 | WorkBuddy | DSH | Cursor |
| --- | --- | --- | --- |
| MCP 工具层 | `mcp__humanity-memory__*` | `@deepseek-ai/dsh-mcp-client` 挂同款 | 同左（未内置） |
| 钩子配置 | `~/.workbuddy/settings.json` | `hooks.json` + `cordis.patch.yml` 挂 `@deepseek-ai/dsh-hooks-claude-code` | `~/.cursor/hooks.json` |
| `UserPromptSubmit` | ✅ 注入型，吃 `hookSpecificOutput.additionalContext` | ✅ 同格式（桥接同源） | ❌ 门控型：放行时 stdout 被丢弃，只能 block |

**Cursor 的真相**（查证花力气，结论明确）：Agents Window 的 `beforeSubmitPrompt` 输出只有
`continue` / `user_message`；Terminal UI 的 `UserPromptSubmit` 官方明确「放行时 stdout 被丢弃」。
唯一可注入入口是 `sessionStart` 的 `additional_context`（每会话一次、拿不到 prompt）。
做不到每轮一查 → 主人拍板**直接删除 Cursor 适配器**，不留降级壳。

## 2.2 抽象层接口

```python
class HarnessAdapter(Protocol):
    id: str; label: str
    @classmethod
    def detect(cls, env, home) -> Detection: ...          # 识别信号
    def install(self, *, hook_cmd, timeout_s, dry_run) -> InstallReport: ...
    def uninstall(self, *, dry_run) -> InstallReport: ...
    def status(self) -> InstallReport: ...
    def parse_event(self, raw) -> PromptEvent: ...        # stdin 解析
    def format_injection(self, *, lines, uid) -> str: ... # stdout JSON
```

两家的 hook 协议同源（Claude Code 格式），`format_injection` 走基类默认实现即可，
各适配器只写 `detect / install / status / uninstall`。

**识别只做一次**：安装期探测，结果固化进 hook 命令 `hook run --harness <id>`，运行期零探测。
理由很硬——DSH 会清洗子进程环境变量，且本机两家都装着，运行期按 env 或文件特征猜必然歧义。

## 2.3 收口决策：内置两家 + 用户自写 + 兜底

主人拍板三步收口：

1. **内置收口**：只 WorkBuddy + DSH，Cursor 删除（含测试、文档引用）。
2. **用户自写适配器**：配置文件声明 `.py` 路径，`importlib` 动态加载 + 协议校验 + id 冲突拒绝 + 进程内缓存。
3. **识别失败自动兜底**：`FallbackAdapter`（confidence 恒 0、静默放行、同时是可复制的最小模板），
   `detect_harness` 永不返回 None。代码内还留 `_EmergencyFallback`，配置/兜底全挂时也静默放行，
   **钩子任何情况都不阻断输入**。

## 2.4 配置驱动：不硬编码（主人纠正）

主人纠正：「不要硬编码，作为系统随包配置走。」——`registry.py` 不再 import 任何具体适配器类，
全部从 `[harness]` 配置加载。出厂 `memory.default.toml` 声明三键：

| 键 | 谁写 | 内容 | 为什么分开 |
| --- | --- | --- | --- |
| `builtin` | 随包出厂 | `模块路径:ADAPTER`，默认 workbuddy / dsh | `deep_merge` 对数组整体替换——用户写 `adapters` 不会冲掉内置 |
| `adapters` | 用户 | 自写 `.py` 文件路径 | 同上 |
| `fallback` | 随包出厂 | 兜底适配器模块路径 | 同上 |

三个内置模块尾部各导出一行 `ADAPTER = XxxAdapter` 供配置引用。改配置需**重启进程**（模块级缓存）。
`harness list` 输出 `load_errors` 便于排查配置写错（有错时退出码 1）。

## 2.5 实现落点与验证

`harness/{base,registry,workbuddy,dsh,fallback,hook,__init__}.py` + `docs/WRITING_HARNESS_ADAPTERS.md`。

**实测**：配置驱动加载内置 `['workbuddy','dsh']` ✓ / 外部适配器动态加载与识别 ✓ /
fallback 静默放行 ✓ / workbuddy 真实注入 ✓ / 安装层缺 `[harness]` 段时出厂层补齐 ✓。
测试 29 个全绿，全量 486 通过 / 3 失败（同 §1.7 的外部库问题）。

---

# 第三部分 · 日志自动整理（纯调研，未实现）

> 主人明确要求：先考虑可行性、暂不改代码。本节是**待拍板设计稿**，一行代码未动。

## 3.1 目标与触发时机

主人想「不再需要 AI 自觉整理日志。在归档/删除会话，或会话上下文长度达到阈值时自动整理。
我们只需要和 AI 快乐聊天」。

两个触发时机，WorkBuddy 原生都有对应事件，且都带 `transcript_path`：

| 时机 | 宿主事件 |
| --- | --- |
| 归档/删除会话 | `SessionEnd`，`reason=other` 明确含切换/删除/清空会话 |
| 上下文到阈值 | `PreCompact`，`trigger=auto/manual`，压缩前触发 |

**软提醒只能在压缩前有意义**（AI 还活着）；删除/归档时必须真跑——这是主人强调的约束。

## 3.2 核心矛盾：触发 ≠ 提炼

`consolidate_apply` 吃的是 AI 提炼后的 `experience` / `episodes`——**提炼是智能活**，
工具只做校验、查重、算活跃度、清空日志（记忆纪律写死「模型只交内容与初值」）。
而钩子是独立 CLI 子进程，**里面没有 LLM**。项目只有 embedding 客户端，没有 chat/completions 调用能力。

所以「挂个事件就自动整理」做不到——事件只是按钮，按钮后面没人干活。

## 3.3 三条路径

| 路径 | 做法 | 评价 |
| --- | --- | --- |
| A. 软提醒 | PreCompact 注入指令，让当前 AI 压缩前自觉 consolidate | 零改引擎，但仍靠 AI 自觉，半自动；删除/归档时无效 |
| B. 外部 LLM 自动提炼 | 钩子拿 transcript → 调 LLM 提炼 → apply | 真「只管聊天」，但配端点 + 提示词 + 有 API 成本；DSH 拿不到 transcript |
| C. 机械归档 | 钩子把 transcript 转成规范日志落库，提炼留给后续 | 不需 LLM，但只是「自动写日志」，没到「自动整理成经验」 |

## 3.4 用宿主自己的模型（主人定的方向）

主人：「外部 LLM 能否使用部署所在的 Harness？WorkBuddy 就用 WorkBuddy 的，DSH 就用 DSH 的。」

| 宿主 | 自带无头入口 | 认证 | 能用宿主模型吗 |
| --- | --- | --- | --- |
| WorkBuddy | 内置 `codebuddy -p`（`<WorkBuddy 安装根>/versions/<版本>/.../cli/bin/codebuddy`），支持 `--json-schema` / `--tools` | 宿主登录态 + bearer token | ✅ 配置上成立（额度未实跑） |
| DSH | `dsh --profile headless` | ⚠️ headless **不读 GUI 保存的登录凭据**，API key 走环境变量 / `$DSH_HOME/.env` | ⚠️ 能跑，但要单独配 key，不是直接用 GUI 登录 |
| Cursor | 官方 `cursor-agent -p` | Cursor 登录态 | ⚠️ 本机 PATH 没装，需单独安装 |

本机 `.credentials.yaml` 在（DSH GUI 已登录），但 headless 明确不读它——
「DSH 就用 DSH 的」在模型层面成立（都是 DeepSeek），**凭据层面要补一个 key**。

## 3.5 触发层三家矩阵

| 时机 | WorkBuddy | DSH | Cursor |
| --- | --- | --- | --- |
| 删除/归档 SessionEnd | ✅ 带 transcript_path | ❌ 桥接明确不支持 | ✅ fire-and-forget（输出不被使用，适合自动落库） |
| 压缩前 PreCompact | ✅ 可注入压缩指导 | ❌ 桥接明确不支持 | ✅ 仅 `user_message`（软提醒） |
| 对话记录可得 | ✅ 有 | ❌ 恒为空 | ✅ `CURSOR_TRANSCRIPT_PATH` |

DSH 那条是 Qlimen 桥接说明原文实测：*"上下文快满时自动写交接，在钩子这一层做不到：
桥接不支持 PreCompact / SessionEnd"*。不是配置问题，是桥接插件没实现这两个事件。

## 3.6 DSH 的真相：拦不住，也不需要拦

主人的关键区分：「DSH 无法拿到上下文，还是无法阻拦自带的压缩机制？如果是后者，那就没差。」

答案是**后者，而且能反过来利用**：

- 压缩器 `@deepseek-ai/dsh-compaction-basic`，`auto: true` 默认开启，在**步边界**读 token 压力决策——
  不是定时器、不是 prompt 能干预的。
- 本机 `cordis.patch.yml` 已把阈值调到 8 万 token（`thresholdRatio=0.08`）。
- 官方文档明确：模型没有读取自身 token 计数的工具，也没有触发压缩的工具；写进 `AGENTS.md`
  的阈值是「看起来有、永远不生效」的自欺条款。

所以 DSH 上纠结「拿不到 transcript」是伪问题——就算拿到也塞不进压缩流程。

## 3.7 反转：监听 compaction 事件，拿 DSH 自己的摘要

官方文档证实，压缩向 session 日志追加三个事件，全是 **log-only（不进 surface）**：

| 事件 | 载荷 | 作用 |
| --- | --- | --- |
| `compaction/start` | `{ turn }` | 取日志锁；`turn: null` 表示手动压缩 |
| `compaction/summary` | `{ summary, rawOutput?, shadowedRange, ... }` | **安全摘要投影** + 遮蔽区间 + seq 清单 + token 数 + provider/model 信封 |
| `compaction/end` | `{ turn, error? }` | 释放锁 |

关键：**摘要是 DSH 压缩时已经生成好的**（`ctx.llm.stream()` 直接调用），监听事件直接拿，
**零额外模型成本**——既不需 transcript，也不需外部 LLM。这正好绕开前两条路的死结。

第三方 cordis 插件 `dsh-pamyat-storozha`（3.1.3，MIT）就是干这个的：
从 agent 进程内部观察压缩、写服务日志，不压缩、不禁止、只观察。

## 3.8 监听方式确认（2026-12-11）

`compaction/*` **不是 hooks.json 事件，也不是 cordis 的 `Events`**，而是 DSH 的
**session 事件**（声明合并扩展 `SessionEventMap`）。所以：

- ❌ `hooks.json` 里的 `UserPromptSubmit` / `PreCompact` 桥接碰不到
- ✅ **写 cordis 插件，用 `ctx.on('session/event', ...)` 监听**——唯一入口

现成实现证据：`dsh-pamyat-storozha` 的 `src/index.js` 里两个 `ctx.on('session/event')` handler：
一个解析 `compaction/start | /summary | /end | /prune`，另一个管 `turn/start`、`turn/end`
和从 `event.data.usage` 测填充率。

```
dsh-compaction-basic → session 日志(log-only)
  ├─ compaction/start
  ├─ compaction/summary   ← summary / rawOutput? / range / model
  └─ compaction/end
        ↓ ctx.on('session/event')
   cordis 插件 → 读 event.data → spawn CLI / 写文件 → 记忆库
```

**挂载三层**：profile `package.json` 加插件依赖 → `cordis.patch.yml` 的 `insert` 段加配置 → **重启 DSH**
（配置启动时读一次）。插件是 JS，要把摘要送进 Python 记忆库需 `spawn` CLI 或写文件中转。

> **纠错记录**：上一轮曾说「本机插件 `dsh-context-guard`」——这是错的。
> 真实插件名是 `dsh-pamyat-storozha`，且**本机根本没装**任何同类插件。
> 「监听 compaction 事件拿 DSH 摘要」的方向正确，由官方文档 + 该插件实现双重证实。

## 3.9 递归触发坑

SessionEnd 钩子里调 `codebuddy -p` 提炼 → 子 CLI 会话结束 → **又触发 SessionEnd 钩子** → 无限递归。
必须在钩子脚本里设标记环境变量（如 `HM_CONSOLIDATING=1`），子会话检测到就跳过；
WorkBuddy 还要用独立空 settings 隔离 hooks 配置。

## 3.10 待拍板 + 下一步

| # | 待定 | 鲸鲸倾向 |
| --- | --- | --- |
| 1 | DSH 接受「独立 Runner（OS 定时任务）替代钩子」吗，还是只保留手动复盘？ | 压缩这条走 compaction 插件，删会话那条放弃 |
| 2 | WorkBuddy 的 `codebuddy -p` 要不要真跑冒烟（耗额度，验登录态复用 + 递归隔离）？ | 要，否则方案停在「配置上成立」 |
| 3 | DSH headless 的 key 纳入配置体系吗（跟 embedding 一样放 `.env`，不硬编码）？ | 是 |
| 4 | 两个未挖到底的细节：`session/event` data 里区分事件类型的确切字段名；log-only 事件能否从外部补读历史 | 定案前补查 |

**架构影响**：Harness 抽象层目前只有 hooks 一种形态，DSH 这条线需要容纳第二种形态——
**cordis 插件事件监听**。这是接口层要加一类，不是改个适配器参数。

---

## 附录 A · 决策时间线

| 日期 | 事件 |
| --- | --- |
| 12-09 | weak_recall 反馈机制设计 + 实现；Harness 抽象层落地（三家） |
| 12-09 | 收口：删 Cursor、内置两家、用户自写 + fallback、配置声明路径加载 |
| 12-09 | 主人纠正「不要硬编码」→ `[harness]` 三键随包配置，registry 去具体类 import |
| 12-10 | 日志自动整理可行性调研：触发层可行，提炼层卡在无 LLM；三家钩子矩阵 |
| 12-10 | 主人定「用宿主自己的模型」；确认 DSH 内置压缩拦不住也不需要拦 → compaction 事件反转 |
| 12-11 | 确认监听方式：`ctx.on('session/event')` 监听 `compaction/*`；纠正插件名错误 |
| 12-11 | 主人定：所有讨论写成文档，暂不改代码 |

## 附录 B · 证据来源

- WorkBuddy Hooks 官方文档（UserPromptSubmit / SessionEnd / PreCompact 的 stdin/stdout 契约）
- DSH 桥接说明：`github.com/NPCONTEXT/Qlimen/blob/main/adapters/dsh/挂载说明.md`
- DSH compaction 官方文档：`deepseek-plugin.org/.../packages/compaction/compaction`
  （`compaction/*` 事件定义、log-only 语义、surface contract）
- `dsh-pamyat-storozha` npm 包说明（3.1.3，`ctx.on('session/event')` 实现证据）
- Cursor Hooks 官方文档（Agents Window / Terminal UI 两套，`beforeSubmitPrompt` 与 `UserPromptSubmit` 契约）
- 本机实测：`~/.workbuddy/settings.json`、`~/.dsh/profiles/desktop/cordis.patch.yml`、transcript 结构、CLI 帮助
