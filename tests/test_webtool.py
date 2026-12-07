"""外部可视化与分析工具（记忆观测台）的契约测试。

守六件事（设计文档 §11）：

1. **只读断言**：检索测试前后，库文件 / WAL / JSONL / activity 一个字节不变 —— 这是整个需求最硬的约束；
2. **空库优雅**：lilith 这种没有 reports/retrieval 目录的库，各视图返回空状态而不是崩；
3. **中文路径**：库目录含中文/空格时，`mode=ro + quote(as_posix)` 取数正常；
4. **复盘 diff 口径**：按天分组、同天取非 dryrun 最新、活跃度差按 id、dryrun 不参与、items=[] 空状态；
5. **倒计时判据**：记忆现状的 due_code 与 `lifecycle.is_due` 完全一致；
6. **API 契约**：HTTP 后端所有端点可达、错误契约统一。

真实库（island / lilith）测试用 skip 保护（别处环境没有就跳过）；
复盘 diff 用 tmp 库 + 手工快照保证可移植。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from humanity_memory import Config, MemoryStore, resolve_layout
from humanity_memory.lifecycle import DAY_MS, period_kind
from humanity_memory.webtool import items, memory_state, recall_view, review, simulate, starmap_view
from humanity_memory.webtool.datasource import WebSource

# 真实库位置不写死本机绝对路径：优先读环境变量，其次取与本仓库同级的 Release 目录。
# 两处都没有时 ISLAND / LILITH 不存在，下面的 skipif 会自动跳过，测试仍可移植。
_RELEASE_ENV = os.environ.get("HM_TEST_RELEASE_LIBRARIES")
RELEASE = (
    Path(_RELEASE_ENV)
    if _RELEASE_ENV
    else Path(__file__).resolve().parents[1].parent / "HumanityMemory-Release" / "libraries"
)
ISLAND = RELEASE / "island"
LILITH = RELEASE / "lilith"
needs_island = pytest.mark.skipif(not ISLAND.is_dir(), reason="island 真实库不存在")
needs_lilith = pytest.mark.skipif(not LILITH.is_dir(), reason="lilith 真实库不存在")


@pytest.fixture()
def lib(tmp_path: Path):
    """造一个完整 schema 的临时库，返回 (store, library_dir)。"""
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    yield store, layout.library_dir
    store.close()


# ---------------------------------------------------------------- 1. 只读断言（核心）


@needs_island
def test_search_test_never_writes_library() -> None:
    """检索测试跑前跑后，库/JSONL/activity 快照必须完全一致。"""
    lib = ISLAND

    def snap() -> dict:
        d: dict = {}
        # 只比「真写入才会变」的量：主库 (mtime, size) + WAL 待落盘字节数。
        # -shm 的 mtime 与 -wal 的存在性会被只读连接自己改动（登记 read mark、
        # 最后一个连接关闭时清理空 WAL），放进来就是假阳性，测不出真写入。
        st = (lib / "workspace.db").stat()
        d["db"] = (st.st_mtime_ns, st.st_size)
        wal = lib / "workspace.db-wal"
        d["wal_bytes"] = wal.stat().st_size if wal.exists() else 0
        for p in lib.glob("retrieval/*.jsonl"):
            st = p.stat()
            d[p.name] = (st.st_mtime_ns, st.st_size)
        con = sqlite3.connect(
            "file:" + str(lib / "workspace.db").replace("\\", "/") + "?mode=ro", uri=True
        )
        d["activity"] = con.execute(
            "SELECT id,activity,access_count FROM knowledge ORDER BY rowid"
        ).fetchall()
        con.close()
        return d

    before = snap()
    src = WebSource(lib)
    result = simulate.post(src, {"query": "探索派遣倒计时", "limit": 5})
    assert result["ok"] is True
    assert snap() == before, "检索测试改动了库文件、JSONL 或 activity"


@needs_island
def test_retrieval_mode_strict_fallback_on_record_and_simulate(tmp_path: Path) -> None:
    """严格/宽松模式必须在 recall 记录、模拟返回、两个前端页面上都能区分。

    回归：此前 JSONL 只有 deep（去哪找），没有 mode（怎么找/多严格），
    两个页面都无法区分严格命中与宽泛层兜底。
    """
    import json as _json
    import glob as _glob

    from humanity_memory.webtool import live

    # --- 临时库跑一次真实 recall，验证写入的 JSONL 带 mode 与逐条 fallback ---
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8", "HM_FALLBACK_MODE": "maxpool"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    for txt in ("unity-mcp adb-debugger 安装到 Unity 工程", "音效实装工作流程与清单", "农场技能特效制作"):
        store.write_memory(txt, importance=0.5)
    store.recall("unity-mcp 安装", limit=5)
    store.close()

    files = _glob.glob(str(proj / ".ai_memory" / "**" / "*.jsonl"), recursive=True)
    assert files, "recall 没有写出 JSONL"
    lines = [ln for ln in Path(files[0]).read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert lines
    rec = _json.loads(lines[-1])
    assert rec.get("mode") in ("strict", "fallback"), "记录缺少检索模式 mode"
    assert "deep" in rec, "deep 与 mode 是两个独立维度，都要保留"
    assert rec["hits"], "这次检索应有命中"
    assert "fallback" in rec["hits"][0], "每条命中要带 fallback 标志"

    # --- 模拟返回同语义：严格/宽松都能真实触发 ---
    src = WebSource(ISLAND)
    strict = simulate.post(src, {"query": "unity-mcp", "limit": 5})
    assert strict["mode"] == "strict", f"短词应严格命中，实际 {strict['mode']}"
    assert all(not h["fallback"] for h in strict["hits"])
    long_q = ("安装 unity-mcp adb-debugger UPM 包到目标 Unity 工程，"
              "Tools 安装脚本 install，package 复制，manifest.json 嵌入包")
    broad = simulate.post(src, {"query": long_q, "limit": 8})
    assert broad["mode"] == "fallback", f"长查询应走宽泛兜底，实际 {broad['mode']}"
    assert any(h["fallback"] for h in broad["hits"])

    # --- 两个页面都要显示模式标签 ---
    recall_html = live.retrieval_live_html()
    assert "modeTag(" in recall_html and "mode-fallback" in recall_html
    assert "检索模式" in recall_html
    js = (Path(__file__).resolve().parents[1]
          / "src/humanity_memory/webtool/static/views.js").read_text(encoding="utf-8")
    assert "function modeTag(" in js and "modeTag(d)" in js


@needs_island
def test_search_test_loads_vec_extension() -> None:
    """长查询的纯向量命中必须能复现 recall 历史 —— vec0 扩展必须在只读连接上加载。

    回归：曾因用 __new__ 绕开 open_db() 而漏加载 vec0，导致读 episodes_vec 报
    "no such module: vec0"，长查询（词法兜不住）返回 0 命中，但 recall 历史有记录。
    """
    src = WebSource(ISLAND)
    q = ("安装 unity-mcp adb-debugger UPM 包到目标 Unity 工程，"
         "Tools 安装脚本 install，package 复制，manifest.json 嵌入包")
    result = simulate.post(src, {"query": q, "limit": 8})
    assert result["ok"] is True
    ids = {h["id"] for h in result["hits"]}
    # 这条历史记录靠纯向量命中（vec_sim≈0.79，lex=None），必须能被模拟复现
    assert "e_672c5087c6e4" in ids, f"长查询的向量命中丢失，实际命中：{ids}"
    hit = next(h for h in result["hits"] if h["id"] == "e_672c5087c6e4")
    assert hit["vec_sim"] is not None and hit["vec_sim"] > 0.7


def test_search_test_condition_and_scope(lib) -> None:
    """指定检索条件（严格/宽松）与范围（记忆/遗忘）按语义生效，且全程只读。

    默认 = 严格不够再宽松、记忆找不到再翻遗忘；限定后不跨方法/区域补结果，
    找不到就返回空。遗忘层只模拟命中，不能写复活计数。
    """
    store, libdir = lib
    live = store.write_memory("橙子日落 观测记录", allow_duplicate=True)
    dead = store.write_memory("香蕉月食 夜间记录", kind="episode", allow_duplicate=True)
    # 把经历压到遗忘层（0 级），它就不该再出现在常规视野
    store.workspace_conn.execute("UPDATE episodes SET forget_level = 0 WHERE id = ?", (str(dead.id),))
    store.workspace_conn.commit()
    # 临时库没有向量（离线环境不下载模型），maxpool 拿向量相似度做锚会恒为 0；
    # 用 rrf 才能在纯词面数据上验证「仅宽松」确实绕过了严格层。
    (libdir / "memory.toml").write_text('[search]\nfallback_mode = "rrf"\n', encoding="utf-8")

    def snap() -> tuple:
        con = sqlite3.connect(
            "file:" + str(libdir / "workspace.db").replace("\\", "/") + "?mode=ro", uri=True
        )
        rows = con.execute(
            "SELECT id, forget_level, activity FROM knowledge UNION ALL "
            "SELECT id, forget_level, activity FROM episodes ORDER BY id"
        ).fetchall()
        revive = con.execute("SELECT id, revive_hits FROM episodes ORDER BY id").fetchall()
        con.close()
        logs = sorted(str(p) for p in (libdir / "retrieval").glob("*.jsonl"))
        return rows, revive, logs

    before = snap()

    def run(q: str, **kw) -> dict:
        return simulate.post(WebSource(libdir), {"query": q, "limit": 8, **kw})

    # 仅严格 + 仅记忆：短词严格命中；严格找不到时不许跨层去遗忘层兜
    strict = run("橙子日落", condition="strict", scope="memory")
    assert [h["id"] for h in strict["hits"]] == [live.id]
    assert strict["mode"] == "strict" and strict["deep"] is False
    assert all(not h["fallback"] and not h["forgotten"] for h in strict["hits"])
    assert run("香蕉月食", condition="strict", scope="memory")["hits"] == []

    # 仅遗忘：翻 0 级、标 forgotten，且不复活；仅记忆看不到它
    dead_hit = run("香蕉月食", scope="forgotten")
    assert [h["id"] for h in dead_hit["hits"]] == [dead.id]
    assert dead_hit["hits"][0]["forgotten"] is True
    assert dead_hit["deep"] is True
    assert run("香蕉月食", scope="memory")["hits"] == []

    # 默认范围：常规找不到 → 按 recall 的判据翻遗忘层
    default_deep = run("香蕉月食")
    assert [h["id"] for h in default_deep["hits"]] == [dead.id]
    assert default_deep["deep"] is True and default_deep["condition"] == "default"

    # 仅严格 vs 仅宽松：长查询严格覆盖不到，宽松能拆词捞回；限定后不许再兜底
    long_q = "橙子日落 无关词甲乙 无关词丙丁"
    assert run(long_q, condition="strict", scope="memory")["hits"] == []
    broad = run(long_q, condition="broad", scope="memory")
    assert [h["id"] for h in broad["hits"]] == [live.id]
    assert broad["mode"] == "fallback" and broad["hits"][0]["fallback"] is True
    assert broad["condition"] == "broad" and broad["deep"] is False

    # 非法枚举要有明确错误，而不是悄悄退回默认
    bad = run("橙子日落", condition="未知")
    assert bad["ok"] is False and bad["code"] == "bad_param"

    assert snap() == before, "指定方法检索写库或写了检索日志"

    js = (Path(__file__).resolve().parents[1]
          / "src/humanity_memory/webtool/static/views.js").read_text(encoding="utf-8")
    for needle in ("按照指定方法检索", "检索条件", "检索范围", "仅严格", "仅宽松", "仅记忆", "仅遗忘"):
        assert needle in js, f"前端缺少选项：{needle}"


# ---------------------------------------------------------------- 2. 空库优雅


@needs_lilith
def test_empty_library_all_views_return_empty() -> None:
    """没有 reports/retrieval 目录的库，各视图返回空结构而不是抛异常。"""
    src = WebSource(LILITH)
    assert src.has_retrieval() is False
    assert src.has_judge() is False
    assert recall_view.get(src)["ok"] is True
    assert recall_view.get(src)["records"] == []
    assert review.get(src)["days"] == []
    assert memory_state.get(src)["ok"] is True


# ---------------------------------------------------------------- 3. 中文路径


def test_chinese_and_space_path(tmp_path: Path) -> None:
    """库目录含中文与空格时，只读取数正常（现场建库，避免复制漏掉 WAL）。"""
    home = tmp_path / "home 中文"
    home.mkdir()
    proj = tmp_path / "项目 目录"
    ws = proj / ".ai_memory"
    ws.mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    try:
        store.write_memory("中文路径测试记忆", importance=0.5)
    finally:
        store.close()
    src = WebSource(ws)  # 目录名带空格，路径含中文
    s = src.session()
    assert s["ok"] is True
    assert s["node_count"] >= 1
    conn = src.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0] >= 1
    finally:
        conn.close()


# ---------------------------------------------------------------- 4. 复盘 diff 口径


def _write_snapshot(judge_dir: Path, day: str, *, nodes: list, items: list,
                    dry: bool = False, gen_ms: int = 0) -> None:
    """造一份 judge 快照 JSON（文件名 YYYYMMDD-HHMMSS）。"""
    judge_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": gen_ms,
        "dry_run": dry,
        "due": len(items),
        "settled": len(items),
        "total_nodes": len(nodes),
        "items": items,
        "nodes": nodes,
    }
    stamp = "20261119" if day == "2026-11-19" else "20261120"
    suffix = "-dryrun" if dry else ""
    (judge_dir / f"{stamp}-100000{suffix}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_review_groups_by_day_and_diffs(lib) -> None:
    """按天分组 + 相邻日 diff 按 id；dryrun 不参与 diff；items=[] 优雅。"""
    store, libdir = lib
    src = WebSource(libdir)
    jd = src.judge_dir

    n19 = [{"id": "a", "kind": "experience", "activity": 1.0},
           {"id": "b", "kind": "episode", "activity": 2.0}]
    n20 = [{"id": "a", "kind": "experience", "activity": 1.5},   # +0.5
           {"id": "c", "kind": "experience", "activity": 3.0}]   # 新增，不进 diff
    _write_snapshot(jd, "2026-11-19", nodes=n19, items=[], gen_ms=1)
    _write_snapshot(jd, "2026-11-20", nodes=n20,
                    items=[{"id": "a", "kind": "experience", "from": 1, "to": 2,
                            "activity": 1.4, "action": "up", "reason": "测试"}],
                    gen_ms=2)

    days = review.get(src)["days"]
    assert [d["date"] for d in days] == ["2026-11-20", "2026-11-19"]
    d20 = days[0]
    assert d20["changes"][0]["activity"] == 1.4      # 裁定那一刻的活跃度
    delta_a = next(x for x in d20["activity_deltas"] if x["id"] == "a")
    assert delta_a["delta"] == 0.5 and delta_a["prev"] == 1.0
    assert all(x["id"] != "c" for x in d20["activity_deltas"])  # 新增不进 diff
    assert days[1]["changes"] == [] and days[1]["activity_deltas"] == []  # items=[] 优雅


def test_review_dryrun_not_baseline(lib) -> None:
    """前一天是 dryrun 时，后一天的 diff 不应拿它当基准。"""
    store, libdir = lib
    src = WebSource(libdir)
    jd = src.judge_dir
    _write_snapshot(jd, "2026-11-19",
                    nodes=[{"id": "a", "activity": 1.0}], items=[], dry=True, gen_ms=1)
    _write_snapshot(jd, "2026-11-20",
                    nodes=[{"id": "a", "activity": 9.0}], items=[], dry=False, gen_ms=2)
    days = review.get(src)["days"]
    assert days[0]["dry"] is False
    assert days[0]["activity_deltas"] == [], "dryrun 被当成了 diff 基准"


@needs_island
def test_review_on_real_library() -> None:
    """真实库上复盘记录能按天翻，结构完整。"""
    d = review.get(WebSource(ISLAND))
    assert d["ok"] is True
    assert len(d["days"]) >= 1
    for day in d["days"]:
        for key in ("date", "changes", "activity_deltas", "added", "replaced", "deduped"):
            assert key in day


# ---------------------------------------------------------------- 5. 倒计时判据


@needs_island
def test_memory_countdown_matches_is_due() -> None:
    """记忆现状的 due_code 与 lifecycle.is_due 全量一致。"""
    src = WebSource(ISLAND)
    d = memory_state.get(src)
    now = d["meta"]["now"]
    conn = src.connect()
    try:
        mismatch = 0
        checked = 0
        for n in d["nodes"]:
            table = "knowledge" if n["kind"] == "experience" else "episodes"
            row = conn.execute(
                f"SELECT forget_level,period_start FROM {table} WHERE id=?", (n["id"],)
            ).fetchone()
            if not row:
                continue
            expected = src.levels.is_due(
                int(row["forget_level"] or 0), row["period_start"], now, period_kind(n["kind"])
            )
            checked += 1
            if (n["due_code"] == "due") != expected:
                mismatch += 1
        assert checked > 0
        assert mismatch == 0, f"{mismatch}/{checked} 条倒计时判据与 is_due 不一致"
    finally:
        conn.close()


def test_memory_daily_activity_uses_full_period(lib) -> None:
    """日均活跃度 = 总活跃度 ÷ 本档完整周期天数，与 period_start / 流逝时间无关。"""
    store, library_dir = lib
    src = WebSource(library_dir)

    now = int(time.time() * 1000)
    a = store.write_memory("日均测试：两天攒 8 点活跃度")
    b = store.write_memory("日均测试：尚未开始计时")
    conn = store.workspace_conn
    conn.execute(
        "UPDATE knowledge SET activity=8.0, period_start=? WHERE id=?",
        (now - 2 * DAY_MS, a.id),
    )
    conn.execute(
        "UPDATE knowledge SET activity=8.0, period_start=NULL WHERE id=?", (b.id,)
    )
    conn.commit()

    nodes = {n["id"]: n for n in memory_state.get(src)["nodes"]}
    # 分母取该节点实际档位的周期，不写死等级：落库默认档由配置决定
    level = nodes[a.id]["level"]
    period_days = src.levels.period_days(level, "experience")
    assert period_days and period_days > 0
    expected = pytest.approx(8.0 / period_days, abs=0.01)
    assert nodes[a.id]["activity"] == 8.0
    assert nodes[a.id]["activity_daily"] == expected
    assert nodes[b.id]["activity_daily"] == expected, "period_start 为空也照常按周期折算"

    # 遗忘层没有周期（0 级不写周期）→ 无法折算，显示「—」
    conn.execute("UPDATE knowledge SET forget_level=0 WHERE id=?", (b.id,))
    conn.commit()
    nodes = {n["id"]: n for n in memory_state.get(src)["nodes"]}
    assert nodes[b.id]["activity_daily"] is None


def test_memory_state_includes_logs_without_rating(lib) -> None:
    """原始日志进记忆现状，但不参与遗忘裁定：活跃度 / 等级 / 倒计时一律 None。"""
    store, library_dir = lib
    src = WebSource(library_dir)
    at = int(time.time() * 1000)
    log_id = "log_memory_state_1"
    conn = store.workspace_conn
    conn.execute(
        "INSERT INTO logs(id, at, day, content, importance, access_count) "
        "VALUES (?,?,?,?,?,?)",
        (log_id, at, "2026-12-04", "一条原始日志的正文", 0.85, 7),
    )
    conn.commit()

    data = memory_state.get(src)
    nodes = {n["id"]: n for n in data["nodes"]}
    assert log_id in nodes, "日志应该出现在记忆现状里"
    log = nodes[log_id]
    assert log["kind"] == "log"
    assert log["has_level"] is False
    assert log["level"] is None
    assert log["activity"] is None
    assert log["activity_daily"] is None
    assert log["due_code"] == "unjudged", "日志不能落进遗忘层或未计时"
    assert log["due_label"] == "原始日志·不裁定"
    assert log["remain_ms"] is None and log["next_judge_ms"] is None
    assert log["up"] is None and log["down"] is None and log["period_days"] is None
    assert log["predict"]["action"] == "hold"
    assert log["importance"] == pytest.approx(0.85)
    assert log["access_count"] == 7
    assert log["logged_at"] == at
    assert log["content"] == "一条原始日志的正文"
    # 日志沉底：后端排序键给 -1，任何等级都排它前面
    assert data["nodes"][-1]["id"] == log_id

    # 右栏正文反查走 /api/item，logs 表已在 reports 的覆盖范围内
    assert items.get(src, log_id)["items"][log_id]["content"] == "一条原始日志的正文"


def test_memory_state_content_is_full_text(lib) -> None:
    """记忆现状下发正文全文：超过旧的 80 字摘要也不截断，换行保留。"""
    import uuid

    store, library_dir = lib
    src = WebSource(library_dir)
    text = "全文回归-" + uuid.uuid4().hex + "\n" + "正文" * 100 + "\n末行"
    exp = store.write_memory(text, importance=0.5)
    nodes = {n["id"]: n for n in memory_state.get(src)["nodes"]}
    assert nodes[str(exp.id)]["content"] == text, "正文必须整段下发，不能截成摘要"


def test_review_dedup_audit_fields(lib) -> None:
    """去重合并带出被合并内容、得分条目、相似度与阈值；老事件优雅降级。"""
    store, library_dir = lib
    src = WebSource(library_dir)
    jd = src.judge_dir
    jd.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d")
    (jd / f"{stamp}-100000.json").write_text(
        json.dumps({"generated_at": 1, "nodes": [], "items": []}),
        encoding="utf-8",
    )
    at = int(time.time() * 1000)
    conn = store.workspace_conn
    conn.execute(
        "INSERT INTO memory_events(at, table_name, item_id, event, from_value,"
        " to_value, delta, reason, meta) VALUES (?, 'knowledge', 'x_kept', 'dedup',"
        " 'write', 'reinforced', 0.3, ?, ?)",
        (
            at,
            "重复录入已拦下（相似度 0.930，补偿 0.300）：被合并的新结论",
            json.dumps(
                {
                    "source_content": "被合并的新结论全文",
                    "source_kind": "write",
                    "match": "vector",
                    "similarity": 0.93,
                    "dup_floor": 0.9,
                    "bonus_floor": 0.3,
                    "inherited": 0.0,
                },
                ensure_ascii=False,
            ),
        ),
    )
    conn.execute(
        "INSERT INTO memory_events(at, table_name, item_id, event, from_value,"
        " to_value, delta, reason) VALUES (?, 'knowledge', 'x_legacy', 'dedup',"
        " 'write', 'reinforced', 0.3, ?)",
        (at, "重复录入已拦下（相似度 0.870，补偿 0.300）：老事件"),
    )
    conn.commit()

    day = next(d for d in review.get(src)["days"] if d["date"] == time.strftime("%Y-%m-%d"))
    by_id = {x["item_id"]: x for x in day["deduped"]}

    new = by_id["x_kept"]
    assert new["source_content"] == "被合并的新结论全文"
    assert new["summary"] == "被合并的新结论全文"
    assert new["similarity"] == pytest.approx(0.93)
    assert new["floor"] == pytest.approx(0.9)
    assert new["bonus_floor"] == pytest.approx(0.3)
    assert new["match"] == "vector"
    assert new["source_kind"] == "write"
    assert new["delta"] == pytest.approx(0.3)

    old = by_id["x_legacy"]
    assert old["similarity"] == pytest.approx(0.87), "老事件从 reason 兜底解析相似度"
    assert old["floor"] is None and old["source_content"] == ""
    assert old["summary"] == "老事件"


# ---------------------------------------------------------------- 6. API 契约


@needs_island
def test_http_all_endpoints() -> None:
    """HTTP 后端所有端点可达，错误契约统一。"""
    import threading
    import urllib.request

    from humanity_memory.webtool.server import WebServer

    src = WebSource(ISLAND)
    srv = WebServer(("127.0.0.1", 0), src)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def get(path: str) -> dict:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
                return json.loads(r.read())

        assert get("/api/session")["ok"] is True
        libs = get("/api/libraries")
        assert libs["ok"] is True and libs["current"], "库清单必须自带当前库，前端才能回显下拉"
        assert any(item["label"] == libs["current"] for item in libs["libraries"])
        assert "starmap" in get("/api/status")
        assert get("/api/starmap")["ok"] is True
        assert get("/api/recall")["ok"] is True
        assert get("/api/review")["ok"] is True
        assert get("/api/memory")["ok"] is True
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/search-test",
            data=json.dumps({"query": "测试", "limit": 3}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            assert json.loads(r.read())["ok"] is True
        try:
            get("/api/nonexistent")
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_source_error_contract(tmp_path: Path) -> None:
    """定位失败返回统一错误契约（code + message + checklist）。"""
    from humanity_memory.webtool.datasource import SourceError

    e = SourceError("no_db", "库文件不存在", checklist=["检查路径"])
    d = e.to_dict()
    assert d == {"ok": False, "code": "no_db", "message": "库文件不存在", "checklist": ["检查路径"]}


# ---------------------------------------------------------------- 7. 老模板复用（实时页面）


def test_live_pages_reuse_full_render_logic() -> None:
    """星图/检索实时页 = 老模板全文 + async 取数，交互逻辑零裁剪。"""
    from humanity_memory.webtool import live

    star = live.starmap_live_html()
    recall = live.retrieval_live_html()

    # 老模板的交互标志必须在 —— 证明不是被简化版替换，而是原样复用
    assert "dragstart" not in star  # 老代码用 mousedown/mousemove，不游移
    for marker in ("addEventListener('mousemove'", "addEventListener('wheel'",
                   "requestAnimationFrame", "glowColor", "visible(e)"):
        assert marker in star, f"星图实时页缺少老交互逻辑：{marker}"
    for marker in ("renderStats()", "renderDiag()", "bindHotSort()",
                   "function detail(i)", "function hot()"):
        assert marker in recall, f"检索实时页缺少老逻辑：{marker}"

    # 数据注入点已换成 async fetch；老的内嵌注入不再出现
    assert 'fetch("/api/starmap"' in star
    assert 'fetch("/api/recall"' in recall
    assert "/*__DATA__*/" not in star and "/*__DATA__*/" not in recall
    # async 包装闭合正确（括号配对由 node --check 在 CI 侧兜底，这里查结构）
    assert star.count("(async()=>{") == 1 and "(async()=>{" in recall


# ---------------------------------------------------------------- 8. 前端选中态样式


def test_review_timeline_selection_highlight() -> None:
    """复盘记录左侧时间轴的选中态必须有可见高亮（曾漏定义 .item.on 样式）。"""
    root = Path(__file__).resolve().parents[1]
    html = (root / "src/humanity_memory/webtool/static/index.html").read_text(encoding="utf-8")
    js = (root / "src/humanity_memory/webtool/static/views.js").read_text(encoding="utf-8")

    # CSS 必须定义 .item.on 的可见样式；仅靠 JS 切类而无样式 => 选中不高亮
    css = html.replace(" ", "")
    assert ".item.on{" in css, "缺少 .item.on 选中态样式"
    assert "box-shadow:inset3px00var(--exp)" in css, "选中态缺少强调色标识"
    assert ".item:hover{" in css, "列表项缺少可点击的 hover 反馈"

    # review 渲染必须用 on 类标记选中项，并在点击时切换
    assert "i===reviewSel?' on':''" in js, "时间轴未按选中下标加 on 类"
    assert "classList.remove('on')" in js and "classList.add('on')" in js, "点击未切换 on 类"


def test_search_tab_initializes_and_api_has_timeout() -> None:
    """检索 tab 必须能初始化表单；api 必须有超时兜底，否则界面卡在"检索中"。"""
    root = Path(__file__).resolve().parents[1]
    html = (root / "src/humanity_memory/webtool/static/index.html").read_text(encoding="utf-8")

    # 曾经的 bug：refreshView 里 `if(name==='search') return;` 导致切 tab 时表单永不初始化
    assert "if(name==='search')return" not in html.replace(" ", ""), "refreshView 不能提前跳过 search"
    # 调度器是动态分发 window['render_'+name]，search 会命中 render_search
    assert "window['render_'+name]" in html, "调度器需动态分发到 render_<name>"

    # api 超时兜底：请求卡住时也要让按钮复位
    assert "AbortController" in html, "api 缺少 AbortController 超时"
    assert "25000" in html and "AbortError" in html, "api 缺少超时错误转换"


# ---------------------------------------------------------------- 10. 状态签名不抖动


def test_signature_stable_across_reads(tmp_path: Path) -> None:
    """只读取数不得改变签名（读 ≠ 数据变了）。

    回归：签名曾把 `workspace.db-shm` 算进去。WAL 的 shm 是共享内存索引，
    没有别的连接常驻时，只读连接每查一次都要重新登记 read mark，文件 mtime
    随之上涨 —— 于是「自己读一次」被判成「数据变了」：前端每 4s 一轮
    「重载 iframe → /api/starmap 读库 → 签名又变 → 再重载」，星图整页重算，
    视图缩放与拖拽位置每次被重置。

    这里必须**先关掉写入端的连接**再建 WebSource：有常驻写连接时 shm 的
    mtime 反而稳定（页已在映射里），那样测等于没测。关掉它复现的正是
    「单开观测台看库」的现场。
    """
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    try:
        store.write_memory("签名不抖动的被测记忆", importance=0.5)
    finally:
        store.close()

    src = WebSource(layout.library_dir)
    before = (src.sig_starmap(), src.sig_review())
    for _ in range(3):
        conn = src.connect()
        try:
            conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()
            conn.execute("SELECT COUNT(*) FROM episodes").fetchone()
        finally:
            conn.close()
    assert (src.sig_starmap(), src.sig_review()) == before, (
        "只读查询改变了签名：前端会把『自己在读』当成『数据变了』，陷入循环重载"
    )


def test_signature_changes_on_real_write(lib) -> None:
    """真实写入必须改变签名 —— 去掉 shm 不能顺手把「实时刷新」也修掉。"""
    store, libdir = lib
    src = WebSource(libdir)
    before = src.sig_starmap()
    store.write_memory("签名必须跟着真实写入变化", importance=0.5)
    assert src.sig_starmap() != before, "库真的变了签名却没变：前端将不再自动刷新"


# ---------------------------------------------------------------- 8. 库切换（不依赖启动参数）


def _make_lib(home: Path, base: Path, name: str) -> Path:
    """按真实布局造一个库（`<root>/.ai_memory/workspace.db`），返回库目录。"""
    proj = base / name
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    store = MemoryStore(cfg, resolve_layout(proj, home=cfg.home))
    store.close()
    return proj / ".ai_memory"


def test_library_pool_lists_registry_and_switches(tmp_path: Path, monkeypatch) -> None:
    """观测台脱离启动 target：registry 里的库就是下拉清单，切库只换当前观测对象。

    守三件：
    1. 清单按 registry 标签排序，且「登记了但目录不在」的库标成不可用而不是消失；
    2. 切库成功/失败都不破坏当前态（失败时仍是原来那个库）；
    3. 显式 target 只是一种额外条目，标签仍以 registry 为准。
    """
    from humanity_memory.webtool.datasource import SourceError
    from humanity_memory.webtool.libraries import LibraryNotFound, SourcePool

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HM_HOME", str(home))
    monkeypatch.setenv("HM_LIBRARIES", str(tmp_path / "no_libraries"))  # 隔离本机 .env

    alpha = _make_lib(home, tmp_path / "proj_a", "alpha")
    beta = _make_lib(home, tmp_path / "proj_b", "beta")
    ghost = tmp_path / "gone" / "ghost"
    (home / "registry.json").write_text(
        json.dumps({
            "version": 2,
            "salt": "0123456789abcdef",
            "libraries": {
                "alpha": {"path": str(alpha)},
                "beta": {"path": str(beta)},
                "ghost": {"path": str(ghost)},
            },
            "keys": {},
        }),
        encoding="utf-8",
    )

    pool = SourcePool()
    assert pool.current_label == "alpha", "默认应落在第一个可用的库（按标签排序）"
    labels = [e.label for e in pool.entries]
    assert labels == ["alpha", "beta", "ghost"]
    assert [e.ok for e in pool.entries] == [True, True, False]
    assert "库目录不存在" in (pool.entries[2].error or "")

    state = pool.switch(label="beta")
    assert state["current"] == "beta"
    assert pool.source.db == beta / "workspace.db"
    assert pool.source.session()["library"] == "beta"

    for bad in ("nope", "ghost"):  # 不在清单 / 登记了但打不开：都不许把当前库弄没
        with pytest.raises(LibraryNotFound if bad == "nope" else SourceError):
            pool.switch(label=bad)
        assert pool.current_label == "beta"

    # 显式 target：当成额外条目并入，标签按 registry 认（而不是目录名 proj_a）
    single = SourcePool(alpha)
    assert single.current_label == "alpha"
    assert [e.label for e in single.entries] == ["alpha", "beta", "ghost"]


# ---------------------------------------------------------------- 11. 悬停记忆 ID 显示正文


def test_item_contents_lookup(lib) -> None:
    """按 id 反查正文：拿得到、截断注明、查不到的如实缺失（不假装有内容）。"""
    from humanity_memory.reports import read_item_contents

    store, library_dir = lib
    exp = store.write_memory("中文 路径与空格的正文反查", importance=0.5)
    exp_id = str(exp.id)

    got = read_item_contents(library_dir / "workspace.db", [exp_id, "nope-missing"])
    assert exp_id in got
    assert got[exp_id]["kind"] == "experience"
    assert got[exp_id]["content"] == "中文 路径与空格的正文反查"
    assert "nope-missing" not in got, "查不到的 id 不能凭空造一条"

    # 截断必须注明原文字数，否则浮层里看到的像是全文
    short = read_item_contents(library_dir / "workspace.db", [exp_id], limit=4)
    assert short[exp_id]["content"].startswith("中文 路")
    assert "已截断" in short[exp_id]["content"]

    # 全量读（单文件报告内联用）
    assert exp_id in read_item_contents(library_dir / "workspace.db")


def test_item_api_endpoint(lib) -> None:
    """GET /api/item 返回 {items, ids, missing}，且只读。"""
    import threading
    import urllib.request

    from humanity_memory.webtool.server import WebServer

    store, library_dir = lib
    exp = store.write_memory("悬停浮层要显示的正文", importance=0.5)
    exp_id = str(exp.id)
    store.close()  # 先关写入端，观测台才是「单开只读」的现场

    src = WebSource(library_dir)
    srv = WebServer(("127.0.0.1", 0), src)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/item?ids={exp_id},gone-id", timeout=10
        ) as r:
            d = json.loads(r.read())
        assert d["ok"] is True
        assert d["items"][exp_id]["content"] == "悬停浮层要显示的正文"
        assert d["missing"] == ["gone-id"]
        # 没给 ids 时是空结构，不是 500
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/item", timeout=10) as r:
            assert json.loads(r.read()) == {"ok": True, "items": {}, "ids": [], "missing": []}
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_hover_tip_wired_on_recall_and_review_pages() -> None:
    """recall 历史 / 复盘记录的 id 列必须带 data-memid，浮层逻辑两边都在。"""
    from humanity_memory import retrieval_view
    from humanity_memory.webtool import live

    root = Path(__file__).resolve().parents[1]
    js = (root / "src/humanity_memory/webtool/static/views.js").read_text(encoding="utf-8")

    # 复盘记录：四张表的 id 列都走 memCell（= td.id + data-memid）
    assert "function memCell(" in js and "data-memid=" in js
    assert js.count("memCell(") >= 5, "复盘记录里的 id 列没全部挂上 data-memid"
    assert "bindMemTips(document.getElementById('reviewDetail'))" in js
    assert "bindMemTips(document.getElementById('recDetail'))" in js
    # 懒加载端点与缓存：同一 id 不重复请求（悬停浮层仍用这个 500 字截断的端点）
    assert "/api/item?ids=" in js and "memCache" in js
    # 记忆现状右栏直接渲染 /api/memory 下发的全文，不再走截断的 /api/item
    assert "esc(n.content||'（这条没有正文）')" in js

    # recall 历史（iframe 里的老模板）：详情表 id 列带 data-memid，浮层两级取数
    page = live.retrieval_live_html()
    assert 'data-memid=' in page
    assert "CONTENTS=DATA.contents" in page
    assert "'/api/item?ids='" in page and "bindTips()" in page

    # 单文件离线报告：正文在生成时内联，页面无需后端也能悬停
    html = retrieval_view.render_retrieval_html(
        [{"at": 1, "query": "q", "hits": [{"rank": 1, "id": "x_1", "kind": "experience"}]}],
        contents={"x_1": "内联正文"},
    )
    assert '"contents":{"x_1":"内联正文"}' in html


# ---------------------------------------------------------------- 12. 单实例 + 控制台 URL


def test_single_instance_guard_detects_live_server(lib, tmp_path: Path, monkeypatch) -> None:
    """锁被活实例占着时重复抢锁必须失败，并带回对方真实 URL；退出后锁自动清掉。"""
    import threading
    import urllib.request

    from humanity_memory.webtool import server as srvmod
    from humanity_memory.webtool import single_instance

    store, library_dir = lib
    lock = tmp_path / "analyze.lock"
    monkeypatch.setattr(single_instance, "lock_path", lambda: lock)

    srv = srvmod.WebServer(("127.0.0.1", 0), WebSource(library_dir))
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with single_instance.guard(url, port):
            info = single_instance.running_instance()
            assert info is not None
            assert info["url"] == url
            assert info["pid"] == os.getpid()
            with urllib.request.urlopen(url + "/api/status", timeout=5) as r:
                assert "starmap" in json.loads(r.read())

            with pytest.raises(single_instance.AlreadyRunning) as exc:
                with single_instance.guard("http://127.0.0.1:1", 1):
                    pytest.fail("已有活实例时不该拿到锁")
            assert exc.value.url == url
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)

    assert not lock.exists(), "退出后锁文件必须清掉，否则下次启动被误判成已有实例"
    assert single_instance.running_instance() is None


def test_single_instance_guard_clears_stale_lock(tmp_path: Path, monkeypatch) -> None:
    """崩溃残留的锁（指向打不通的地址）要能被下一次启动接管，不能永久锁死。"""
    from humanity_memory.webtool import single_instance

    lock = tmp_path / "analyze.lock"
    monkeypatch.setattr(single_instance, "lock_path", lambda: lock)
    lock.write_text(json.dumps({"url": "http://127.0.0.1:1", "pid": 999999}), encoding="utf-8")

    with single_instance.guard("http://127.0.0.1:8765", 8765):
        info = json.loads(lock.read_text(encoding="utf-8"))
        assert info["pid"] == os.getpid()
        assert info["url"] == "http://127.0.0.1:8765"
    assert not lock.exists()


def test_serve_already_running_prints_url_and_exits(monkeypatch, capsys) -> None:
    """重复启动时控制台给出在跑的网页路径，退出码 4，且不进入 bind/serve。"""
    from humanity_memory.webtool import server as srvmod

    seen: list = []
    monkeypatch.setattr(
        srvmod.single_instance,
        "running_instance",
        lambda *a, **k: {"url": "http://127.0.0.1:8123", "pid": 4242},
    )
    monkeypatch.setattr(srvmod, "SourcePool", lambda *a, **k: seen.append("pool"))
    monkeypatch.setattr(srvmod, "WebServer", lambda *a, **k: seen.append("server"))

    rc = srvmod.serve(port=9999, open_browser=False)
    out = capsys.readouterr().out

    assert rc == srvmod.ALREADY_RUNNING_EXIT
    assert "http://127.0.0.1:8123" in out
    assert "没有启动第二个进程" in out
    assert "记忆观测台已启动" not in out
    assert seen == [], "已有实例时不该建池、不该 bind"


def test_serve_prints_actual_url_and_releases_lock(lib, tmp_path: Path, monkeypatch, capsys) -> None:
    """控制台打印的是实际监听端口的 URL；退出后锁和 server 都收干净。"""
    from humanity_memory.webtool import server as srvmod
    from humanity_memory.webtool import single_instance

    store, library_dir = lib
    lock = tmp_path / "analyze.lock"
    monkeypatch.setattr(single_instance, "lock_path", lambda: lock)
    # 隔离本机可能真在跑的 8765，别让探活误判成已有实例
    monkeypatch.setattr(single_instance, "_probe", lambda url: False)
    opened: list[str] = []
    monkeypatch.setattr(srvmod.webbrowser, "open", lambda url: opened.append(url))

    class FakeServer:
        def __init__(self, addr, pool):
            assert addr == ("127.0.0.1", 0)
            self.server_address = ("127.0.0.1", 8765)  # 模拟 listen(0) 拿到的实际端口
            self.closed = False

        def serve_forever(self, poll_interval: float = 0.3) -> None:
            return

        def server_close(self) -> None:
            self.closed = True

    holder: list[FakeServer] = []
    real_webserver = srvmod.WebServer

    def make_fake(addr, pool):
        s = FakeServer(addr, pool)
        holder.append(s)
        return s

    monkeypatch.setattr(srvmod, "WebServer", make_fake)
    try:
        rc = srvmod.serve(library_dir, port=0, open_browser=True)
    finally:
        monkeypatch.setattr(srvmod, "WebServer", real_webserver)
    out = capsys.readouterr().out

    assert rc == 0
    assert "网页路径：http://127.0.0.1:8765" in out
    assert opened == ["http://127.0.0.1:8765"]
    assert holder and holder[0].closed
    assert not lock.exists()


def test_serve_auto_avoids_busy_port(lib, tmp_path: Path, monkeypatch, capsys) -> None:
    """起始端口被无关进程占着要自动顺延，并在控制台如实打印避让与实际 URL。"""
    from humanity_memory.webtool import server as srvmod
    from humanity_memory.webtool import single_instance

    store, library_dir = lib
    lock = tmp_path / "analyze.lock"
    monkeypatch.setattr(single_instance, "lock_path", lambda: lock)
    monkeypatch.setattr(single_instance, "_probe", lambda url: False)
    monkeypatch.setattr(srvmod.webbrowser, "open", lambda url: None)

    attempts: list[int] = []

    class FakeServer:
        def __init__(self, addr, pool):
            attempts.append(addr[1])
            if addr[1] == 8765:
                raise OSError("busy")
            self.server_address = addr
            self.closed = False

        def serve_forever(self, poll_interval: float = 0.3) -> None:
            return

        def server_close(self) -> None:
            self.closed = True

    monkeypatch.setattr(srvmod, "WebServer", FakeServer)
    rc = srvmod.serve(library_dir, port=8765, open_browser=False)
    out = capsys.readouterr().out

    assert rc == 0
    assert attempts == [8765, 8766]
    assert "端口 8765 被占用，已自动避让到 8766" in out
    assert "网页路径：http://127.0.0.1:8766" in out
    assert not lock.exists()


def test_serve_gives_up_after_port_tries(lib, tmp_path: Path, monkeypatch) -> None:
    """连续多个端口都被占时要明确报错，不许无限顺延。"""
    from humanity_memory.webtool.datasource import SourceError
    from humanity_memory.webtool import server as srvmod
    from humanity_memory.webtool import single_instance

    store, library_dir = lib
    monkeypatch.setattr(single_instance, "lock_path", lambda: tmp_path / "analyze.lock")
    monkeypatch.setattr(single_instance, "_probe", lambda url: False)
    monkeypatch.setattr(srvmod, "MAX_PORT_TRIES", 3)

    def always_busy(addr, pool):
        raise OSError("busy")

    monkeypatch.setattr(srvmod, "WebServer", always_busy)
    with pytest.raises(SourceError) as exc:
        srvmod.serve(library_dir, port=9000, open_browser=False)
    assert "停止避让" in str(exc.value)
    assert "--port" in str(exc.value)
