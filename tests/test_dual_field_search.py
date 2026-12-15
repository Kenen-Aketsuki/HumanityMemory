"""情景描述与关键词双字段检索：两路各吃各的输入，空串回退旧行为。"""

from __future__ import annotations

from pathlib import Path

import pytest

from humanity_memory import Config, MemoryStore, resolve_layout


def _store(tmp_path: Path, *, dim: int = 8):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    proj = tmp_path / "proj"
    ws = proj / ".ai_memory"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": str(dim)})
    layout = resolve_layout(proj, home=cfg.home)
    return cfg, layout, MemoryStore(cfg, layout)


# ---------------------------------------------------------------- 回退兼容


def test_empty_keywords_falls_back_to_query(tmp_path: Path) -> None:
    """keywords 留空时，词面路回退用 query 切词 —— 老调用方行为不变。"""
    _, _, store = _store(tmp_path)
    try:
        store.write_memory("设施存档用总文件加模块分文件")
        a = store.search("设施存档", min_score=0.0, limit=10)
        b = store.search("设施存档", keywords="", min_score=0.0, limit=10)
        assert [h.item.id for h in a] == [h.item.id for h in b]
        assert [h.lexical_score for h in a] == [h.lexical_score for h in b]
    finally:
        store.close()


# ---------------------------------------------------------------- 两路分食


def test_keywords_drive_lexical_score_independently(tmp_path: Path) -> None:
    """词面分只由 keywords 决定：同一段情景描述，换关键词就换 lexical_score。"""
    _, _, store = _store(tmp_path)
    try:
        store.write_memory("设施存档用总文件加模块分文件")
        # 情景描述固定，关键词一个命中一个不命中
        hit = store.search(
            "随便一句情景", keywords="设施存档", min_score=0.0, limit=10
        )
        miss = store.search(
            "随便一句情景", keywords="完全无关词", min_score=0.0, limit=10
        )
        hit_lex = [h.lexical_score for h in hit if h.lexical_score is not None]
        miss_lex = [h.lexical_score for h in miss if h.lexical_score is not None]
        assert hit_lex, "关键词命中却没拿到词面分"
        assert not miss_lex, "关键词不命中却拿到了词面分"
    finally:
        store.close()


def test_context_still_feeds_vector_route(tmp_path: Path, monkeypatch) -> None:
    """参数分流：情景描述送进 embedder，关键词送进词面路，互不串味。

    测试环境没配向量服务，直接拦截两层函数看它们各收到什么。
    """
    _, _, store = _store(tmp_path)
    embedded: list[str] = []
    lex_queries: list[str] = []

    class FakeEmbedder:
        available = True

        def try_embed(self, texts):
            embedded.extend(texts)
            return [[0.1] * 8 for _ in texts]

        def close(self):
            pass

    real_search_spec = store._search_spec

    def spy_search_spec(conn, db, spec, lex_query, qvec, *args, **kwargs):
        lex_queries.append(lex_query)
        return real_search_spec(conn, db, spec, lex_query, qvec, *args, **kwargs)

    store.write_memory("设施存档用总文件加模块分文件")
    embedded.clear()  # 写入时也会 embed，下面的断言只看检索这一次
    monkeypatch.setattr(store, "embedder", FakeEmbedder())
    monkeypatch.setattr(store, "_search_spec", spy_search_spec)
    try:
        store.search("我是情景描述", keywords="设施存档", min_score=0.0, limit=10)
        assert embedded and all(t == "我是情景描述" for t in embedded), (
            f"embedder 收到的不是情景描述：{embedded}"
        )
        assert lex_queries and all(q == "设施存档" for q in lex_queries), (
            f"词面路收到的不是关键词：{lex_queries}"
        )
    finally:
        store.close()


def test_multi_keywords_space_separated_union(tmp_path: Path) -> None:
    """空格分隔多个词做并集：命中任意一个都给出词面分。"""
    _, _, store = _store(tmp_path)
    try:
        store.write_memory("设施存档用总文件加模块分文件")
        store.write_memory("ASMR 视频预览不自动播放")
        hits = store.search(
            "情景", keywords="存档 ASMR", min_score=0.0, limit=10
        )
        with_lex = {h.item.content for h in hits if h.lexical_score is not None}
        assert any("存档" in c for c in with_lex)
        assert any("ASMR" in c for c in with_lex)
    finally:
        store.close()


# ---------------------------------------------------------------- 工具层透传


def test_recall_and_search_accept_keywords(tmp_path: Path) -> None:
    """两个 store 入口都收 keywords 且不报错。"""
    _, _, store = _store(tmp_path)
    try:
        store.write_memory("设施存档绑定方式已确定")
        assert store.recall("情景", keywords="设施存档", limit=5)
        assert store.search("情景", keywords="设施存档", limit=5)
    finally:
        store.close()
