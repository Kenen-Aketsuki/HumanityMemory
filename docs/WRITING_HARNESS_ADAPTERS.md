# 编写 Harness 适配器

> 适用范围：想把 HumanityMemory 的「每轮输入前预取记忆」（weak_recall 钩子）接到一个
> 官方尚未内置的 AI Harness / IDE 上。
>
> 内置只有 **WorkBuddy** 和 **DSH** 两家。其它平台由你自己写一个适配器文件，
> 在配置里声明路径即可，无需改本项目源码。

---

## 1. 这套机制在做什么

一句话：用户输入进 AI 之前，钩子跑一次只读召回，把命中的记忆拼进 `additionalContext`，
AI 拿到时输入里已经带着相关记忆；AI 用完可以打 0~10 分反馈，工具按分数决定加多少活跃度。

```
用户输入 → [hook: weak_recall 只读预取] → additionalContext → AI
                                                    ↓
                                        recall_feedback / weak_recall_feedback
```

**职责边界**（别越界，这是设计纪律）：

| 角色 | 负责 | 不负责 |
| --- | --- | --- |
| hook / 适配器 | 何时召回、怎么注入 | 不碰活跃度、不打分 |
| AI | 判断召回内容有没有用、打分 | 禁止自己调 weak_recall |
| 工具 | 把分数换算成活跃度增减 | 不做判断 |

适配器只做一件事：**把宿主的事件格式翻译成统一事件，把注入内容翻译成宿主的注入格式**。
召回、uid、反馈全在共用引擎里，适配器一句都不碰。

---

## 2. 接口契约：`HarnessAdapter`

定义在 `src/humanity_memory/harness/base.py`。六个成员，全部必须实现：

```python
class HarnessAdapter(Protocol):
    id: str      # 唯一小写标识，如 "myide"；不能与 workbuddy/dsh/fallback 冲突
    label: str   # 给人看的名字

    @classmethod
    def detect(cls, env: Mapping[str, str], home: Path) -> Detection: ...
    def install(self, *, hook_cmd: str, timeout_s: int, dry_run: bool) -> InstallReport: ...
    def uninstall(self, *, dry_run: bool) -> InstallReport: ...
    def status(self) -> InstallReport: ...
    def parse_event(self, raw: Mapping[str, Any]) -> PromptEvent: ...
    def format_injection(self, *, lines: str, uid: str) -> str: ...
```

### 各方法要点

| 方法 | 作用 | 关键纪律 |
| --- | --- | --- |
| `detect` | 探测当前是否运行在该宿主里 | 返回 0~100 置信度 + evidence（给人看的命中信号）。只用 env 信号和配置文件特征；**多个 Host 并存时别都给高分**，否则识别歧义会落到 fallback |
| `install` | 把 hook 命令写进宿主配置 | `hook_cmd` 原样写入，**不要改**（里面固化了 `--harness <id>`）；必须幂等：重复装不重复追加；`dry_run=True` 时只预览不写盘 |
| `uninstall` | 从宿主配置移除 hook | 按「命令里含 `humanity_memory.cli hook run`」识别自己的条目，别误删别人的钩子 |
| `status` | 报告是否已安装 | `ok=True` 表示已装且就绪 |
| `parse_event` | stdin JSON → `PromptEvent` | 宿主拿不到的字段就给 `None`；`prompt` 和 `cwd` 最关键，拿不到 prompt 就只能降级（见 §5） |
| `format_injection` | 返回 hook 的 stdout 全文（JSON 字符串） | 无注入通道时返回 `{"continue": true}` 静默放行；**stdout 必须以 `{` 开头**，纯文本不生效 |

### 识别只发生在安装期

`install` 时探测一次，把 `--harness <id>` 固化进 hook 命令；运行期**零探测**。
原因：DSH 会清洗子进程环境变量，且一台机器上可能多家并存，运行期猜必错。
你只需要保证安装期 `detect` 能给正确置信度，之后跟着固化命令走。

---

## 3. 最小可用示例（直接复制改）

`src/humanity_memory/harness/fallback.py` 就是保底适配器，同时也是**可复制的最小模板**：
它实现了全部六个方法、恒不注入、识别失败时兜底。

