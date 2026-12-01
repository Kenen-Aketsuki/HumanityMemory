"""库级写锁 + 写入队列的行为测试。"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from humanity_memory.locks import (
    LibraryLock,
    QueueRejected,
    QueueTimeout,
)


@pytest.fixture()
def lib(tmp_path: Path) -> Path:
    d = tmp_path / "libraries" / "island"
    d.mkdir(parents=True)
    return d


# ---------------------------------------------------------------- 互斥 / 重入


def test_exclusive_acquire_and_release(lib: Path) -> None:
    a = LibraryLock(lib, session="a", wait_seconds=0)
    b = LibraryLock(lib, session="b", wait_seconds=0)
    assert a.acquire() is True
    assert b.acquire() is False  # 后来者让位
    a.release()
    assert b.acquire() is True
    b.release()
    assert not a.lock_path.exists()


def test_reentrant_same_owner(lib: Path) -> None:
    lock = LibraryLock(lib, session="s", wait_seconds=0)
    assert lock.acquire() is True
    assert lock.acquire() is True  # 同 owner 重入
    lock.release()
    assert lock.lock_path.exists()  # 还有一层
    lock.release()
    assert not lock.lock_path.exists()


def test_different_threads_do_not_reenter(lib: Path) -> None:
    """同一实例被多线程共用：线程 B 不能把线程 A 的锁当自己的重入。"""
    lock = LibraryLock(lib, session="s", wait_seconds=0)
    got_b: list[bool] = []
    barrier = threading.Barrier(2)

    def thread_a() -> None:
        assert lock.acquire() is True
        barrier.wait()
        time.sleep(0.15)
        lock.release()

    def thread_b() -> None:
        barrier.wait()
        got_b.append(lock.acquire())

    ta = threading.Thread(target=thread_a)
    tb = threading.Thread(target=thread_b)
    ta.start()
    tb.start()
    ta.join()
    tb.join()
    assert got_b == [False]


def test_stale_lock_can_be_taken_over(lib: Path) -> None:
    holder = LibraryLock(lib, session="old", wait_seconds=0)
    assert holder.acquire() is True
    # 把 mtime 回拨到很久以前，模拟崩在锁里
    old = time.time() - 10_000
    os.utime(holder.lock_path, (old, old))
    taker = LibraryLock(lib, session="new", stale_seconds=120, wait_seconds=0)
    assert taker.acquire() is True
    taker.release()


def test_held_context_releases_on_exception(lib: Path) -> None:
    lock = LibraryLock(lib, session="s", wait_seconds=0)
    with pytest.raises(RuntimeError):
        with lock.held() as got:
            assert got
            raise RuntimeError("boom")
    assert not lock.lock_path.exists()


# ---------------------------------------------------------------- 队列


def test_queue_put_rejects_side_effects(lib: Path) -> None:
    lock = LibraryLock(lib, session="s")
    with pytest.raises(QueueRejected):
        lock.queue_put("fact_write", {"content": "x", "invalidates": "x_1"})


def test_drain_requires_lock(lib: Path) -> None:
    lock = LibraryLock(lib, session="s")
    with pytest.raises(RuntimeError):
        lock.drain_queue(lambda op, payload: None)


def test_fifo_drain_and_idempotent_replay(lib: Path) -> None:
    lock = LibraryLock(lib, session="s")
    seen: list[tuple[str, str]] = []

    def replay(op: str, payload: dict) -> object:
        seen.append((op, payload["v"]))
        return payload["v"]

    lock.queue_put("log_append", {"v": "1"}, op_id="o1")
    time.sleep(0.01)
    lock.queue_put("log_append", {"v": "2"}, op_id="o2")

    assert lock.acquire() is True
    report = lock.drain_queue(replay)
    lock.release()

    assert [v for _, v in seen] == ["1", "2"]
    assert report["applied"] == 2
    assert not list(lock.queue_dir.glob("*.json"))


def test_dedup_skips_applied(lib: Path) -> None:
    lock = LibraryLock(lib, session="s")
    calls: list[str] = []

    def replay(op: str, payload: dict) -> object:
        calls.append(payload["v"])
        return payload["v"]

    lock.queue_put("log_append", {"v": "x"}, op_id="same")
    assert lock.acquire() is True
    lock.drain_queue(replay)
    lock.release()

    # 同一个 op_id 再次入队，回放时按 applied 标记跳过
    lock.queue_put("log_append", {"v": "x"}, op_id="same")
    assert lock.acquire() is True
    report = lock.drain_queue(replay)
    lock.release()

    assert calls == ["x"]
    assert report["skipped"] == 1


def test_replay_failure_goes_to_dead_letter(lib: Path) -> None:
    lock = LibraryLock(lib, session="s", max_attempts=2)

    def replay(op: str, payload: dict) -> object:
        raise ValueError("bad payload")

    lock.queue_put("memory_write", {"v": "bad"}, op_id="bad1")
    for _ in range(2):
        assert lock.acquire() is True
        lock.drain_queue(replay)
        lock.release()
    assert (lock._dead_dir() / "bad1.json").exists()
    assert not (lock.queue_dir / "bad1.json").exists()


def test_wait_applied(lib: Path) -> None:
    lock = LibraryLock(lib, session="s")
    oid = lock.queue_put("log_append", {"v": "1"})
    assert lock.wait_applied(oid, timeout=0.1) is False
    assert lock.acquire() is True
    lock.drain_queue(lambda op, payload: payload["v"])
    lock.release()
    assert lock.wait_applied(oid, timeout=0.1) is True
    assert lock.applied_item_id(oid) is None  # 回放返回 str，无 .id


def test_status_reports_queue_and_dead(lib: Path) -> None:
    lock = LibraryLock(lib, session="s")
    lock.queue_put("log_append", {"v": "1"})
    st = lock.status()
    assert st["held"] is False
    assert st["queued"] == 1
    assert st["dead"] == 0


# ---------------------------------------------------------------- store 集成


def test_store_write_releases_lock(tmp_path: Path) -> None:
    """正常写入：锁用完即释放，不留 .lock 文件。"""
    from humanity_memory import Config, MemoryStore, resolve_layout

    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    try:
        item = store.write_memory("锁集成测试", tags=["test"])
        assert item.id.startswith("x_")
        assert not store.lock.lock_path.exists()
    finally:
        store.close()


def test_store_log_append_releases_lock(tmp_path: Path) -> None:
    from humanity_memory import Config, MemoryStore, resolve_layout

    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    try:
        entry = store.append_log("一条日志", tags=["test"])
        assert entry.id.startswith("l_")
        assert not store.lock.lock_path.exists()
    finally:
        store.close()


def test_queue_replay_returns_real_item(tmp_path: Path) -> None:
    """入队后由持锁者回放，调用方按 id 读回真实对象。"""
    from humanity_memory import Config, MemoryStore, resolve_layout

    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".ai_memory").mkdir(parents=True)
    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"})
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    try:
        # 模拟「抢不到锁 → 入队」
        payload = {"content": "排队写入", "tags": [], "kind": "experience"}
        oid = store.lock.queue_put("memory_write", payload)

        # 持锁者排空
        assert store.lock.acquire() is True
        store._drain_if_owned()
        store.lock.release()

        item_id = store.lock.applied_item_id(oid)
        assert item_id is not None
        assert store.get(item_id).content == "排队写入"
    finally:
        store.close()


def test_lock_disabled_behavior(tmp_path: Path) -> None:
    """库级 memory.toml 里 enabled=false 退回旧行为，不建锁文件。"""
    from humanity_memory import Config, MemoryStore, resolve_layout

    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    lib = proj / ".ai_memory"
    lib.mkdir(parents=True)
    (lib / "memory.toml").write_text("[lock]\nenabled = false\n", encoding="utf-8")

    cfg = Config.load({"HM_HOME": str(home), "HM_EMBED_DIM": "8"}, library_dir=lib)
    layout = resolve_layout(proj, home=cfg.home)
    store = MemoryStore(cfg, layout)
    try:
        assert store.lock_enabled is False
        item = store.write_memory("无锁写入")
        assert item.id.startswith("x_")
        assert not store.lock.lock_path.exists()
    finally:
        store.close()
