# 工作态与机械化复盘 · 设计稿（待评审）

> 状态：设计稿（待评审） · 日期：2026-12-02 · 作者：大肥鱼 🐋
>
> 一句话：把「工具开放」从**调用时闸门**改成**启动时选模式**（没注册就是没有）；
> 把复盘从「模型自觉走完 8 步模板」改成**机器状态机驱动、Agent 只负责产出成品记忆**。
>
> 本文只出方案，不动代码。正文只陈述**当前决策**；决策沿革见文末附录 A，未定项见 §6。

## 当前决策速览

| 主题 | 当前决策 |
| --- | --- |
| 工具开放 | 启动期按 `--mode` 过滤注册面；未开放的工具不进 `tools/list`，不是调用时拦截 |
| 三态 | `full` / `daily` / `review`；共享层 3 + 日常 8 + 复盘 14 + 仅全职 2 = 27 |
| 复盘架构 | 独立 Runner 持有状态机与唯一写库权限；batch + 每库 job；Agent 只产出 `03-memories.json` |
| 预处理 | Pi 5 + Qwen2.5-1.5B 专职摘要，可选可跳过；Pi 无库、无写权限 |
| 成品生成 | x86 侧 Harness + 接入的付费模型，优选 WorkBuddy Code CLI `-p` |
| 成本口径 | Pi 算时间（24.8 min/库），Harness 算额度（省 6.7k/库）；摘要器必须在 Pi |
| 库与检索 | 库在 x86；embedding 本地 bge-m3 1024 维；`memory_recall` 自动选模式 |
| 通信 | RAP：摘要链路 `api`（Pi Ollama HTTP），成品链路 `harness`（CLI）；统一信封 + 幂等键 |
| 触发 | Runner 自持调度（OS 定时任务 / daemon），不依赖 Harness 的定时任务与工作区 |

---

## 0. 为什么要改

### 0.0 核心目标与硬件基线（全篇的前提）

本方案用本地小模型（Qwen2.5-1.5B 级）在 ARM64 树莓派 5 上做日志摘要：**Pi 仅做预处理**；成品生成与记忆库在 x86 侧，由 **Harness + 接入的付费模型**承担（优选 WorkBuddy Code CLI，有免费额度）。

由此形成**双货币账本**，两段的稀缺资源不同，不能混为一谈：

- **Pi 侧 = 时间**：本地推理不按 token 付钱，稀缺的是 Pi 5 的 `tok/s`。
- **Harness 侧 = 付费额度**：成品模型按 token / 积分计费（免费额度有限），稀缺的是**喂给成品模型的输入量**。Pi 预处理省下的正是这一份。

**职责边界（全篇的分工基线）**

```
   x86 侧（有记忆库、有写权限、跑 Harness）
   ├─ Runner：批次调度 / 收集日志 / 脱敏 / 写 brief / 校验 / 录入 / 裁定 / 回收
   ├─ 记忆库：Z:\AI_Memory\libraries\ 或 x86 本地库（SQLite WAL 在 x86 上正常）
   └─ Harness = WorkBuddy Code CLI（优选）
        └─ codebuddy -p + --json-schema → 接入的付费模型 → 03-memories.json
        （有免费额度；--model 指定、--fallback-model 兜限流）
            ▲ 摘要回传          │ 脱敏后的日志原文下发
            │                   ▼
   Pi 5（无库、无写权限、只做预处理）
   └─ Ollama + Qwen2.5-1.5B：日志原文 → 摘要（01-summary.md），仅此一件事
```

- **Pi 的角色只有预处理**：读脱敏日志、出摘要。不收集库、不写库、不做成品、不裁定、不回收。它是「可随时下线的摘要服务」，宕机时 x86 侧按 `preprocess=auto` 跳过、走 raw brief，成品照常完成。
- **x86 侧承担其余全部**：这个划分带来两个好处——Pi 不读两遍原文（摘要只生成一次、成品在 x86）、Pi 不挂 NAS 库（SQLite WAL 只在 x86 上跑，网络文件系统问题不存在）。
- **成品链路**：Harness 的具体实现选 **WorkBuddy Code CLI 无头模式**（`codebuddy -p`），接入付费模型；CLI 退出 + Runner 校验 JSON 后写哨兵，比经典 Harness 更机械。命令拼装见 §3.3.3。
- **通信**：Pi 与 x86 之间是 RAP 的 `api` 通道（Ollama 的 OpenAI 兼容 HTTP 端点），摘要走 `messages.jsonl`；Pi 的 `num_ctx` 调到 4K–8K 装下日志切片。

**硬件与模型基线**（既有调研结论 + 2026-12-02 外部核查，两者一致）

| 项 | 结论 | 来源 |
| --- | --- | --- |
| 模型 | Qwen2.5-1.5B Q4（~1GB），中文友好；0.5B ~15 tok/s、1.5B 5–14 tok/s（多源集中 8–12）、3B 4–8 tok/s 已勉强 | 记忆 `l_cebf7aa339b5` + 社区实测 |
| 硬件 | Pi 5 **8GB**（4GB 紧），主动散热必需；够跑 1.5B，3B 需 swap 且慢；AI HAT+ 2 对 LLM 多数不如 CPU，**不买** | 同上 |
| 存储 | microSD 32GB 够（Pi OS 8G + 模型 1G + 库 20MB + venv/日志 500MB ≈ 10G）；NVMe HAT 的钱全省 | `l_619f138f2983` |
| 推理框架 | Ollama 支持 ARM64、OpenAI 兼容端点、JSON Schema 约束解码；需关 thinking、代码复核值保真；上下文默认 2K，需显式调到 4K–8K | `l_b2675494d4c6` + 官方 |
| **库的硬约束** | **SQLite WAL 不能跑网络文件系统**（SMB/CIFS/NFS）；Pi 无库，库在 x86 侧（本地盘或 NAS 均可按 x86 的挂载方式），Pi 完全不挂载 → 该约束对 Pi **不再构成障碍**；x86 侧仍遵守单写者 + 每库锁 | `l_cebf7aa339b5`（SQLite 官方） |
| Embedding | `HM_EMBED_BASE_URL` 现指向硅基流动（远程 API）→ 与「私有内容不外发」信条冲突；本地化需保持 bge-m3 1024 维（换 768 维要全库 reindex） | `l_619f138f2983` |
| 调度 | systemd timer（非 WorkBuddy automation）；大模型终审默认关闭、靠强校验候选直出 | `l_cebf7aa339b5` |
| **成品链路** | **WorkBuddy Code CLI**（`codebuddy` / `cbc`，npm `@tencent-ai/codebuddy-code`）无头模式 `-p`；`--output-format json --json-schema` 结构化输出、`--system-prompt-file` 加载 brief、`--model` / `--fallback-model` 选模型兜限流、`--max-turns` 限轮次、`--mcp-config` + `--strict-mcp-config` 隔离工具面。有免费额度，是优选 | 官方 CLI 参考（2026-12-02 核查） |

**成本口径：双货币——Pi 算时间，Harness 算额度**

以实测待复盘日志 9.3k token、Pi 5 上 1.5B 取保守 **8 tok/s** 算（多源 5–14）：

账本分两段：**Pi 只算摘要那一趟**，成品的推理时间不在 Pi 上：

| 方案（Pi 承担的部分） | Pi 推理量 | Pi 耗时/库 | 7 库合计 |
| --- | --- | --- | --- |
| **当前方案：Pi 只做摘要，成品在 x86 的 Harness/付费模型** | 读 9.3k + 出 2.6k | **~24.8 min** | ~174 min |
| 对照：Pi 完全不参与（raw brief 在 x86 跑） | 0 | **0** ✅ | 0 |

**付费侧账**

成品由 Harness + 付费模型（有免费额度）承担，**喂给成品模型的输入量是稀缺资源**。这笔账是正的，因为摘要器在 Pi 本地、不占付费额度：

| 成品侧输入（每库） | 摘要成本 | 成品模型读 | 成品模型出 | 占用付费额度 | 相对直喂 |
| --- | --- | --- | --- | --- | --- |
| 不预处理，raw brief 全文 | 0 | 9.3k | 0.6k | **~9.9k** | — |
| **Pi 预处理后读摘要** | Pi 24.8 min（不花钱） | 2.6k | 0.6k | **~3.2k** | **省 ~6.7k（68%）** ✅ |

- 7 库一批 ≈ **省 47k 付费 token/额度**；代价是 Pi 夜间 174 min 闲时，两者不冲突。
- 这正是 §0.4 表格第一行「本地小模型摘要 + 付费主模型读摘要 = 省 6–7k」的**理想组合落地**：摘要器（Pi）与主模型（Harness 付费）分处两端，天然不会「付钱读两遍」。
- ⚠️ 免费额度有限 ⇒ **回环轮数直接吃额度**。所以 `--max-turns 3` + Validator 前置严校验 + `--json-schema` 约束输出是硬要求，不是优化项（见 §6 #24/#25）。

结论：

1. **Pi 只做一趟摘要**：每库约 24.8 min；换来的是**下游 Harness 付费模型只读 2.6k 摘要、不读 9.3k 原文**（少装 72% = 省 6.7k 付费额度）。Pi 闲着也是闲着，这笔交换双重划算。
2. **预处理的价值**：① 让日志塞进 1.5B 的 4K–8K 窗口（9.3k 原文超窗口，2.6k 摘要塞得下）；② **减少 Harness 付费模型的输入额度**（主收益）；③ 若 Pi 不可用，`preprocess=auto` 跳过、走 raw brief，x86 仍能跑（只是多花额度、上下文压力大些）。§0.4 的精准度要求（压缩比、回查率）依然成立——**回查一次就把省下的额度吃回去**，所以「精准」在付费口径下尤其重要。
3. **一库一会话 × 7 库 ≈ 174 min 的摘要** 在 Pi 上是**后台任务**， systemd timer 夜里逐库跑、不并发；成品生成在 x86 并行与否取决于那边的机器，不受 Pi 算力约束。
4. **库留在 x86，不在 Pi**：`--libraries` 指向 x86 侧可见的库（本地盘或 NAS），Pi 只收发文本摘要、不碰库路径。单写者 + 每库锁（§3.1）在 x86 侧继续生效；Pi 与 x86 之间不存在库共享，只有文本通信。