复制它成 `my_adapter.py`，改 `id` / `label` 和四个宿主相关方法即可。
下面是接「Claude Code 格式注入型宿主」的完整骨架（WorkBuddy / DSH 都是这个格式）：

```python
# my_adapter.py —— 放在任意绝对路径，如 D:/tools/my_adapter.py
import json
from pathlib import Path
from typing import Any, Mapping

from humanity_memory.harness.base import Detection, InstallReport, PromptEvent

CONFIG = Path.home() / ".myide" / "settings.json"   # 改成你宿主的配置文件路径


class MyAdapter:
    id = "myide"                       # 唯一标识，hook 命令里会固化它
    label = "我的 IDE"

    @classmethod
    def detect(cls, env: Mapping[str, str], home: Path) -> Detection:
        ev: list[str] = []
        score = 0
        if env.get("MYIDE_SESSION"):   # 换成你宿主的环境变量
            score += 60
            ev.append("env:MYIDE_SESSION")
        if (home / ".myide").is_dir():
            score += 20
            ev.append(f"dir:{home / '.myide'}")
        return Detection(cls.id, min(100, score), tuple(ev))

    def install(self, *, hook_cmd: str, timeout_s: int, dry_run: bool) -> InstallReport:
        # 读宿主配置 → 找到 hooks.UserPromptSubmit 数组 → 幂等追加 → 写回
        if not CONFIG.is_file():
            return InstallReport(False, notes=[f"配置文件不存在：{CONFIG}"])
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        entries = cfg.setdefault("hooks", {}).setdefault("UserPromptSubmit", [])
        if not any("humanity_memory.cli hook run" in str(h.get("command", ""))
                   for e in entries for h in e.get("hooks", [])):
            entries.append({"hooks": [{"type": "command", "command": hook_cmd,
                                       "timeout": timeout_s}]})
            if not dry_run:
                CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return InstallReport(True, [CONFIG] if not dry_run else [])

    def uninstall(self, *, dry_run: bool) -> InstallReport:
        if not CONFIG.is_file():
            return InstallReport(True, notes=["未安装"])
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        entries = cfg.get("hooks", {}).get("UserPromptSubmit", [])
        kept = [e for e in entries if not any(
            "humanity_memory.cli hook run" in str(h.get("command", ""))
            for h in e.get("hooks", []))]
        if len(kept) != len(entries) and not dry_run:
            cfg["hooks"]["UserPromptSubmit"] = kept
            CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return InstallReport(True, [CONFIG])

    def status(self) -> InstallReport:
        if not CONFIG.is_file():
            return InstallReport(False, notes=[f"配置文件不存在：{CONFIG}"])
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        ok = any("humanity_memory.cli hook run" in str(h.get("command", ""))
                 for e in cfg.get("hooks", {}).get("UserPromptSubmit", [])
                 for h in e.get("hooks", []))
        return InstallReport(ok, [CONFIG], notes=[] if ok else ["钩子未安装"])

    def parse_event(self, raw: Mapping[str, Any]) -> PromptEvent:
        cwd = raw.get("cwd")
        return PromptEvent(
            prompt=str(raw.get("prompt") or "") or None,
            cwd=Path(cwd) if cwd else None,
            session_id=raw.get("session_id"),
            transcript_path=Path(raw["transcript_path"]) if raw.get("transcript_path") else None,
        )

    def format_injection(self, *, lines: str, uid: str) -> str:
        return json.dumps({
            "continue": True,
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": lines,
            },
        }, ensure_ascii=False)


ADAPTER = MyAdapter   # 必须导出这个名字，registry 靠它发现
```

> 完整实现（含 needs_restart、桥接插件挂载等复杂情况）可参考
> `src/humanity_memory/harness/workbuddy.py` 和 `dsh.py`。

---

## 4. 声明路径并启用

适配器清单**全部来自配置**，代码里不硬编码任何平台。出厂配置
`memory.default.toml` 的 `[harness]` 段声明了随包内置与兜底：

