"""记忆现状视图：当前全量记忆 + 实时"距下次裁定"倒计时。

数据源：库只读扫描 knowledge / episodes（设计文档 §6.2）。
不读快照（快照的 remaining_days 是裁定那一刻的切片，会过时），不裁定、不写库。

倒计时与 lifecycle.is_due 同判据：
    span_ms = LevelTable.period_ms(level, dimension)
    next_ms = period_start + span_ms
    remain_ms = next_ms - now
dimension 由 period_kind(kind) 决定（episode 快周期，其余慢周期）。

日均活跃度与倒计时共用同一份周期表，但口径不同：分母是**完整记忆周期**
（ LevelTable.period_days(level, dimension) ），不是 period_start 到现在的流逝时间。
刚落库的条目不会再因为「才过了几小时」而算出虚高的日均，也不随时间自己往下掉；
并且与升降线（配置日均 × 周期天数 → 周期总量）同尺，可直接对照。

原始日志（logs 表）也一并列出，但**不参与遗忘裁定**：它没有 activity /
forget_level / period_start 列，所以活跃度、日均、倒计时、升降线一律 None（前端
显示「—」），状态标「原始日志·不裁定」。可查的只有 importance / access_count /
录入时间。语义与星图对日志的处理一致（has_level=false），绝不误标成遗忘层。
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from ..lifecycle import period_kind
from .datasource import WebSource


def _daily_activity(activity: float, period_days: float | None) -> float | None:
    """日均活跃度 = 活跃度总量 ÷ 本档本维度的完整周期天数。

    分母只由等级表决定，与 period_start（上次清零时刻）无关：未计时的老条目
    照样能算出「本周期强度」。遗忘层 / 配置外档位没有周期，无法折算 → None
    （前端显示「—」）。
    """
    if not period_days or float(period_days) <= 0:
        return None
    return round(activity / float(period_days), 2)


def _due_state(level: int, period_start: int | None, kind: str, source: WebSource, now: int) -> dict[str, Any]:
    """算一条记忆的裁定状态。返回 {code, label, remain_ms, next_ms}。"""
    if level <= 0:
        return {"code": "forgotten", "label": "遗忘层·不裁定", "remain_ms": None, "next_ms": None}
    if not period_start:
        return {"code": "unstarted", "label": "未开始计时", "remain_ms": None, "next_ms": None}
    dim = period_kind(kind)
    span = source.levels.period_ms(level, dim)
    if span is None:
        return {"code": "no_period", "label": "该档无周期", "remain_ms": None, "next_ms": None}
    next_ms = int(period_start) + int(span)
    remain = next_ms - now
    if remain <= 0:
        return {"code": "due", "label": "已到期", "remain_ms": remain, "next_ms": next_ms}
    return {"code": "pending", "label": "待裁定", "remain_ms": remain, "next_ms": next_ms}


def _predict(source: WebSource, level: int, activity: float, kind: str) -> dict[str, Any]:
    """预计裁定结果：复用生命周期现成的 ``decide()``，不重写升降线判据。

    与真实裁定同一份代码，预测才不会漂。遗忘层 / 配置外档位显式交代，
    不假装能裁定。返回 {action, label, reason}。
    """
    if level <= 0:
        return {"action": "hold", "label": "遗忘层·不裁定", "reason": "遗忘层只能复活或删除"}
    dim = period_kind(kind)
    try:
        d = source.levels.decide(level, activity, dim)
    except ValueError:
        # 配置外的残留档位：decide 按契约抛 ValueError，这里转成可读的预测
        return {"action": "hold", "label": "配置外档位", "reason": "等级不在配置表里，裁定器拒绝"}
    if d.action == "up":
        label = f"预计升级 → L{d.level}"
    elif d.action == "down":
        label = f"预计降级 → L{d.level}"
    else:
        label = f"维持 L{level}"
    return {"action": d.action, "label": label, "reason": d.reason}


def get(source: WebSource) -> dict[str, Any]:
    now = int(time.time() * 1000)
    nodes: list[dict[str, Any]] = []
    conn = source.connect()
    try:
        for table, kind in (("knowledge", "experience"), ("episodes", "episode"), ("logs", "log")):
            is_log = kind == "log"
            try:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608
                sel = ["id", "content", "forget_level", "activity", "period_start"]
                if is_log:
                    # 日志没有等级/活跃度/周期，只有这些可查；与星图同一套字段
                    sel += ["importance", "access_count", "at"]
                sel = [c for c in sel if c in cols]
                rows = conn.execute(  # noqa: S608
                    f"SELECT {', '.join(sel)} FROM {table} WHERE archived_at IS NULL"
                    if "archived_at" in cols else f"SELECT {', '.join(sel)} FROM {table}"
                ).fetchall()
            except sqlite3.Error:
                continue
            for r in rows:
                keys = set(r.keys())
                if is_log:
                    # 日志没有等级机制：level / activity 都留 None，状态显式标
                    # 「不裁定」，绝不能落进 _due_state(0, ...) 被误标成遗忘层。
                    level = None
                    has_level = False
                    activity = None
                    start = None
                    state = {"code": "unjudged", "label": "原始日志·不裁定",
                             "remain_ms": None, "next_ms": None}
                    spec = None
                    dim = None
                    period_days = None
                    predict = {"action": "hold", "label": "不适用",
                               "reason": "原始日志不参与遗忘裁定"}
                else:
                    has_level = True
                    level = int(r["forget_level"] or 0) if "forget_level" in keys else 0
                    activity = float(r["activity"] or 0.0) if "activity" in keys else 0.0
                    start = r["period_start"] if "period_start" in keys else None
                    state = _due_state(level, start, kind, source, now)
                    spec = source.levels.spec(level)
                    dim = period_kind(kind)
                    period_days = spec.period_days(dim) if spec else None
                    predict = _predict(source, level, activity, kind)
                nodes.append(
                    {
                        "id": r["id"],
                        "kind": kind,
                        "has_level": has_level,
                        "level": level,
                        "activity": round(activity, 2) if activity is not None else None,
                        "activity_daily": _daily_activity(activity, period_days)
                                          if activity is not None else None,
                        # 正文全文下发，不在后端截断：右栏要显示完整文字，
                        # 换行也留着（前端 <pre> 会原样折行）。
                        "content": str(r["content"] or ""),
                        "period_start": start,
                        "next_judge_ms": state["next_ms"],
                        "remain_ms": state["remain_ms"],
                        "due_code": state["code"],
                        "due_label": state["label"],
                        # 日均配置 → 按本节点维度的周期折算成总量再下发
                        "up": spec.up_total(dim) if spec else None,
                        "down": spec.down_total(dim) if spec else None,
                        "period_days": period_days,
                        "predict": predict,
                        # 日志专属字段：没有活跃度，只能交代这三项
                        "importance": float(r["importance"] or 0.0)
                                      if is_log and "importance" in keys else None,
                        "access_count": int(r["access_count"] or 0)
                                        if is_log and "access_count" in keys else None,
                        "logged_at": r["at"] if is_log and "at" in keys else None,
                    }
                )
    finally:
        conn.close()

    # 日志没有 level / activity，排序键用 -1 / -1.0 让它们稳定沉底；
    # 前端也会按 kind 再兜一次底，两道保险。
    nodes.sort(key=lambda n: (n["level"] if n["level"] is not None else -1,
                              n["activity"] if n["activity"] is not None else -1.0),
               reverse=True)
    return {
        "ok": True,
        "nodes": nodes,
        "meta": {"levels": source.cfg.forget_levels, "now": now},
    }