> **一句话**：Pi 是**专职的廉价摘要器**，夜里把脱敏日志压成摘要；x86 上的 **WorkBuddy Code CLI** 把摘要交给接入的付费模型拆成品。Pi 侧算时间、Harness 侧算额度，**预处理同时省下两者**——这个分工让两头都成立。§0.3 / §0.4 的付费账在本项目里真实生效（但摘要器必须在 Pi，不能在付费侧）。

### 0.1 现状盘点（有代码依据）

| 现状 | 证据 | 带来的问题 |
| --- | --- | --- |
| 工具面**全量注册**，`@tool` 统一套 `_refusal` 守卫 | `mcp_server.py:286-305`；2026-11-24 特意废除了「拒绝态裁剪工具面」 | 宿主对运行中增删工具支持不一致，裁剪走不通；但反过来也意味着模型总能看到全部工具 |
| `memory_search` 靠 `gate.py` **调用时拒绝**（`REVIEW_REQUIRED`） | `gate.py:298-334`、`mcp_server.py:591` | 仍是「先让模型撞墙，再指望它自觉改路」；白天调用白白消耗一轮工具往返 |
| 复盘由**当前会话模型**按模板走 8 步 | `SKILL.md`「复盘」节、`references/consolidate-task.md` | `consolidate_apply` / `memory_judge` / 日志回收漏做，机器没有任何察觉与兜底 |
| 复盘与**工作区绑定**强耦合 | `bindings.resolve_session()` 走 cwd / token / `HM_WORKSPACE` | 复盘 Agent 与项目库、项目源码在同一上下文里，不符合最小权限 |
| 好消息：`consolidate_apply` 本身已经是**整批校验 + 单事务原子写 + 失败回滚** | `store.py:2426-2640` | 录入这一环不需要重做，只需给它加「机器触发」和「幂等键」 |

### 0.2 两个需求对应两个改动

1. **需求 1（三态）** → 改「工具什么时候出现在 `tools/list` 里」。
2. **需求 2（机械化复盘）** → 新增一个独立 Runner，把复盘变成文件驱动的状态机；AI 降级为「解析日志→成品记忆」的生产者。
3. **多库与通信** → Runner 一次处理**多个库**（batch/job 两级），并用独立 **RAP 协议**解决「非经典 Harness 下的 AI 通信」。

三者共用一条原则：**机器能判定的事，不让模型判定；模型只做机器做不了的提炼。**

### 0.3 成本账：这套改动到底省多少 token（2026-12-01 实测）

> 用 `ast` 解析 `mcp_server.py` 的真实装饰器 + 库内真实日志长度，不拍脑袋。
> token 换算按「中文为主，约 2.5 字符/token」的保守估计；实际值随 tokenizer 浮动，量级结论不变。

**① 三态裁剪工具面 = 每会话省约 1.6k token（日常）/ 0.9k（复盘）**

| 模式 | 工具数 | `tools/list` JSON 字符 | token≈ | 相对全量省 |
| --- | ---: | ---: | ---: | ---: |
| 全量（现状 29 个） | 29 | 6033 | 2413 | — |
| `daily` | 11 | 1998 | 799 | **≈1614** |
| `review` | 17 | 3676 | 1470 | ≈943 |
| `full`（去掉 deep_recall） | 28 | 5782 | 2313 | ≈100 |

注意这个数只在**每次会话开场**省一次，且 daily 省得比 review 多（因为 review 那 14 个专用工具加起来本身就占 1678 字符）。它是稳定收益，但在一次长会话里占比会被对话历史稀释。

**② 真正的 token 大头在日志原文，不在工具面**

库内实测：待复盘日志 **45 条 / 23218 字符 ≈ 9.3k token**（7 个库，humanitymemory 独占 9235 字符）。
一次复盘把它喂给 AI 是 9.3k 输入；工具面那 1.6k 只是零头。所以**省 token 的主战场是「喂什么、喂多少」**，即：

- `recall` 只回 lines 而非全字段——现有实现已经在做（`mcp_server.py:662` 的描述明确写了「只回 lines（省 token）」）。
- 预处理摘要能把长日志压短，但**代价是多一次模型调用**；`auto` 档下这一步可跳过，所以它是「有机会才省」，不是保底收益。
- raw 模式（跳过预处理）下 brief 打包全文 → 输入 token 最大；`api` / `stdio` 通道因为 AI 零工具调用，必须走 full brief，同样吃满这份成本。

**③ 机械化复盘本身不省 token，它买的是「不漏做」**

Runner、哨兵、batch/job、RAP 信封、Validator、多库汇总——这些全是**程序侧开销，不消耗模型 token**，也不会让模型少看一个字。它们解决的是另一类损失：

- 现状复盘靠模型自觉走 8 步，`consolidate_apply` / `memory_judge` / 日志回收漏做 → 漏一次就要下次重Feed整批日志，**重复的 9.3k 才是真浪费**。
- 错误回环把「人肉发现成品不合规再重来」变成「机器当场打回」，省的是**往返轮次**（每轮都要重发 brief + 历史），不是单次 token 单价。

**④ 多库批次是「省调用、不省 token」，一库一会话可能略增**

- 批次共享一次调度、一次汇总，省的是启动/收尾的固定成本；但设计选的是**一库一会话**（见 §6 #15），7 个库 = 7 次会话 = 7 份 system prompt + 工具面。
- 若改成跨库单会话能省固定开销，但会把 A 库日志喂进 B 库上下文、失败粒度变粗、成品易写错库。当前取舍是**正确性优先于这点 token**。

**一句话结论**：指望这套设计大幅省 token 会失望——确定收益是**每会话约 1.6k（日常）/ 0.9k（复盘）的工具面常驻开销**，加上「不漏复盘 → 不重复喂 9.3k 日志」和「错误早打回 → 少几轮往返」的间接收益。它的主场是可靠性与解耦，不是省钱；真正的 token 大头（日志原文 9.3k）要靠摘要/裁剪/脱敏去压，而那部分被设计成可选（#4/#5/#12）。

### 0.4 预处理的账：要省付费 token，它必须是「精准压缩」而非「额外一轮」

> ⚠️ **口径提示**：成品走 **Harness + 付费模型**，本节的付费账成立——前提是摘要器在 Pi 本地（§0.0 双货币）。
> 若把摘要器换成付费模型，本节表格第二行「反亏 ~4k」立刻成立，必须自动降 `off`。

**预处理自己也要调模型，若它也叫付费模型，那它本身就是新增开销**。这成立，但要分情况，不能一刀切。

设一次复盘喂给付费主模型的原始日志 = **9.3k token**（§0.3 实测）。预处理是否净省，取决于三件事：

**① 摘要器用什么模型，决定这笔账的正负**

| 摘要器 | 摘要自身成本 | 主模型读摘要 | 合计付费 | 相对直接喂 9.3k |
| --- | --- | --- | --- | --- |
| 本地小模型（Pi 5 / 1.5B，既有方案） | 0 付费（电+时间） | ~2–3k | **~2–3k** | **省 6–7k** ✅ |
| 便宜在线模型 | 极少 | ~2–3k | ~3k | 省 ~6k ✅ |
| **和主模型同级的付费模型** | 读 9.3k + 出 2k | ~2–3k | **~13k** | **反亏 ~4k** ❌ |

结论一：**只有摘要器比主模型便宜一个数量级，预处理才是净省**。用同级付费模型做摘要 = 把日志付钱读两遍（一遍摘要、一遍成品），纯亏。所以预处理必须限定为本地 / 廉价档，`[review].summarizer` 要区分这两个角色，不能让用户配成同一个。

**② 「精准」的量化定义：压缩比 × 回查率**

预处理省的不是那一次调用的钱，是**主模型上下文里少装的原文**。所以精准 = 摘要保住了所有会影响拆条目的信息，让 AI **不回查原文**。回查把原文重新装回上下文，省下的就被吃回去：

| 场景 | 摘要 | 回查原文 | 主模型总输入 | 结论 |
| --- | --- | --- | --- | --- |
| 精准摘要，零回查 | 2.5k | 0 | 2.5k | 省 6.8k ✅ |
| 一般摘要，回查 30% | 2.5k | 2.8k | 5.3k | 省 4k ✅ |
| 漏关键信息，回查 80% | 2.5k | 7.4k | 9.9k | **反亏 0.6k** ❌ |

结论二：**精准度要可测**，不能只靠「摘要写得像样」。落地指标（写进 `manifest.json` 与 `05-result.json`）：

- `compression_ratio` = 摘要字符 / 原文字符（目标 0.2–0.35）
- `review_log_calls` = AI 回查 `review_get_log` 的次数（**这是精准度的真实代理指标**）
- `fallback_to_full` = 是否退回 raw 全文（api/stdio 通道恒为 true，见 §3.3.3）
- 验收阈值：回查原文占比 > 50% → 记 `SUMMARY_LOW_FIDELITY`，下轮自动提高摘要预算（多给摘要器 token / 降低压缩比）

**③ 因此预处理不能是「可选装饰」，要有成本档位**

原设计 `preprocess=auto/on/off` 只管「做不做」，没管「值不值」。补一层成本判据：

- `auto` 的判据从「模型可不可用」升级为「**摘要器是否廉价档 且 可用**」；若只配了同级付费模型且无本地后端 → **默认降级为 `off` 并记 `PREPROCESS_COST_SKIP`**，宁可主模型读原文，也不做净亏的摘要。
- `on` 仍强制执行，但成本判据不满足时发 `COST_WARNING`（不是硬拦，可显式接受）。
- `off` 或跳过 → brief 标 `source: raw`，`05-result.json` 记 `summary_saved_tokens: 0`，让账在回执里可见。
- 省下的 token 要**实测记账**：`estimated_saved = original_tokens - (summary_tokens + 回查token)`，写进 `05-result.json`。负值就是预处理亏了，下次自动调档。

**与 RAP 通道的耦合**：`api` / `stdio` 通道下 AI 零工具调用、无法回查，brief 必须是 `full` 全文 → 预处理在这两条通道下不产生 token 收益。`harness` 采用 **WorkBuddy CLI 无头模式**，可挂只读工具、因而保留回查能力，是最优组合。配置校验按实际实现判断：

