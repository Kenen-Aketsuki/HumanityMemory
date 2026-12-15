"""双路融合开关：weighted（分数加权）/ rrf（倒数排名融合）的边界行为。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from humanity_memory import Config, MemoryStore, resolve_layout


@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _env(tmp_path: Path, fuse_mode: str | None = None):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    proj = tmp_path / "proj"
    ws = proj / ".ai_memory"
    ws.mkdir(parents=True)
    env = {"HM_HOME": str(home), "HM_EMBED_DIM": "8"}
    if fuse_mode:
        env["HM_FUSE_MODE"] = fuse_mode
    cfg = Config.load(env)
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    return cfg, layout, store


# ---------------------------------------------------------------- 配置开关


def test_fuse_mode_defaults_to_weighted(tmp_path: Path) -> None:
    cfg, _, store = _env(tmp_path)
    try:
        assert cfg.fuse_mode == "weighted"
    finally:
        store.close()


def test_fuse_mode_reads_env(tmp_path: Path) -> None:
    cfg, _, store = _env(tmp_path, "RRF")
    try:
        assert cfg.fuse_mode == "rrf"  # 配置层做了 strip().lower()
    finally:
        store.close()


# ---------------------------------------------------------------- 排名辅助


def test_rank_by_relevance_ascending() -> None:
    """值越小越相关：距离 0.1 必须是第 1 名。"""
    ranks = MemoryStore._rank_by_relevance({1: 0.3, 2: 0.1, 3: 0.2})
    assert ranks == {2: 1, 3: 2, 1: 3}


# ---------------------------------------------------------------- RRF 数学性质


def test_rrf_single_route_matches_its_weight() -> None:
    """只有一路命中且排第一 → 分数恰等于该路权重，与 weighted 量级对齐。"""
    assert MemoryStore._fuse_rrf(1, {1: 1}, {}) == pytest.approx(0.70)
    assert MemoryStore._fuse_rrf(1, {}, {1: 1}) == pytest.approx(0.30)


def test_rrf_double_hit_beats_single_hit() -> None:
    """两路都命中必须加分 —— 这是拒绝「向量有结果就丢词面」的核心。"""
    both = MemoryStore._fuse_rrf(1, {1: 1}, {1: 1})
    vec_only = MemoryStore._fuse_rrf(1, {1: 1}, {})
    assert both > vec_only
    assert both == pytest.approx(1.0)


def test_rrf_penalizes_lower_rank() -> None:
    """同路内名次越靠后，分越低。"""
    first = MemoryStore._fuse_rrf(1, {1: 1}, {})
    tenth = MemoryStore._fuse_rrf(1, {1: 10}, {})
    assert 0 < tenth < first


def test_rrf_no_hit_is_zero() -> None:
    assert MemoryStore._fuse_rrf(42, {1: 1}, {2: 1}) == 0.0


# ---------------------------------------------------------------- 集成：走没走新分支


def test_rrf_mode_retrieval_differs_from_weighted(tmp_path: Path) -> None:
    """同一批数据，两种模式的相关性分不同 → 证明确实走了各自的融合分支。

    用显式 min_score=0.0 绕过门槛，专看 retrieval 字段。
    """
    cfg_w, _, store_w = _env(tmp_path / "w")
    cfg_r, _, store_r = _env(tmp_path / "r", "rrf")
    try:
        for store in (store_w, store_r):
            store.write_memory("阿波罗计划登月名单核对")
            store.write_memory("设施存档模块划分方式")
            store.append_log("排查阿波罗计划里的命名冲突")
        w = store_w.search("阿波罗计划", min_score=0.0, limit=10)
        r = store_r.search("阿波罗计划", min_score=0.0, limit=10)
        assert w and r
        assert any(
            abs(a.retrieval - b.retrieval) > 1e-9
            for a, b in zip(
                sorted(w, key=lambda h: h.item.id),
                sorted(r, key=lambda h: h.item.id),
                strict=True,
            )
        ), "两种融合模式算出了完全一样的分，开关没生效"
    finally:
        store_w.close()
        store_r.close()


def test_rrf_mode_lexical_hit_is_not_discarded(tmp_path: Path) -> None:
    """词面命中单独能把条目送进结果（weighted 单路词面 0.30 过不了默认门槛，
    这里用 min_score=0.0 只验证它拿到了非零分且排得上来）。"""
    _, _, store = _env(tmp_path, "rrf")
    try:
        store.write_memory("设施存档用总文件加模块分文件")
        hits = store.search("设施存档", min_score=0.0, limit=10)
        assert any(h.lexical_score is not None and h.retrieval > 0 for h in hits)
    finally:
        store.close()
