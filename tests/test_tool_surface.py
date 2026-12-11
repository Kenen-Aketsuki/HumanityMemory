"""工具面契约：检索入口唯一，方式与范围由程序自动决定。

`memory_deep_recall` 已合并进 `memory_recall`：底层 `store.deep_recall()`
保留为内部函数（由 `recall()` 在常规捞不到时自动调用），但 AI 面前
只剩一个召回工具，且入参里没有 deep / mode / scope 这类开关。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from humanity_memory.mcp_server import build_server


@pytest.fixture(scope="module")
def tools() -> list[Any]:
    server = build_server()
    listed = server.list_tools()
    if inspect.isawaitable(listed):
        listed = asyncio.run(listed)
    return list(listed)


def test_deep_recall_is_not_registered(tools: list[Any]) -> None:
    """旧工具从工具面移除；底层能力仍在，只是不再让 AI 手动选范围。"""
    names = {getattr(t, "name", "") for t in tools}
    assert "memory_deep_recall" not in names
    assert "memory_recall" in names


def test_promote_is_not_registered(tools: list[Any]) -> None:
    """跨项目共享改由多个工作区共用同一个库实现，提升工具已从工具面移除。"""
    names = {getattr(t, "name", "") for t in tools}
    assert "memory_promote" not in names


def test_recall_exposes_no_search_switches(tools: list[Any]) -> None:
    """调用方拿不到 deep / mode / scope —— 选哪层、怎么找是程序的事。"""
    tool = next(t for t in tools if getattr(t, "name", "") == "memory_recall")
    props = (getattr(tool, "input_schema", None) or {}).get("properties", {})
    assert set(props) == {"context", "kinds", "limit", "format"}