| 通道 | 预处理 token 收益 | 原因 |
| --- | --- | --- |
| `harness` = **CLI + 只读 review 工具**（优选） | ✅ **完整**（可回查） | brief 用摘要省 6.7k；需要时用 `review_get_log` 回查，`--mcp-config --strict-mcp-config` 只放三个只读工具 |
| `harness` = CLI + `--tools ""`（零工具） | ⚠️ 部分（省 6.7k 但无兜底） | brief 仍可用摘要，但摘要漏信息无法补救 → 必须靠高摘要质量 + Validator |
| `api` / `stdio` | ❌ 按现有决策无 | 无回查能力，brief 必须 full，摘要等于白做（见 §6 #26） |

> CLI 无头模式下的「回查」是**模型在 Agent loop 里自主调只读工具**，不是经典 Harness 会话，但仍归 `harness` 通道——回查本身不写库，权限边界不变。

**一句话**：**要省付费 token，预处理必须是「廉价的精准压缩」，不是「多调一次模型」**。三个必要条件缺一不可：摘要器廉价档（Pi 满足）、回查率低（精准可测）、通道支持回查（CLI 优选满足）。少任何一个，预处理就是净增开销，此时宁可跳过、让主模型直接读原文。

---

## 1. 术语

| 词 | 指什么 |
| --- | --- |
| **模式（mode）** | MCP 进程启动时的静态选择：`full` / `daily` / `review`。决定注册哪些工具。 |
| **Runner** | 新增的独立进程 `hm-review`，复盘状态机的唯一持有者，也是**唯一有目标库写权限**的组件。 |
| **批次（batch）** | 一次 `hm-review run` = 一个批次，含**多个库**、每库一个 job。批次有统一 `batch_id` 与汇总回执。 |
| **Job** | 批次内单个库的复盘单元（`job_id = batch_id + library_label`）。状态机按 job 独立跑，失败隔离。 |
| **Harness** | **只负责跑一次 Agent 会话**的可替换执行器。接收 brief 路径与错误文件，在 Agent 结束时写 `.agent_done`。**不负责定时、不负责工作区/库定位**。它是 RAP 的一种通道实现，具体形态为 **WorkBuddy Code CLI 无头模式**（`codebuddy -p`），承载付费模型成品生成，是成品链路的优选。 |
| **Agent** | 在隔离的复盘会话里读 brief、按需查日志原文、产出成品记忆。**不直接写记忆库**。 |
| **RAP** | Review Agent Protocol，Runner ↔ AI 的通信协议。定义通道、信封、完工、超时与审计；与具体执行器解耦。 |
| **预处理（preprocess）** | 需求 2.2 的日志摘要步骤，**可选**：有机会就做（本地/在线模型皆可），没机会就跳过，由 Agent 直接读原始日志。 |
| **调度器** | Runner 自己的触发机制（OS 定时任务 / 内置循环），**不借用 Harness 的定时任务能力**。 |
| **复盘会话目录** | 一个**批次**的制品存放处，位于 `~/.humanity-memory/review/` 下，**不在任何项目目录内**；批次内按 `library_label` 分 job 子目录。 |

---

## 2. 需求 1：三态工作模式

### 2.1 「开放」的硬定义

**开放 = 该工具出现在 `tools/list` 响应里；未开放 = 这个进程里根本没有注册这个工具。**

不是调用时返回 `REVIEW_REQUIRED`，也不是描述里写「请勿使用」。模型看不到，就不存在「忍不住调一下」。

由此推出一条硬约束：**模式必须在进程启动前确定**。运行中动态 `add_tool` / `remove_tool` 已被 2026-11-24 证明在各宿主表现不一致，不再采用。

### 2.2 三态定义

| 模式 | 中文 | 注册范围 |
| --- | --- | --- |
| `full` | 全职 | 全部工具（27 个），含仅全职的高危/结构类 |
| `daily` | 日常 | 共享层 + 日常专属；**复盘专用工具一律不注册** |
| `review` | 复盘 | 共享层 + 复盘专属；**日常专属工具一律不注册**；**绑定/切库工具也不注册** |

**共享层存在的理由**：只留 `rules_get`、`memory_stats`、`log_list` 三个——日常查当天、复盘查原文都要用，且复盘得能确认自己连的是哪个库。
**5 个 `memory_bind_*` 从复盘移出**：复盘是「对已知库做事」，不是「现场找库」；给了自救通道就等于允许复盘在库不存在时现绑一个，违背最小权限。
`memory_use_workspace` 同样从复盘移出——它是切库工具，与「库由 Runner 在批次里显式给定」冲突；日常保留作自救（见 §6 #10）。

**复盘库不存在时直接退出**：`mode=review` 启动时若 `session.ok == false`（无令牌 / 库缺失 / 校验失败），不进 stdio 服务循环，stderr 打印库路径与原因后以退出码 3 结束；**不注册空工具面让 Agent 自救**。多库批次下，Runner 在 BOOT 阶段先校验批次内**全部**库，任一库不存在/不可写 → **整批退出码 3**（fail-fast，避免部分库静默漏复盘）；库清单来源只认 Runner 的显式参数，见 §3.1。

### 2.3 工具清单矩阵

| 工具 | 日常 | 复盘 | 全职 | 归属理由 |
| --- | :-: | :-: | :-: | --- |
| `rules_get` | ✅ | ✅ | ✅ | 共享：读信条 |
| `memory_stats` | ✅ | ✅ | ✅ | 共享：确认工作区 / 库健康 |
| `log_list` | ✅ | ✅ | ✅ | 共享：日常看当天、复盘查原文 |
| `memory_bind_status` / `_new` / `_adopt` / `_existing` / `_decline` | ✅ | **—** | ✅ | 复盘不开放，库不存在直接退出 |
| `memory_use_workspace` | ✅ | **—** | ✅ | 切库工具不进复盘 |
| `log_append` | ✅ | — | ✅ | 日常主力；复盘阶段不再新增日志 |
| `memory_recall` | ✅ | — | ✅ | **唯一的检索入口**，自动选常规 / 遗忘层 |
| `memory_deep_recall` | — | — | — | **合并进 `memory_recall`，从工具面移除** |
| `memory_search` | — | ✅ | ✅ | 复盘专用：不改访问强度 |
| `consolidate_preview` / `consolidate_apply` | — | ✅ | ✅ | 手动复盘取料 / 提交 |
| `memory_write` | — | ✅ | ✅ | 成品记忆写入；白天先写日志，不提前写经验 |
| `memory_verify` / `memory_invalidate` | — | ✅ | ✅ | 证据与失效链，复盘期处理 |
| `memory_judge` | — | ✅（待下线） | ✅（待下线） | 程序内部裁定，**不再要求模型调用** |
| `memory_compress_preview` / `memory_compress_apply` | — | ✅ | ✅ | 压缩队列 |
| `memory_archive` / `memory_unarchive` | — | ✅ | ✅ | 归档管理 |
| `memory_purge_candidates` | — | ✅ | ✅ | 只看候选，不删 |
| `memory_maintenance` | — | ✅ | ✅ | 补向量，复盘期维护 |
| `memory_list` | — | ✅ | ✅ | 盘点用；日常禁用以免绕过 recall 涨活跃度 |
| `memory_purge` | — | — | ✅ | 物理删除，仅全职 |
| `rules_append` | — | — | ✅ | 信条是硬约束，写入需显式切全职 |

> 合计：共享 3 + 日常 8（含 5 个 bind + use_workspace）+ 复盘 14 + 仅全职 2 = 27。
> 比原注册数 29 少 2：`memory_deep_recall` 被合并进 `memory_recall`，`memory_promote` 已彻底删除；
> 5 个 bind 与 use_workspace 从「共享」挪到「日常」，只是在日常与全职可见，复盘不可见。

**合并语义**：`memory_recall(context)` 保持单一入口，内部自动选模式——
先按常规视野召回；若最高相似度低于 `deep_recall_floor`（现有 `store.py:1879` 的「什么也没捞到」判据），自动翻 0 级遗忘层再捞一次，命中带「已遗忘」标记并累计 `revive_hits`。
**不暴露 `deep` / `mode` 开关给模型**——选哪种搜索是程序的事，不是 AI 的自觉。`store.deep_recall()` 保留为内部函数，供 `recall()` 调用；只下线 MCP 工具注册，不删底层能力。
`SKILL.md` 与 `references/recall-guide.md` 里「临时需要翻遗忘层用 memory_deep_recall」的指引同步删掉。

### 2.4 落地方式

**启动参数与环境变量**：`--mode=full|daily|review`，等价 `HM_MODE`；优先级 CLI > env > 默认。
`mcp_server._parse_args()` 沿用「忽略未知参数」的现有策略，`cli.cmd_serve()` 把参数透传给 `mcp_server.main()` 即可，不需要 argparse 改造。

**注册器改造**（示意，非最终代码）：

```python
COMMON    = {"rules_get", "memory_stats", "log_list"}          # 共享层 3 个
DAILY     = {"log_append", "memory_recall", "memory_use_workspace",
             "memory_bind_status", "memory_bind_new", "memory_bind_adopt",
             "memory_bind_existing", "memory_bind_decline"}     # 8 个，含全部自救通道
REVIEW    = { /* 14 个复盘专用，见 §2.3；不含 bind / use_workspace */ }
FULL_ONLY = {"memory_purge", "rules_append"}

ALLOWED = {
    "daily":  COMMON | DAILY,
    "review": COMMON | REVIEW,
    "full":   COMMON | DAILY | REVIEW | FULL_ONLY,
}

def tool(**kwargs):
    name = kwargs["name"]
    def deco(fn):
        if name not in ALLOWED[mode]:
            return fn          # 关键：仍返回原函数，内部调用可用，只是不 add_tool
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            refusal = _refusal()
            return refusal if refusal is not None else fn(*a, **kw)
        app.add_tool(wrapper, **kwargs)
        return wrapper
    return deco
```

**客户端配置**：三个条目各自独立启动，互不干扰。

```json
{
  "mcpServers": {
    "hm-daily":  { "command": "<exe>", "args": ["serve", "--mode=daily"],  "env": {} },
    "hm-review": { "command": "<exe>", "args": ["serve", "--mode=review"], "env": {} },
    "hm-full":   { "command": "<exe>", "args": ["serve", "--mode=full"],   "env": {} }
  }
}
```