```toml
[harness]
builtin  = ["humanity_memory.harness.workbuddy:ADAPTER",   # 随包内置，模块路径
            "humanity_memory.harness.dsh:ADAPTER"]
adapters = []                                              # 用户自写，文件路径
fallback = "humanity_memory.harness.fallback:ADAPTER"      # 识别失败兜底
```

三个键各管一摊，`deep_merge` 对数组**整体替换**，互不覆盖：

| 键 | 谁写 | 写什么 | 说明 |
| --- | --- | --- | --- |
| `builtin` | 随包出厂 | `模块路径:类名` | 升级自动跟着走；用户层写它会整体替换（可借此禁用内置） |
| `adapters` | 用户 | `.py` 文件路径 | 你自写的适配器放这里，不影响内置 |
| `fallback` | 随包出厂 | `模块路径:类名` | 识别无命中/歧义时兜底，静默放行 |

在**用户级配置** `~/.humanity-memory/memory.toml`（或 `$HM_HOME/memory.toml`）里加：

```toml
[harness]
adapters = [
  "D:/tools/my_adapter.py",     # 用绝对路径最稳妥
]
```

要点：

- 路径可以是绝对路径，或相对 `Path.home()` 的相对路径（**推荐绝对路径**）。
- 列表里每个文件必须导出名为 `ADAPTER` 的类，且实现上述协议；否则加载失败会在
  `harness list` 里以 error 形式报出，不影响其它适配器。
- 只写 `adapters` 不会冲掉出厂的 `builtin` / `fallback`——三个键独立合并。
- 加载错误可用 `humanity-memory harness list`（看 errors 字段）排查。
- `id` 不能与内置（`workbuddy` / `dsh`）或 `fallback` 冲突，冲突会被拒绝。
- 加载结果在**进程内缓存**：改了适配器代码或配置，要重开 CLI 进程才生效（与 DSH 重启同理）。

然后按常规流程安装、验证：

```bash
# 看识别信号和已注册适配器（含你声明的）
humanity-memory harness list

# 显式安装（推荐：安装期就用 --harness 固化，绕开识别歧义）
humanity-memory harness install --harness myide

# 确认落盘
humanity-memory harness status --harness myide

# 卸载
humanity-memory harness uninstall --harness myide
```

---

## 5. 常见坑

| 坑 | 说明 |
| --- | --- |
| **宿主 UserPromptSubmit 不支持注入** | 有的宿主（如 Cursor）放行时丢弃 stdout，只能 block。这类宿主做不到每轮预取，最多挂 `sessionStart` 注入一次性提醒。先查清宿主文档再动手，别照抄 Claude Code 格式 |
| **stdout 必须以 `{` 开头** | 桥接插件只认 JSON，纯文本静默丢弃 |
| **纯文本注入不生效** | 注入内容必须放在约定的字段里（注入型是 `hookSpecificOutput.additionalContext`） |
| **配置启动期只读一次** | 改完宿主配置通常要重启宿主（DSH 明确如此） |
| **拿不到 prompt** | 若宿主输入没有 prompt（只有 session_id），`_should_skip` 会跳过召回。这类宿主只能降级为「提醒 AI 主动调 memory_recall」，参见 `docs/WRITING_HARNESS_ADAPTERS.md` §1 的职责边界 |
| **幂等** | `install` 一定要检查是否已存在自己的条目，否则每轮安装都追加一条 |
| **失败静默** | hook 运行时任何异常都输出 `{"continue": true}` 放行，你的 `format_injection` 也要保证不抛异常 |
| **别碰活跃度** | 适配器里绝不能调用 `weak_recall` 之外的强化逻辑；打分是 AI 和工具的事 |

---

## 6. 内置参考

| 适配器 | 特点 |
| --- | --- |
| `workbuddy.py` | 原生支持，配置落点 `~/.workbuddy/settings.json`，注入型 |
| `dsh.py` | 配置两套：`~/.dsh/hooks.json` + `cordis.patch.yml` 挂桥接；`transcript_path` 恒空；改完必须重启 |
| `fallback.py` | 保底模板，恒不注入，识别失败兜底 |

遇到识别歧义（多个适配器置信度并列第一）时，`detect_harness` 会落到 fallback 并提示，
不会瞎猜——这时用 `--harness <id>` 显式指定即可。
