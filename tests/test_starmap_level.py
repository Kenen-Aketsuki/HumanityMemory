"""星图点大小 = 遗忘等级（2026-11-17 改）。

原来是 `3 + importance × 8`，好处是一眼看出「哪条重要」，
坏处是它和记忆机制的实际驱动脱节 —— 等级才是决定「这条还能不能被翻出来」的东西，
而 importance 只在录入那一刻用一次。

这里钉住两件事：
1. 每个节点都带 `forget_level`，且来自库里而不是猜的；
2. 日志没有等级列，必须落到中性值 3 且显式标 `has_level=false` ——
   否则「日志没有等级」和「日志恰好是 3 级」在数据里分不开，
   tooltip 就会对着一条原始日志说「遗忘等级 L3」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from humanity_memory import Config, MemoryStore, resolve_layout
from humanity_memory import starmap


@pytest.fixture()
def store(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    s = MemoryStore(cfg, resolve_layout(proj, home=cfg.home))
    yield s
    s.close()


def _nodes(store: MemoryStore) -> dict[str, dict]:
    rows = starmap.read_nodes(store.workspace_conn)
    return {n["id"]: n for n in rows}


# ---------------------------------------------------------------- 后端字段


def test_nodes_carry_real_forget_level(store: MemoryStore) -> None:
    top = store.write_memory("顶档的经验", importance=0.9)
    store.workspace_conn.execute(
        "UPDATE knowledge SET forget_level = 5 WHERE id = ?", (top.id,)
    )
    low = store.write_memory("沉底的经验", importance=0.3)
    store.workspace_conn.execute(
        "UPDATE knowledge SET forget_level = 0 WHERE id = ?", (low.id,)
    )

    nodes = _nodes(store)

    assert nodes[top.id]["forget_level"] == 5
    assert nodes[top.id]["has_level"] is True
    assert nodes[low.id]["forget_level"] == 0, "0 级要如实给 0，不能被 `or` 兜成默认值"
    assert nodes[low.id]["has_level"] is True


def test_episode_level_is_read_too(store: MemoryStore) -> None:
    ep = store.write_episode("一条经历", importance=0.8)
    store.workspace_conn.execute(
        "UPDATE episodes SET forget_level = 2 WHERE id = ?", (ep.id,)
    )

    nodes = _nodes(store)
    assert nodes[ep.id]["forget_level"] == 2


def test_logs_get_neutral_level_but_are_marked(store: MemoryStore) -> None:
    """日志没有等级列：大小给中性 3，但要标 has_level=false，免得 tooltip 说谎。"""
    store.append_log("一条原始日志")

    node = next(n for n in _nodes(store).values() if n["kind"] == "log")

    assert node["forget_level"] == 3
    assert node["has_level"] is False


# ---------------------------------------------------------------- 前端断言


def test_body_size_is_importance_glow_is_level() -> None:
    """三个视觉通道各管一个维度，别互相顶替。

    这是硬编码在 HTML 模板里的，只能对着模板源码断言 —— 星图没有回归用例，
    改错了只有肉眼能发现，而肉眼恰好会被「所有样本都在同一档」骗过去。

    2026-11-17 二次修改后通道划分：大小 = importance、辉光颜色 = 活跃度、
    辉光透明度 = 遗忘等级。2026-12-02 三次修改：透明度改为按库内实际出现的最低/最高档
    归一（不再是配置的 0~顶档），半径同步；通道划分不变。
    """
    src = Path(starmap.__file__).read_text(encoding="utf-8")

    # 本体大小回到 importance（用户 2026-11-17 定：星星大小维持原样）
    assert "r:3+Math.min(9,Math.max(0,n.importance)*8)" in src, "本体半径由 importance 算"
    assert "n.forget_level||0))*2.3" not in src, "等级不该再决定本体大小"

    # 辉光透明度由遗忘等级算，且按量程归一（档数可变，不能写死 5）
    assert "0.02+ratio*0.375" in src, "辉光 alpha 必须随等级线性张开"
    assert "const LVMAX=" in src, "等级量程必须取自数据，不能写死档数"
    assert "const LVLO=" in src and "const LVHI=" in src, "辉光量程取库内实际档位"
    assert "levelRatio(n.forget_level||0)" in src, "节点按新量程归一"
    assert "Math.min(5,n.forget_level" not in src, "档数不能写死成 5"
    assert "ctx.fillStyle=n.gcol" in src, "辉光颜色必须走活跃度色标"
    assert "ctx.fillStyle=n.kind==='digest'?'#ffe08a':'#dbe8ff'" not in src, "辉光不该再是统一白蓝"

    # 三锚点必须是用户指定的那三个色，且颜色由 act01 决定
    assert "[0,[15,224,229]]" in src, "0 → #0FE0E5"
    assert "[.5,[246,222,20]]" in src, "0.5 → #F6DE14"
    assert "[1,[241,0,0]]" in src, "1 → #F10000"
    assert "gcol:n.kind==='digest'?'#ffe08a':(n.kind==='log'?LOG_GLOW:glowColor(n.act01||0))" in src
    assert "const LOG_GLOW='#8898ad'" in src, "原始日志的辉光固定灰，不去蹭色标通道"

    # 图例要分别说清三个通道，且顶档名不能写死
    assert "点大小 = 重要度 · 辉光颜色 = 活跃度 · 辉光透明度 = 遗忘等级" in src
    assert "L'+LVHI+' 最实" in src, "图例顶档要跟库内量程走"
    assert "原始日志（不参与等级）" in src


def test_glow_and_radius_span_the_observed_level_range() -> None:
    """辉光与半径都按**库内实际档位**归一，不再拿配置的 0~顶档当全尺寸。

    库里只落在 L7~L10 时，L7 就该是 0.02（近乎熄灭）、L10 是 0.395（最亮），
    亮度铺满整段，而不是全挤在 0.28~0.395 那一点。半径共用同一 ratio。
    """
    def ratio(level: int, lo: int, hi: int) -> float:
        return .5 if hi <= lo else max(0.0, min(1.0, (level - lo) / (hi - lo)))

    def glow(level: int, lo: int, hi: int) -> float:
        return 0.02 + ratio(level, lo, hi) * 0.375

    def halo(level: int, lo: int, hi: int) -> float:
        return 2.05 + ratio(level, lo, hi) * 0.65

    for lo, hi in ((0, 5), (0, 10), (7, 10), (2, 8)):
        assert glow(lo, lo, hi) == pytest.approx(0.02), "库内最低档近乎熄灭"
        assert glow(hi, lo, hi) == pytest.approx(0.395), "库内最高档最亮"
        assert glow(hi, lo, hi) / glow(lo, lo, hi) >= 10, "两端差一个数量级"
        gaps = [glow(lv + 1, lo, hi) - glow(lv, lo, hi) for lv in range(lo, hi)]
        assert min(gaps) == pytest.approx(0.375 / (hi - lo)), "等距铺满，不厚此薄彼"
        assert halo(lo, lo, hi) == pytest.approx(2.05)
        assert halo(hi, lo, hi) == pytest.approx(2.70)
        assert halo(hi, lo, hi) / halo(lo, lo, hi) > 1.3, "最高档的灯要明显更大"

    # 单档无从比较：中性 0.5，别让唯一的一档假扮「近乎熄灭」
    assert glow(5, 5, 5) == pytest.approx(0.02 + .5 * 0.375)
    assert halo(5, 5, 5) == pytest.approx(2.05 + .5 * 0.65)