⚠️ **静态配置的坑**：三个条目同时写进 `mcp.json`，三个 server 都会挂载，等于没分模式。
推荐主配置**只放 `hm-daily`**；`hm-review` / `hm-full` 作为另一份配置片段，用客户端的连接器开关按需启停，或由 Runner/Harness 临时拉起。这一条必须在接入文档里写死。

### 2.5 与现有 `gate.py` 的关系

- **显式指定 mode 时，gate 不再参与放行判断**——模式本身就是授权。`daily` 模式下 `memory_search` 不存在，自然不会触发 `REVIEW_REQUIRED`；`review` 模式下它本就该可用，不该再被时间窗挡一次。
- **未指定 mode 的旧启动**保持现状（全量注册 + gate 时间窗 / 通行证），避免升级即破。
- `review begin` 的语义调整：从「调用时通行证」改成「给**新起的进程**签发一张限时 review 凭证」。具体规则：新进程启动时若未显式指定 `--mode`，检测到有效 `review.flag` 就按 `review` 起；显式 `--mode` 优先。已运行的进程不因凭证出现而动态改工具面（延续 11-24 的结论）。凭证到期后新起的进程回到 `daily`。
- `startup.json` 增加 `mode` / `mode_source` 字段；`diagnostics/review.log` 记一条 `mode_start`，事后能查「这个动作发生在哪个模式」。

**`memory_judge` 退出模型工具面**
现在复盘已完全程序主导，AI 只负责把给到的日志解析、拆分成经验 / 经历；升降等级本来就是 `lifecycle` 的纯计算（`gate.py` 注释与 `SKILL.md` 都写明「模型不判断该升到几级、不算分值」），继续让模型调 `memory_judge` 只是多一次它不该做的决策。

- **本版**：工具矩阵标注「待下线」，保留注册以避免旧定时任务破；Runner 的 JUDGE 步骤直接调内部函数，**不经过 MCP、不需要 Agent 调用**。
- **下一版**：从 `full` / `review` 工具面移除 `memory_judge` 注册，只留 `humanity-memory lifecycle judge` CLI 与 Runner 内部调用；旧模板 `consolidate-task.md` 第 7 步同步删掉。
- 配套的 SKILL 表述从「你只做三件事：写条目、给初值、报证据」收紧为「你只做两件事：解析日志、拆分条目」。

---

## 3. 需求 2：机械化复盘流水线

### 3.1 组件与权限边界

| 组件 | 谁触发 | 做什么 | 能写目标库吗 |
| --- | --- | --- | --- |
| Scheduler | **Runner 自己**（OS 定时任务 / 内置循环） | 决定「什么时候跑复盘」，与 Harness 无关 | ❌ |
| BatchPlanner | Runner | 解析**库清单**、建 batch、为每库建 job、BOOT 时校验全部库 | ❌ |
| Collector | Runner | 逐个 job 打开其库，收集当天待复盘日志 | ❌ 只读 |
| Preprocessor | Runner 调用，**可跳过**；**执行体在 Pi**（Ollama 1.5B） | 把脱敏日志送 Pi 摘要；Pi 离线/超时就走原始日志兜底 | ❌（Pi 侧无库，见 §0.0） |
| BriefBuilder | Runner | 确定性汇总成 brief（不调模型），**每 job 一份** | ❌ |
| 成品 AI 通道（RAP） | Runner 拉起 | 优选 **WorkBuddy CLI `-p` + 付费模型**把 brief 变成品；`api` / `stdio` 兜底；与 Pi 无关 | ❌ |
| Validator | Runner | 校验成品记忆的结构与业务约束，按 job 隔离 | ❌ |
| Ingester | Runner | **逐库** `consolidate_apply(..., purge=false)` 录入 | ✅ 唯一 |
| Judge / Finalizer | Runner | 内部 lifecycle 裁定（**不经 MCP 工具**）+ 日志物理回收，**逐库** | ✅ 唯一 |

**一句话权限模型**：Agent 只碰复盘会话目录里的文件；目标库只有 Runner 能写。

**库来源**：Runner 只认**显式库清单**——`--libraries <标签1>,<标签2>,...`（或 `--libraries-file` / registry 的 `--group`），
可重复 `--library` 追加；**禁止**走 `bindings.resolve_session()` / cwd / `HM_WORKSPACE` / 项目 token，也**不使用 Harness 的「当前工作区」**。
多库下特别注意：同一个库被多个工作区 `bind existing` 指向时（既有事实），批次里必须**按库路径去重**，一个库只跑一个 job，
否则两个工作区各写一次同一份日志 = 双写。库清单解析完先归一化成绝对路径再比，标签只是友好名。

> **与既有「每库一锁」的衔接**：库已迁到 `Z:\AI_Memory/libraries/` 且存在多工作区共库；`locks.py` 的库级锁作用域正是 `library_path`。
> 批次里每个 job 写入前按库拿锁，抢不到就跳过该库并记事件（让位≠丢弃，由既有 `write-queue/` 补齐）；**不能因为批次并行而 bypass 锁**。

#### 3.1.1 批次与 job 的关系

```
hm-review run --libraries island,civil_rev,majotavern --day 2026-12-01
  └─ batch_id = 20261201-<随机>
       ├─ job(island)       ─┐
       ├─ job(civil_rev)    ─┼─ 每 job 独立跑 BOOT→…→DONE，失败互不影响
       └─ job(majotavern)   ─┘
            └─ 汇总 → batch-result.json（部分失败标 PARTIAL，不静默当成功）
```

- **为什么一次处理多库**：现有记忆体系是「一库一工作区（或一组工作区共库）」，日常日志散落在多个库；若一次只复盘一个库，跨库的一次调度就跑 N 遍，且无法给出「今天整体复盘了什么」的汇总。批次把调度成本摊薄，汇总只出一份。
- **job 间严格隔离**：每个 job 只导出自己库的日志、只喂给 AI 自己那份 brief、只写回自己库。AI 拿不到别库的日志，避免串库。
- **fail-fast 与 fail-soft 分开**：BOOT 阶段库清单校验失败（库不存在 / 路径不可写）→ **整批退出码 3**；运行期单 job 失败（校验超限 / 模型故障）→ 只标该 job `NEEDS_HUMAN`，其余 job 继续，批次结果 `PARTIAL`。

### 3.2 复盘会话目录与制品

```
~/.humanity-memory/review/<YYYYMMDD>-<batch-id>/
├── batch-manifest.json  # batch_id / day / libraries[] / job_states / 汇总
├── batch-result.json    # 批次回执：每 job 一行 + 总计 + PARTIAL/DONE
├── events.jsonl         # 批次级审计（状态迁移：谁、何时、从哪态到哪态）
└── jobs/
    └── <library-label>/           # 每库一个 job 子目录，彼此独立
        ├── manifest.json    # job_id / batch_id / library_label / library_path / day / state / attempts / preprocess 状态 / 各制品 hash
        ├── 00-logs.json     # 2.1 收集到的原始日志（带 id，供 2.3 查原文）
        ├── 01-summary.md    # 2.2 预处理产出——【可选】，没做就不存在
        ├── 02-brief.md      # 2.3 汇总后交给 AI 通道的文档（必存在，含 source 标记）
        ├── 03-memories.json # 2.4 AI 的成品记忆（原子落盘）
        ├── .agent_done      # 通道在 AI 结束时写的哨兵（2.4 的触发信号，RAP §3.3.3）
        ├── 04-errors.json   # 2.5 校验失败时 Runner 回投的错误
        ├── 05-result.json   # 2.6 单 job 回执
        └── messages.jsonl   # RAP 通信审计（每次 send/recv 一条）
```

所有文件**先写 `.tmp` 再 `os.replace` 原子改名**；Runner 只认「文件存在 + hash 连续两次稳定 + 哨兵存在」三条件，避免读到半截 JSON。
`library_path`（真实库绝对路径）**只写进 job 的 `manifest.json`，绝不放进 brief 或任何递给 AI 的内容**。

### 3.3 状态机（需求 2.1~2.6 逐项映射）

```
  ┌────────┐
  │ BOOT   │  批次级：显式 --libraries，归一化去重，建 batch 目录；
  │(batch) │  校验全部库（不存在/不可写 → 整批退出码 3）；不读项目 token
  └───┬────┘
      ▼  为每个库建一个 job，下面每个 job 独立跑（失败隔离）
  ┌────────┐ 2.1  Collector 打开该 job 的库，取 pending 日志 → 00-logs.json
  │COLLECT │      ⚠️ 不走工作区绑定；Agent 上下文里没有项目路径
  └───┬────┘
      ▼
  ┌────────┐ 2.2  预处理【可选】：有机会才调模型摘要 → 01-summary.md
  │PREPROC │      没模型 / 超时 / 显式 off → 直接跳过，不阻塞复盘
  └───┬────┘      （可提前异步产出并按 logs_hash 复用）
      ▼
  ┌────────┐ 2.3  BriefBuilder 确定性汇总（不调模型）→ 02-brief.md
  │ BRIEF  │      有 01-summary 就用，没有就把 00-logs 原文打包进 brief
  └───┬────┘      标记 source=preprocessed | raw，供 Harness/Agent 知晓

      ▼
  ┌────────┐ 2.4  Agent 读 brief，按需调 review_get_log(log_id) 查导出的原文
  │AWAIT   │      Agent 产出 03-memories.json；Harness 写 .agent_done
  │AGENT   │      ★ 录入触发 = 检测到哨兵 + 制品稳定，不是 Agent 调了某个工具
  └───┬────┘
      ▼
  ┌────────┐ 2.5  结构与业务校验；失败 → 写 04-errors.json → Harness 带错误重跑 Agent
  │VALIDATE│      最多 N 轮（建议 3），超限升级人工，不静默放弃
  └───┬────┘
      │ valid
      ▼
  ┌────────┐ 2.4' Ingester 用 consolidate_apply(purge=false) 整批录入（单事务）
  │ INGEST │      job_id 写进 digests.meta 做幂等键；重跑不双写
  └───┬────┘
      ▼
  ┌────────┐ 2.6  Runner 自动调 lifecycle 裁定（不经过 MCP 工具）
  │ JUDGE  │      纯机器、无到期不写；不依赖 Agent，也不要求模型调 memory_judge
  └───┬────┘
      ▼
  ┌────────┐ 2.6  Runner 自动调 consolidate_finalize(digest_id, purge=true)
  │RECYCLE │      物理清空原始日志；只有 INGEST 成功才走到这里
  └───┬────┘
      ▼
  ┌────────┐      05-result.json（job 级）+ events.jsonl 收尾
  │  DONE  │
  └───┬────┘
      ▼  全部 job 结束后汇总
  ┌────────┐      batch-result.json：全 DONE → DONE；部分失败 → PARTIAL
  │ BATCH  │      批次级收尾，与各 job 的锁归还
  │ FINAL  │
  └────────┘
```

| 步骤 | 触发方式 | 执行者 | 是否需要 Agent 调用工具 |
| --- | --- | --- | --- |
| 批次 BOOT | Runner 自建调度 / 显式启动 | BatchPlanner | 否 |
| 2.1 收集 | 每个 job 建好自动 | Collector | 否 |
| 2.2 预处理 | 上一步完成自动；**可跳过** | Preprocessor | 否 |
| 2.3 汇总交付 | 上一步完成自动 | BriefBuilder → AI 通道（RAP） | 否 |
| 2.4 产出成品 | AI 通道拉起 AI | Agent | **是**（但只写文件，不触发录入） |
| 2.4 开始录入 | 检测 `.agent_done` + 制品稳定 | Runner | **否** |
| 2.5 错误回环 | Validator 失败自动 | Runner → RAP → AI | 否（回投由 Runner 写文件） |
| 2.6 裁定 + 回收 | 录入成功自动 | Judge / Finalizer | **否** |
| 批次收尾 | 全部 job 结束自动 | Runner | 否 |

#### 3.3.1 预处理可选

「有机会才做」是常态：本地模型可能没起、在线 key 可能失效、夜里窗口可能不够。预处理**绝不是复盘的前置关卡**。

配置 `[review].preprocess = auto | on | off`（默认 `auto`）：

| 取值 | 行为 |
| --- | --- |
| `auto` | 适配器可用且调用成功 → 写 `01-summary.md`；不可用 / 超时 / 报错 → **跳过并在 `events.jsonl` 记 `PREPROCESS_SKIPPED` + 原因**，复盘继续 |
| `on` | 必须成功；失败则本次复盘停在 BRIEF 之前，日志不动、不录入、不回收，报明确错误 |
| `off` | 从不调模型，直接按原样打包日志 |

- **可提前做、可复用**：`hm-review preprocess --library <...> --day <...>` 可独立跑；产出按 `logs_hash` 登记进 `manifest.json`。Runner 在 BRIEF 前校验 hash 一致才复用，日志变了就作废重做或跳过。
- **跳过不等于降级职责**：Agent 依然只做「解析日志 + 拆分条目」。raw 模式下它拿到的材料更多，拆分工作原样不变。
- **brief 必须存在**：`02-brief.md` 无论哪条路径都会生成，并写明 `source: "preprocessed" | "raw"`，让 Agent 知道自己拿到的是摘要还是原文。
- 超时 / token 上限 / 单次重试上限都在 Preprocessor 内部处理；`auto` 下最多重试 1 次，不把模型故障变成复盘故障。

#### 3.3.2 调度与工作区不依赖 Harness

程序主导的另一面：**Runner 不能假设宿主有定时任务，也不能借用宿主的「当前工作区」**。

- **调度自持**：二选一，写进配置——① `hm-review daemon` 内置循环按 `--schedule` 触发；② OS 定时任务（x86 上 Windows 任务计划 / cron / systemd timer）直接调 `hm-review run --libraries <...> --day <...>`（多库清单 + 库在 x86；**Pi 无 Runner、无调度**，只被动响应摘要请求）。两者都不经过 Harness 的 automation。
- **状态自持**：`manifest.json` + `events.jsonl` + 锁文件是唯一进度来源；进程被杀后重启从上次状态续跑，不依赖 Harness 记的任务历史。
- **库定位自持**：只认显式库清单（`--libraries` / `--libraries-file` / `--group`）。Harness 的 cwd、token、`HM_WORKSPACE`、「当前工作区」概念一律不参与，也不传给 Agent。

#### 3.3.3 AI 通信协议 RAP

需求补了一句「不是经典 Harness 使用，AI 通信也需要进行设计」。核心问题：Runner 是程序主导的调度者，**不能假设有一个能拉起会话、传工作区、写哨兵的经典 Harness**。所以把「Runner ↔ AI」抽象成独立协议层，Harness 降级为其中一种通道实现。

**通道（transport）：可插拔，统一信封**

| 通道 | 适用场景 | 拉起 / 送达 | 完工信号来源 |
| --- | --- | --- | --- |
| `harness` | **优选：WorkBuddy Code CLI 无头模式**；经典 Harness / CI job 仍是变体 | Runner 起 `codebuddy -p` 子进程，brief 经 `--system-prompt-file` 加载 | CLI 同步退出 → Runner 校验 stdout JSON、原子落盘后代写 `.agent_done` / `.agent_failed` |
| `api` | 无 Harness，直连模型（**Pi 的 Ollama** / 在线端点） | Runner 按 OpenAI 兼容协议 POST，brief 作 prompt，JSON Schema 约束输出 | **Runner 自己**原子落盘 `03-memories.json` 后代写 `.agent_done`（见下） |
| `stdio` | 本地模型 CLI 兜底 | Runner 启子进程、brief 走 stdin、成品走 stdout | 同上，Runner 代写 |

**成品链路的命令拼装（CLI 优选，可复现）**

Runner 在每个 job 目录内起同步子进程（cwd = job 目录），参数固定，不依赖任何交互式 Harness 能力：

```bash
codebuddy -p "按 brief 拆分成品记忆，只输出约定 JSON" \
  --system-prompt-file ./02-brief.md \
  --output-format json \
  --json-schema "$HM_SCHEMA_JSON" \
  --model "$HM_FINISH_MODEL" --fallback-model "$HM_FALLBACK_MODEL" \
  --max-turns 3 \
  --mcp-config ./review-isolated.json --strict-mcp-config \
  --tools "review_get_brief,review_get_log,review_get_schema" \
  --permission-mode dontAsk
```

- `-p` 同步返回 ⇒ **完工检测不再靠轮询哨兵竞态**，Runner 直接拿 stdout 的 JSON 落盘 + 校验 + 代写哨兵。这比经典 Harness 更机械，符合「录入不自 Agent 调用」。
- `--json-schema` 是官方原生结构化输出（参数是 **JSON 字符串**，由 Runner 从 `03.schema.json` 读出），见 §6 #18；`--max-turns 3` 把回环上限硬编码进进程，免费额度不会被失控轮次吃掉。
- `--model` / `--fallback-model`：免费额度易限流，主模型被限流时自动切回退。
- `--mcp-config --strict-mcp-config --tools`：只挂三个只读 review 工具，CLI 的内置工具面用白名单收窄；配合 cwd = job 目录，AI 看不到项目源码与库路径（§5.8）。
- ⚠️ 需实测确认：第三方资料称体验版**不支持命令行访问**（付费档才支持）。需求方称有免费额度可用，其形态仍待确认（见 §6 #24）。
- ⚠️ 私有内容：摘要已脱敏，但成品走云端付费模型 ⇒ 与「不外发」信条有张力。脱敏必须到位，或把 CLI 指向本地 Ollama 自定义模型（见 §6 #25）。

- `api` / `stdio` 通道下 **AI 零工具调用**：`review_get_log` 不可用，「按需查原文」退化为「BriefBuilder 生成 brief 时把全量日志附上」，代价写进 `manifest.json` 的 `brief.mode`；**这两条通道下预处理不省付费额度**（§0.4）。
- 校验与录入与通道无关：`Validator` 只认 `03-memories.json` + 哨兵，不管是谁写的。这是「通道可替换」的关键。

**统一信封**（落进每 job 的 `messages.jsonl`，一条 send / recv 一行）

```json
{
  "ts": "2026-12-01T03:05:02+08:00",
  "batch_id": "20261201-a1b2", "job_id": "20261201-a1b2:island",
  "channel": "api", "direction": "send" | "recv",
  "type": "BRIEF" | "ERRORS" | "ARTIFACT" | "DONE" | "FAILED" | "HEARTBEAT",
  "round": 2, "payload_ref": "02-brief.md#sha256:…",
  "error_code": null
}
```

- **不传大正文**：信封里只放制品路径 + hash，正文留在会话目录，避免日志原文在多通道间重复拷贝、也便于脱敏一次到位。
- **幂等键**：`job_id + round + type` 唯一；Runner 重启后不重复投递同一轮 brief。

**完工检测（按通道统一口径）**

1. `03-memories.json` 存在；
2. 连续两次采样 hash 相同（建议 500ms），确认不再被写；
3. 哨兵存在——`harness`（CLI）通道：CLI 退出码 0 + stdout JSON 通过结构校验后由 **Runner 代写**；经典 Harness 变体由 Harness 自己写；`api` / `stdio` 通道也由 Runner 代写。

第 3 条在任何通道下都是「检测模型/执行器的完工」，不是「模型主动调了某个写库工具」——程序主导的前提不破。CLI 同步退出让这一步从「轮询竞态」变成「进程返回即确定」，最机械。

**超时、心跳与错误回投**

- 每轮 AI 调用设 `timeout`（配置 `[review].ai_timeout`）；`api` / `stdio` 通道下 Runner 自然持有超时；`harness`（CLI）通道因为是同步子进程，**超时同样由 Runner 的进程超时持有**（比经典 Harness 的 `.agent_failed` 兜底更直接）。超时记 `AI_TIMEOUT` 事件，按错误回环处理。
- 长任务可选 `HEARTBEAT`：AI / Harness 定期刷新心跳文件；Runner 见心跳就重置超时窗口，避免把慢模型误判为卡死。
- 错误回投仍走 §3.5：`04-errors.json` 由 Runner 写，RAP 以 `ERRORS` 消息重新拉起同一 job 的 AI；**不带其他 job 的任何制品**。

**多库下的通信边界**

- 一个 job 一份 brief、一次（或 N 轮）AI 会话；**AI 会话不跨库**。批次里 3 个库 = 3 份独立 brief = 3 次独立 AI 会话。
- 消息信封的 `job_id` 带 `library_label`，`messages.jsonl` 按 job 分文件；Runner 汇总时只取结果，不把 A 库的消息喂给 B 库。
- 这样即使某个 job 因通信故障进入 `NEEDS_HUMAN`，其余 job 的 AI 会话照常完成。

### 3.4 数据契约

**`00-logs.json`**（2.1 的产物，也是 2.3「查原文」的唯一来源）

```json
{
  "batch_id": "20261201-a1b2",
  "job_id": "20261201-a1b2:island",
  "library_label": "island",           // 友好名；真实 library_path 不进此文件
  "day": "2026-12-01",
  "logs": [
    { "id": "l_xxx", "at": "2026-12-01T14:03:11", "content": "……原文……", "chars": 812 }
  ],
  "logs_hash": "sha256:…"
}
```

**`02-brief.md`**（2.3 交给 Harness 的唯一入口，两种模式同一个结构）

```
---
batch_id: 20261201-a1b2
job_id: 20261201-a1b2:island
library_label: island                # 只标识来源，不含真实库路径
day: 2026-12-01
source: preprocessed | raw          # 预处理没做就写 raw
brief.mode: preprocessed | full     # api/stdio 通道为 full（全文附上）
logs_hash: sha256:…
---

# 今日复盘材料
（preprocessed 时：逐段摘要 + 每段 log_id；raw 时：按时间排列的日志原文 + log_id）

## 给你的任务
只做两件事：解析这些日志、拆成 experience / episodes。
按 03-memories.json 的 schema 整份写出；不要调用任何写库工具。
需要核对原文时用 review_get_log(log_id)，范围仅限上面的日志。
```

**`03-memories.json`**（2.4 的成品，字段对齐现有 `consolidate_apply`）

```json
{
  "batch_id": "20261201-a1b2",
  "job_id": "20261201-a1b2:island",
  "library_label": "island",     // 成品必须自带归属库，Runner 据此分发
  "status": "complete",
  "experience": [
    {
      "content": "Unity Prefab 的 m_LocalRotation 手改会静默失效，必须走 Inspector",
      "confidence": 0.8,
      "importance": 0.6,
      "tags": ["unity", "prefab"],
      "source": "2026-12-01 实测：改 YAML 后运行无变化",
      "invalidates": null
    }
  ],
  "episodes": [
    { "content": "修 #11809 三方登录静默锁：先怀疑网络层，最后定位到 OnThirdLoginFail 被门控", "importance": 0.9 }
  ],
  "summary": "一天一句话，只进 digest，不生成记忆条目"
}
```

Validator 至少检查：`batch_id` / `job_id` / `library_label` 与本 job 一致（防止成品写错库）、`status == "complete"`、`kind` 只有两种数组、正文非空且经验 ≤ 500 字、`importance`/`confidence` ∈ [0,1]、`invalidates` 指向的 id 存在（**跨库 id 一律拒绝**）、**不得把 `00-logs.json` 原文整段复制进 `episodes`**（长度比与重叠度检测）。

**`04-errors.json`**（2.5 回投给 Agent）

```json
{
  "batch_id": "20261201-a1b2",
  "job_id": "20261201-a1b2:island",
  "round": 2,
  "errors": [
    { "path": "experience[0].content", "code": "TOO_LONG", "message": "512 字 > 500 字上限" }
  ],
  "hint": "修完请整份重写 03-memories.json，不要局部 Patch；batch_id/job_id/library_label 保持不变"
}
```

**`05-result.json`**（2.6 收尾，单 job）

```json
{
  "batch_id": "…", "job_id": "…", "library_label": "island", "day": "2026-12-01",
  "digest_id": "d_xxx",
  "created_experience": 2, "created_episodes": 3, "skipped_experience": 0,
  "judge": { "due": 0, "changed": 0 }, "purged_logs": 12,
  "rounds": 1, "channel": "api", "warnings": [], "state": "DONE",
  "summary_metrics": {          // 预处理成本账可测
    "source": "preprocessed | raw", "compression_ratio": 0.28,
    "review_log_calls": 3, "recheck_ratio": 0.12,
    "estimated_saved": 6200, "summary_tier": "local | cheap | same-as-main"
  }
}
```

**`batch-result.json`**（批次汇总）

```json
{
  "batch_id": "20261201-a1b2", "day": "2026-12-01",
  "libraries": ["island", "civil_rev", "majotavern"],
  "jobs": [
    { "library_label": "island", "state": "DONE", "result_ref": "jobs/island/05-result.json" },
    { "library_label": "civil_rev", "state": "NEEDS_HUMAN", "reason": "VALIDATE_ROUNDS_EXCEEDED" },
    { "library_label": "majotavern", "state": "SKIPPED_NO_LOGS" }
  ],
  "state": "PARTIAL",       // 全 DONE/SKIPPED → DONE；任一 NEEDS_HUMAN → PARTIAL
  "created_experience": 2, "created_episodes": 3, "purged_logs": 12
}
```

### 3.5 自动启动、错误回环与幂等

**完工检测（2.4 的核心）**：三个条件同时满足才算 Agent 完工——
1. `03-memories.json` 存在；
2. 连续两次采样 hash 相同（建议间隔 500ms），确认不再被写；
3. `.agent_done` 哨兵存在（由 Harness 在 Agent 会话正常结束时写）。

只要没有第 3 条，即使成品文件已写出也不触发录入——防止 Agent 还在迭代时被抢跑。异常退出（Harness 崩溃）写的是 `.agent_failed`，Runner 直接进入人工升级而不是空等。

**错误回环（2.5）**：Validator 或 Ingester 返回错误 → Runner 写 `04-errors.json`、把 `events.jsonl` 记一笔 → Harness 用「原 brief + 错误清单」重新拉起 Agent → Agent 整份重写 `03-memories.json` → Runner 检测新 hash → 再校验。默认上限 3 轮，超限写 `05-result.json` 标 `state=NEEDS_HUMAN`，并把已完成/未完成的部分如实列出。

**幂等与不双写**：
- `consolidate_apply` 本身整批前置校验 + 单事务回滚（`store.py:2441-2445`），失败不留半批。
- Runner 额外把 `job_id` 写进 `digests.meta`；重启后先查 `job_id` 是否已录入，已录入就跳过 Ingest 直接做 Judge / Finalize。
- 多库去重：BOOT 时按库的**绝对路径**去重，同一库即使被多个工作区绑定也只建一个 job；否则两个 job 抢同一批 pending 日志 = 双写。
- `04-errors.json` 每轮覆盖写，并带 `round`，避免 Agent 拿到上一轮的旧错误；RAP 信封的 `job_id + round + type` 保证不重复投递（§3.3.3）。

### 3.6 裁定与日志回收为什么要拆开

现有 `consolidate_apply(purge=false)` 会**标记日志已复盘并写 digest，但不删日志**（`store.py:2584-2613`）。之后再调一次 `consolidate_apply` 会因为 `pending` 为空直接早退（`store.py:2454-2461`），没法补做回收。

因此新增一个 **Runner 专用、不挂到 MCP 工具面**的内部接口：

```
consolidate_finalize(digest_id, purge=true)
  → 调 _purge_logs(digest_id)（store.py:2661）
  → 更新 digests.purged = 1
  → 返回 purged 条数
```

顺序固定为 **INGEST(purge=false) → JUDGE → RECYCLE**。理由是 2.5 的回环可能重跑 Ingest；若第一步就 purge，回环时原文已没，Agent 无法据错误修复。

### 3.7 工作区隔离（补充约束的落地）

需求补了一句「这个流程不会依赖记忆库绑定的工作区，比如当前代码工程项目不会看到源码」。这里按两层理解都落实：

**第一层：流程不依赖绑定工作区**

- Runner 只认显式库清单（`--libraries` / `--libraries-file` / `--group`），不解析 token、不看 `HM_WORKSPACE`、不以 cwd 找 `.ai_memory`。
- 库可以是 registry 标签，也可以是库目录绝对路径；两者都由 Runner 自己解析、归一化、去重。
- 因此项目目录里没有 `.ai_memory` 也能复盘；反过来，在项目目录里开着会话也不会误触发复盘。
- 多库下再补一条：**库路径只在 `manifest.json`，不进 brief、不进 RAP 信封、不进 AI 上下文**；AI 只见 `library_label` 友好名。

**第二层：复盘 Agent 看不到项目源码，也看不到别库**

```
   ┌──────────────────────── 隔离边界 ────────────────────────┐
   │  Runner（有全部目标库写权限）                              │
   │   · --libraries 显式给定，逐库拿锁，路径不传给 AI           │
   │   · 制品写在 ~/.humanity-memory/review/<batch>/jobs/<lib>/ │
   └───────────────┬───────────────────────┬───────────────────┘
                   │ 只传该 job 的 brief    │ 写该 job 的 03-memories.json
                   ▼                       ▲
   ┌───────────────────────────────────────────────────────────┐
   │  AI 会话（cwd = job 会话目录；一次只服务一个库）             │
   │   · 通道可替换：harness / api / stdio（RAP）      │
   │   · review 隔离 MCP 只挂当前 job：                           │
   │     review_get_brief / review_get_log / review_get_schema   │
   │   · 不注册 memory_bind_* / memory_use_workspace            │
   │   · 无目标库写工具、无项目目录的文件系统访问                 │
   │   · 查原文只能查本 job 的 00-logs.json，看不到别库/源码      │
   └───────────────────────────────────────────────────────────┘
```

- 预处理阶段（做与不做都适用）提供可选**脱敏**：把绝对路径、源码片段替换成占位符（见 §6 #5）；raw 模式下由 BriefBuilder 做同一层脱敏，不能因为跳过预处理就漏掉。
- brief 里明确写一句「你只能看到导出的日志，不能也不必访问项目源码或其他库」。
- 验收时断言 AI 进程的环境变量与 cwd 中不含任何项目根路径、也不含 `library_path`；其 MCP 工具列表里没有 `memory_use_workspace`；`review_get_log` 只能取到**本 job** `00-logs.json` 里的 id。

---

## 4. 改动面

| 文件 | 改动 | 性质 |
| --- | --- | --- |
| `src/humanity_memory/mcp_server.py` | 加 `mode` 解析；`tool()` 注册器按集合过滤；`instructions` 按模式渲染；**review 模式库不可用时退出码 3**；**下线 `memory_deep_recall` 注册** | 小改 |
| `src/humanity_memory/cli.py` | `serve` 透传 `--mode`；新增 `review run` / `review preprocess` / `review daemon`；`run` 支持 `--libraries` / `--libraries-file` / `--group` | 小改 |
| `src/humanity_memory/config.py` | 加 `[review].mode` / `preprocess`（auto/on/off）/ `summarizer` + **`summarizer_tier`（固定 Pi 的 local）** / `max_rounds` / `redact` / `schedule` / `channel` / `ai_timeout` / **`finish_model` / `fallback_model` / `cli_cmd`** 等配置 | 小改 |
| `src/humanity_memory/gate.py` | 保留给无 mode 的兼容启动；显式 mode 下跳过 | 小改 |
| `src/humanity_memory/review_runner.py` | **新增**：batch/job 状态机、库清单归一化去重、可选预处理、制品读写、完工检测、错误回环、审计、**自持调度与每库锁** | 新增 |
| `src/humanity_memory/review_channel.py` | **新增**：RAP 通道层——`harness`（**CLI `-p` 子进程 + `--json-schema` + 只读 MCP 白名单**，优选）/ `api`（Pi Ollama）/ `stdio` 三实现、统一信封、`messages.jsonl` 审计、超时/心跳 | 新增 |
| `src/humanity_memory/review_tools.py` | **新增**：隔离的 review MCP（三个只读工具，**按 job 绑定单库**） | 新增 |
| `src/humanity_memory/store.py` | 新增 `consolidate_finalize()`；`digests.meta` 记 `job_id` | 小改 |
| `skills/humanity-memory/SKILL.md` + `references/recall-guide.md` | **删掉 `memory_deep_recall` 相关指引**，改述「recall 自动选模式」；写清三态与「复盘不再靠模型自觉」的新流程 | 改文档 |
| `skills/humanity-memory/references/consolidate-task.md` | 第 7 步 `memory_judge` 从模型模板移除 | 改文档 |
| `README.md` | 三套 MCP 配置、工具矩阵索引、设计文档索引 | 改文档 |
| `tests/test_modes.py`、`tests/test_review_runner.py` | 工具面断言 + 端到端 + 失败注入 + 隔离断言 | 新增 |

**明确不动**：经验/经历/日志的分类判据、可信度公式、遗忘等级与裁定算法、查重阈值、schema（除 `digests.meta` 加一个键）、现有 `consolidate_apply` 的原子性语义。

---

## 5. 验收标准（实施后的硬指标）

1. **三态工具面**：分别以三种 mode 起 server，`tools/list` 与 §2.3 矩阵逐项一致；`daily` 里搜不到 `memory_search` / `consolidate_*`，`review` 里搜不到 `log_append` / `memory_recall` / **5 个 `memory_bind_*` / `memory_use_workspace`**；三种模式都搜不到 `memory_deep_recall`。
2. **不是调用阻拦**：`daily` 模式下调用不存在的工具，宿主侧报「未知工具」而不是 `REVIEW_REQUIRED`。
3. **review 无库即退**：在未接入的目录以 `--mode=review` 起 server，进程以退出码 3 结束、stderr 说明原因，**不注册任何自救工具**。
4. **端到端**：造一批日志 → Runner 启动 → 预处理（或跳过）→ brief → AI 产出 → 自动录入 → judge → 日志清空，全程 AI 不调用任何写入工具，也**不调用 `memory_judge`**；`05-result.json` 数字与库内实际条目对得上。
5. **错误回环**：故意交一份超长经验 → `04-errors.json` 出现 → Agent 重写 → 第二轮录入成功；`events.jsonl` 里能看到 `VALIDATE_FAILED → AWAIT_AGENT → VALIDATE_OK`。
6. **不双写**：在 INGEST 成功后杀掉 Runner 再重跑，`created_experience`/`created_episodes` 不增加，digest 不重复。
7. **失败不回收**：Validator 阶段注入失败，断言 `logs` 表条数不变、`digests` 无新增。
8. **隔离**：Agent 会话 cwd 与环境变量不含项目根；其 MCP 工具列表无 `memory_use_workspace` / `memory_bind_*`；`review_get_log` 只能取到 `00-logs.json` 里的 id。
9. **召回自动选模式**：同一条 query 下，常规命中不足时自动补出带「已遗忘」标记的条目，命中经历累计 `revive_hits`；调用方无法传 `deep` / `mode` 开关——`memory_recall` 的入参里没有这个选项。
10. **兼容**：不带 `--mode` 启动仍走旧行为（全量注册 + gate），旧定时任务不破；`memory_judge` 在兼容态仍可调用。**唯一不兼容点**：`memory_deep_recall` 因合并而在所有模式（含兼容态）都不注册，旧脚本改调 `memory_recall` 即可，能力没丢。
11. **预处理可选**：适配器不可用时按 `auto` 跳过 → `01-summary.md` 不存在、`02-brief.md` 的 `source=raw`、流程走完到 DONE 且日志被回收；`on` 下同样的故障停在 BRIEF 前、日志不动。提前跑的预处理在 `logs_hash` 变化后不被复用。
11b. **预处理成本账**（§0.4）：摘要器配成同级付费模型时 `auto` 自动降 `off` + `PREPROCESS_COST_SKIP`；Pi 廉价摘要器 + CLI 优选通道 + 零回查 → `05-result.json` 的 `estimated_saved` 为正（省 6k 上下付费额度）、`estimated_minutes_saved` 记 Pi 耗时；回查占比 > 50% → `SUMMARY_LOW_FIDELITY` 且下轮摘要预算上调；`api` / `stdio` 通道下预处理不产生付费收益、配置校验给出提示。
12. **不依赖 Harness 调度/工作区**：关掉 Harness 的定时任务功能，用 OS 定时任务（或内置 daemon）仍能跑完整轮；AI 侧没有任何「当前工作区」参数，只有 job 会话目录与 `library_label`；Runner 被杀后重启能从 `events.jsonl` 续跑；切到 `api` / `stdio` 通道后仍产出合法 `03-memories.json` 并完成录入。
13. **多库批次**：`--libraries` 传 3 个库 → 建 3 个 job、3 份独立 brief、3 次独立 AI 会话；`batch-result.json` 汇总三库。故意让其中一个 job 校验失败 → 它标 `NEEDS_HUMAN`，**另两库照常录入并回收日志**，批次状态 `PARTIAL`。同一库被两个工作区绑定 → BOOT 按路径去重，只建一个 job，日志不双写。
14. **多库隔离**：任一 AI 会话的 cwd / env / brief / `messages.jsonl` 里不出现 `library_path` 或其他库的 `log_id`；成品 `03-memories.json` 的 `library_label` 被篡改成别库 → Validator 拒绝、不录入。
15. **RAP 通道可替换**：同一批 job 分别用 `harness`（CLI）/ `api` / `stdio` 三种通道跑，Validator 与录入结果一致；`api` 通道下 AI 零工具调用、Runner 代写哨兵；`messages.jsonl` 里有完整 send/recv 与 `job_id + round + type` 幂等键；注入 `AI_TIMEOUT` → 走错误回环而非静默卡死。
15b. **CLI 成品链路**：`codebuddy -p` 用 `--system-prompt-file` 加载 brief、`--output-format json --json-schema` 拿结构化输出、`--max-turns 3` 限轮次、`--mcp-config --strict-mcp-config` 只挂三个只读工具；CLI 退出码非 0 / stdout 不合 Schema → `.agent_failed` 并走错误回环，不静默卡死；`--model` 被限流时 `--fallback-model` 生效；AI 的 cwd/env 不含项目根与 `library_path`。
16. **Pi 职责边界**（§0.0）：Pi 侧**无库路径、无写权限、不跑成品**，只暴露 Ollama HTTP 摘要端点；拔掉 Pi 后 x86 按 `auto` 跳过预处理、走 raw brief 仍能完整复盘；库在 x86 侧且 SQLite WAL 不在网络文件系统；`HM_EMBED_BASE_URL` 不指向外部 API；Ollama `num_ctx` ≥ 4096、JSON mode 可用、单库输入超窗口自动切片。
17. **双货币账**（§0.0）：Pi 只做一趟摘要（9.3k→2.6k，约 24.8 min/库），**不生成成品、不读两遍**；`05-result.json` 同时记 `estimated_minutes_saved`（Pi 时间）与 `estimated_saved`（Harness 侧省下的付费额度，约 6.7k/库）；7 库摘要在 Pi 夜间串行，成品在 x86 由 CLI + 付费模型生成、不受 Pi 算力约束。

---

## 6. 待确认项

| # | 决策点 | 推荐 | 影响 |
| --- | --- | --- | --- |
| 1 | 是否需要「共享层」同时出现在日常与复盘 | **需要，但只留 3 个**（`rules_get` / `memory_stats` / `log_list`；bind 与切库已移出） | 完全没有共享层，两个模式都做不了自检；但自救通道不应给复盘 |
| 2 | 默认模式 | **新装默认 `daily`；旧配置不带 `--mode` 时保持 `full` 兼容** | 影响升级是否破坏既有工作流 |
| 3 | 三套 MCP 配置怎么共存 | **主配置只挂 `hm-daily`**，其余按需启用 | 三套同时挂载等于没分模式（§2.4） |
| 4 | 2.2 预处理摘要格式 | 建议 `01-summary.md` 用「一条日志一段 + 固定小标题（事实 / 结论 / 待定）」，并逐段带 `log_id`；**逐段带 log_id 是回查的前提，必须保留** | 决定 brief 能否稳定支撑「按需查原文」，进而决定 §0.4 的精准度能否测 |
| 5 | 预处理阶段是否脱敏路径 / 源码片段 | **默认开**，可用配置关；raw 模式由 BriefBuilder 补做 | 关系到「Agent 看不到源码」是硬约束还是软约定 |
| 6 | 错误回环上限 | **3 轮后升级人工** | 需求写「直到录入完成」；无限重试有卡死与费用风险 |
| 7 | `consolidate_finalize` 的暴露方式 | **只做 Runner 内部 API，不进 MCP 工具面** | 保持「回收不依赖 Agent 调用」 |
| 8 | `review` 模式是否还保留手动 `consolidate_preview/apply` | **保留**（手动补复盘用），但自动流程不走它 | 保留旧模板的逃生通道 |
| 9 | 预处理适配器协议 | 先做 **HTTP / OpenAI 兼容** + 本地命令行两种适配器 | 「本地部署或其他在线手段」的可插拔范围 |
| 10 | `memory_use_workspace` 是否也从复盘移出 | **移出**（切库工具不进复盘） | 原需求只点名 5 个 bind 工具，本条是同一最小权限原则的延伸 |
| 11 | `memory_judge` 何时彻底从工具面移除 | **下一版**；本版先标「待下线」、Runner 绕过它 | 原需求写的是「后续会考虑」，不宜这版就破旧模板 |
| 12 | 预处理默认档位 | **`auto`**：Pi 在线就用它的摘要，离线就走 raw brief 由 x86 兜底；`on` 会让 Pi 故障阻塞复盘 | Pi 专职摘要、不读两遍，`auto` 的「可跳过」正好是它的高可用设计 |
| 13 | 调度用内置 daemon 还是 OS 定时任务 | **Pi 上用 systemd timer**（既有结论），x86 侧 OS 定时任务；daemon 留后 | 内置循环要处理常驻进程、锁与崩溃恢复，比 cron 重；systemd timer 是 Pi 既定方案 |
| 14 | 多库的库清单怎么给 | **显式 `--libraries` / `--libraries-file`；`--group` 后补**；不做自动扫描目录 / 全 registry | 自动扫描 = 现场找库，违背最小权限；且路径漂移（旧 automation 硬编码旧库路径的实证）会写错库 |
| 15 | 多库的 AI 会话粒度 | **一库一会话**不变；Pi 摘要夜间逐库排队（7 库 ~174 min），**x86 成品侧可并行** | 跨库会话会串库、写错库；Pi 串行是算力所限，x86 不受此限 |
| 16 | 批次里某库不存在时的策略 | **整批退出码 3**（fail-fast） | 静默跳过会让那批日志永远漏复盘；但若是常见场景可改成只跳过该库并标 `SKIPPED_MISSING` |
| 17 | RAP 默认通道 | **摘要链路固定 `api`**（x86 → Pi Ollama HTTP）；**成品链路固定 `harness` = WorkBuddy CLI `-p` + 付费模型**；`api` / `stdio` 降为兜底 | Pi 只暴露 Ollama HTTP；成品优选 CLI 因有免费额度 + 原生结构化输出 + 同步完工 |
| 18 | 成品输出的 JSON Schema 约束 | **CLI 用 `--json-schema` 原生约束**（参数是 JSON 字符串）；回退 `api` 时要求 OpenAI JSON mode | CLI 自带 schema 校验大幅降低回环概率；直接吃免费额度，比事后 Validator 打回便宜 |
| 19 | 摘要器模型档位 | **摘要器固定在 Pi 的 Qwen2.5-1.5B**；不再允许配成同级付费模型或 x86 模型——Pi 的角色就是摘要器 | Pi 仅做预处理；配别的模型等于否掉整个目标 |
| 20 | 精准度阈值与自动调档 | **回查原文占比 > 50% 记 `SUMMARY_LOW_FIDELITY`**，下轮提高摘要预算；`05-result.json` **同时记** `estimated_saved`（付费额度）与 `estimated_minutes_saved`（Pi 时间） | 两套账都成立，分别对应 Harness 与 Pi 两个执行体 |
| 21 | 库放哪 | **库留在 x86 侧**（本地盘或 x86 可见的 NAS），**Pi 不挂库、无库** | Pi 只收发摘要文本；SQLite WAL 问题只在 x86 侧按常规处理，Pi 侧不存在 |
| 22 | Embedding 远程 API | **本地化 bge-m3 1024 维跑在 x86 侧**（库所在机器），去掉 `HM_EMBED_BASE_URL` 的硅基流动；Pi 不做 embedding | 记忆日志属私有内容，与「不外发」信条冲突；Pi 仅预处理，embedding 归 x86 |
| 23 | 日志超 1.5B 上下文时怎么办 | **按 job 分段喂**（summary 或按时间切片），保证单次输入 ≤ 模型稳定窗口；默认 `num_ctx=4096`，必要时 8192 | 9.3k token 原文 1.5B 装不下/输出易崩；预处理的主要价值在这里，不是省钱 |
| 24 | **CLI 的额度与档位** | 待确认：「CLI 本身有免费额度」还是「付费档内含额度」？第三方资料称**体验版不支持命令行访问**（付费档才支持）；若 CLI 不可用则退回 `api` 直连 | 决定要不要开付费档；也决定回环轮数的预算上限 |
| 25 | **成品走云端付费模型的私有内容风险** | 摘要强制脱敏（#5 默认开）；若仍不放心，把 CLI 的 `--model` 指向本地 Ollama 自定义模型（免费但慢） | 记忆日志属私有内容，与「不外发」信条有张力；脱敏是硬前提 |
| 26 | `api` / `stdio` 通道是否放宽 full brief | 先**保持 full**，等实测摘要零回查率稳定后再评估放宽 | 放宽可省额度，但无回查兜底时摘要漏信息会直接污染成品 |

---

## 7. 分阶段实施建议

| 阶段 | 内容 | 验收 |
| --- | --- | --- |
| P0 双基线（前置） | **Pi**：Qwen2.5-1.5B via Ollama（OpenAI 兼容 + JSON mode）、`num_ctx` 4K–8K、systemd timer、主动散热 + microSD 32GB、**无库无写权限**；**x86**：库 + 本地化 bge-m3 1024 维 + **WorkBuddy Code CLI 安装/登录/额度确认** | §0.0 职责边界逐条核对；`curl <pi>:11434` 通、Pi 侧无库路径、WAL 只在 x86；`codebuddy -p "ping" --output-format json` 通、额度档位确认（#24） |
| P1 模式 | `--mode` + 注册器过滤 + 三套配置示例；**review 无库退出码 3**；**合并 `memory_deep_recall` 进 `memory_recall`** + `test_modes` | §5.1 / §5.2 / §5.3 / §5.9 / §5.10 |
| P2 Runner 骨架 | 显式**库清单**、batch/job 两级目录、`manifest` / `events.jsonl`、库路径归一化去重、BOOT→COLLECT；**逐库拿锁** | 无 token 的项目目录也能收集日志；多库不双写 |
| P3 可选预处理 + brief | `preprocess=auto/on/off`、提前跑与 `logs_hash` 复用、跳过兜底、脱敏、**每 job** `02-brief.md`、隔离 MCP | §5.11 / §5.8；摘要可复现、跳过也能跑完 |
| P4 AI 通信 RAP | 通道层 `harness`（**CLI `-p` 命令拼装 + 只读工具面**）/ `api` / `stdio`、统一信封、`messages.jsonl`、超时/心跳、Runner 代写哨兵 | §5.15 / §5.15b；三通道结果一致、CLI 同步退出路径成立、零工具调用路径成立 |
| P5 AI 回环 | 哨兵检测、Validator（`library_label` 防串库）、`04-errors.json`、重跑上限 | §5.5 / §5.6 / §5.14 |
| P6 收尾 | `consolidate_finalize`、Runner 内部 JUDGE、RECYCLE、job 级 `05-result.json` + **batch 汇总** | §5.4 / §5.7 / §5.13；PARTIAL 语义正确 |
| P7 自持调度 | OS 定时任务模板 + `hm-review run --libraries`；锁与崩溃续跑（daemon 留后） | §5.12；关掉 Harness 定时功能仍能跑 |
| P8 文档 | SKILL / recall-guide / consolidate-task / README、设计稿转正式 | 文档与代码一致；`memory_judge` 已不在模型模板里 |
| P9 待下线（下一版） | `memory_judge` 从 `full` / `review` 工具面移除，只留 CLI 与 Runner 内部调用 | 旧定时任务不破；§6 #11 |

每阶段跑全量测试；当前基线以仓库现有测试数为准，新增测试必须覆盖「不双写」与「失败不回收」两条。

---

## 附录 A：决策沿革

> 本附录只记录每条决策的来由与时间，供追溯用。**正文与文首「当前决策速览」才是当前态的唯一依据**；
> 正文只陈述当前态，不保留被否决的备选方案。

| # | 时间 | 决策要点 | 解决什么问题 |
| --- | --- | --- | --- |
| ① | 2026-12-01 21:00 | 复盘模式不注册 5 个 `memory_bind_*`，库不存在直接退出码 3 | 最小权限：复盘是对已知库做事，不是现场找库 |
| ② | 2026-12-01 21:00 | `memory_judge` 退出模型工具面，改由 Runner 内部裁定 | 机器能判定的不让模型判定 |
| ③ | 2026-12-01 21:00 | `memory_deep_recall` 合并进 `memory_recall`，自动选模式 | 搜索模式选择是程序的事，不靠 AI 自觉 |
| ④ | 2026-12-01 21:00 | 预处理可选；Runner 自持调度与库定位 | 预处理机会不定；不依赖 Harness 定时任务/工作区 |
| ⑤ | 2026-12-01 21:15 | 一次复盘处理多库，batch + 每库 job；独立 RAP 协议 | 多库去重、失败隔离；非经典 Harness 下的 AI 通信 |
| ⑥ | 2026-12-01 21:15 | RAP 定义通道、信封、完工、超时与审计 | 把「Runner ↔ AI」从具体执行器解耦 |
| ⑦ | 2026-12-02 09:55 | 预处理必须「廉价档 + 精准可测 + 通道可回查」，否则净增开销 | 回答「预处理是不是额外开销」；补成本账与 metrics |
| ⑧ | 2026-12-02 10:00 | 核心目标锁定本地 Qwen2.5-1.5B + Pi 5，账本改时间口径 | 本地推理不按 token 付钱，稀缺的是 Pi 的推理时间 |
| ⑨ | 2026-12-02 10:05 | Pi 仅做预处理；成品与记忆库都留 x86 | Pi 不再读两遍原文、也不挂 NAS 库 |
| ⑩ | 2026-12-02 10:08 | 成品由 Harness + 付费模型承担，优选 WorkBuddy CLI；双货币账 | 成品侧额度重新稀缺；Pi 摘要从「亏时间」变「省额度」 |
