"""库级写锁 + 写入队列。

## 为什么不是 SQLite 自己的锁

WAL + `busy_timeout` 是**事务级**互斥：它保证一次事务写不坏库。但复盘
（`preview → apply → eliminate`）是跨多个事务的会话级流程，事务与事务之间的
缝隙里，另一个工作区的写入可以插进来 —— 数据没坏，但逻辑串了。

而且多个工作区可以通过 `bind existing(library=...)` 映射到同一个库，
每个工作区各有自己的 `MemoryStore` 进程，SQLite 那把锁不认识「同一次复盘」。

所以这一层是**会话级**的应用锁，作用域是**库目录**（不是工作区）。

## 契约

- 先到先得：`O_CREAT|O_EXCL` 原子占锁，谁先创建谁持有。
- 可重入：锁文件记 owner（`pid:thread:session`），同一 owner 再拿只递增计数；
  否则 `write_memory → write_experience` 这类嵌套调用会自己锁死自己。
- 后来者让位 + 补齐：拿不到锁不丢弃，写成队列文件；下一个持锁者拿到锁后
  先 FIFO 排空队列，再执行自己的写。
- 崩在锁里不会永久锁死：锁文件 mtime 超 `stale_seconds` 判死可接管。

## 边界（诚实说明）

这是**协作锁**：只有实现了这套协议的版本会遵守。不认这个锁的旧版本 /
直写 sqlite 的进程仍可绕过。真正的硬强制要文件系统权限（chmod / ACL），
那是部署层的事，不在这个模块里。

队列只收 append-only 操作（`log_append` / `memory_write` 且无 `invalidates`）：
`fact_write(invalidates=…)`、`archive` 这类有副作用的，重放两次语义会变，
一律拒绝入队，调用方应同步抢锁或报错。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

LOCK_NAME = "workspace.db.lock"
QUEUE_DIR = "write-queue"
APPLIED_DIR = "applied"
DEAD_DIR = "dead-letter"

DEFAULT_WAIT = 2.0
DEFAULT_STALE = 120.0
DEFAULT_REPLAY_TIMEOUT = 30.0
DEFAULT_MAX_ATTEMPTS = 3
_POLL = 0.05

#: 允许进队列的操作（append-only）
QUEUABLE_OPS = frozenset({"log_append", "memory_write"})


class LockBusy(RuntimeError):
    """拿不到锁，且已入队。"""


class QueueTimeout(RuntimeError):
    """入队后等回放超时。"""


class QueueRejected(ValueError):
    """操作不允许入队（有副作用）。"""


@dataclass(slots=True)
class LockInfo:
    owner: str
    pid: int
    thread: int
    session: str
    depth: int
    created_at: float
    updated_at: float

    def to_json(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "pid": self.pid,
            "thread": self.thread,
            "session": self.session,
            "depth": self.depth,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "LockInfo":
        return cls(
            owner=str(raw.get("owner", "")),
            pid=int(raw.get("pid", 0)),
            thread=int(raw.get("thread", 0)),
            session=str(raw.get("session", "")),
            depth=int(raw.get("depth", 1)),
            created_at=float(raw.get("created_at", 0.0)),
            updated_at=float(raw.get("updated_at", 0.0)),
        )


@dataclass(slots=True)
class QueueItem:
    op_id: str
    op: str
    payload: dict[str, Any]
    created_at: float
    attempts: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "op": self.op,
            "payload": self.payload,
            "created_at": self.created_at,
            "attempts": self.attempts,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "QueueItem":
        return cls(
            op_id=str(raw["op_id"]),
            op=str(raw["op"]),
            payload=dict(raw.get("payload") or {}),
            created_at=float(raw.get("created_at", 0.0)),
            attempts=int(raw.get("attempts", 0)),
        )


def _owner_token(session: str | None = None) -> str:
    token = session or uuid.uuid4().hex
    return f"{os.getpid()}:{threading.get_ident()}:{token}"


class LibraryLock:
    """一个库目录对应一把锁 + 一个写入队列。

    单例约定：一个 `MemoryStore` 持有一个实例。`session` 在实例存活期间固定，
    因此嵌套调用能识别出「还是我」。
    """

    def __init__(
        self,
        library_dir: Path | str,
        *,
        wait_seconds: float = DEFAULT_WAIT,
        stale_seconds: float = DEFAULT_STALE,
        replay_timeout: float = DEFAULT_REPLAY_TIMEOUT,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        session: str | None = None,
    ) -> None:
        self.root = Path(library_dir)
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.stale_seconds = max(1.0, float(stale_seconds))
        self.replay_timeout = max(0.0, float(replay_timeout))
        self.max_attempts = max(1, int(max_attempts))
        self.session = session or uuid.uuid4().hex
        # owner 按调用线程动态生成：同一实例被多线程共用时，线程 B 不能复用
        # 线程 A 的 owner token 把持锁当成自己的重入，否则互斥直接失效。
        self._depths: dict[str, int] = {}
        self._local_guard = threading.RLock()
        self._draining = False

    @property
    def _owner(self) -> str:
        return _owner_token(self.session)

    # ---------------------------------------------------------------- 路径

    @property
    def lock_path(self) -> Path:
        return self.root / LOCK_NAME

    @property
    def queue_dir(self) -> Path:
        return self.root / QUEUE_DIR

    def _applied_dir(self) -> Path:
        return self.queue_dir / APPLIED_DIR

    def _dead_dir(self) -> Path:
        return self.queue_dir / DEAD_DIR

    # ---------------------------------------------------------------- 占锁

    def _read_info(self) -> LockInfo | None:
        try:
            raw = json.loads(self.lock_path.read_text(encoding="utf-8"))
            return LockInfo.from_json(raw)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @staticmethod
    def _encode_info(info: LockInfo) -> bytes:
        return (
            json.dumps(info.to_json(), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")

    def _is_stale(self) -> bool:
        try:
            return (time.time() - self.lock_path.stat().st_mtime) > self.stale_seconds
        except OSError:
            return False

    def _clear_lock(self) -> None:
        try:
            self.lock_path.unlink()
        except OSError:
            pass

    def acquire(self, *, timeout: float | None = None) -> bool:
        """尝试拿锁。`timeout=None` 用实例默认值；0 = 只试一次。

        同一 owner 重入时只递增深度，不碰锁文件 mtime 之外的内容。
        """
        limit = self.wait_seconds if timeout is None else max(0.0, float(timeout))
        with self._local_guard:
            depth = self._depths.get(self._owner, 0)
            if depth > 0:
                self._depths[self._owner] = depth + 1
                return True

        deadline = time.monotonic() + limit
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                info = self._read_info()
                if info is not None and info.owner == self._owner:
                    # 同一 owner 但本地计数丢了（换了实例却复用 session）：按重入处理
                    with self._local_guard:
                        self._depths[self._owner] = info.depth + 1
                    return True
                if self._is_stale():
                    self._clear_lock()
                    continue
                if time.monotonic() >= deadline:
                    return False
                time.sleep(_POLL)
                continue
            try:
                now = time.time()
                info = LockInfo(
                    owner=self._owner,
                    pid=os.getpid(),
                    thread=threading.get_ident(),
                    session=self.session,
                    depth=1,
                    created_at=now,
                    updated_at=now,
                )
                # 直接写 fd：Windows 下不能 os.replace 一个仍被打开的独占文件。
                os.write(fd, self._encode_info(info))
            except OSError:
                self._clear_lock()
                raise
            finally:
                os.close(fd)
            with self._local_guard:
                self._depths[self._owner] = 1
            return True

    def release(self) -> None:
        """释放一层。深度归零才真正删锁文件。"""
        with self._local_guard:
            depth = self._depths.get(self._owner, 0)
            if depth <= 0:
                return
            if depth > 1:
                self._depths[self._owner] = depth - 1
                return
            self._depths[self._owner] = 0
        info = self._read_info()
        if info is not None and info.owner == self._owner:
            self._clear_lock()

    @contextmanager
    def held(self, *, timeout: float | None = None) -> Iterator[bool]:
        got = self.acquire(timeout=timeout)
        try:
            yield got
        finally:
            if got:
                self.release()

    # ---------------------------------------------------------------- 队列

    def queue_put(
        self,
        op: str,
        payload: dict[str, Any],
        *,
        op_id: str | None = None,
    ) -> str:
        """把一次写操作落盘成队列项，返回 op_id。

        只接受 append-only 操作；有副作用的直接拒绝，不留在队列里等重放。
        """
        if op not in QUEUABLE_OPS:
            raise QueueRejected(f"操作 {op!r} 不允许入队（只能 {sorted(QUEUABLE_OPS)}）")
        oid = op_id or uuid.uuid4().hex
        item = QueueItem(
            op_id=oid,
            op=op,
            payload=dict(payload),
            created_at=time.time(),
        )
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        target = self.queue_dir / f"{oid}.json"
        tmp = self.queue_dir / f"{oid}.{uuid.uuid4().hex}.tmp"
        tmp.write_text(
            json.dumps(item.to_json(), ensure_ascii=False) + "\n", encoding="utf-8"
        )
        os.replace(tmp, target)
        return oid

    def _queue_items(self) -> list[QueueItem]:
        try:
            files = sorted(self.queue_dir.glob("*.json"))
        except OSError:
            return []
        items: list[QueueItem] = []
        for path in files:
            try:
                items.append(QueueItem.from_json(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        items.sort(key=lambda i: (i.created_at, i.op_id))
        return items

    def _mark_applied(self, op_id: str, item_id: str | None = None) -> None:
        d = self._applied_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{op_id}.done").write_text(
            json.dumps(
                {"op_id": op_id, "item_id": item_id, "at": time.time()},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def applied_item_id(self, op_id: str) -> str | None:
        """回放完成后取回真实写入的条目 id（供调用方按 id 读回对象）。"""
        try:
            rec = json.loads((self._applied_dir() / f"{op_id}.done").read_text(encoding="utf-8"))
            return rec.get("item_id")
        except (OSError, ValueError):
            return None

    def is_applied(self, op_id: str) -> bool:
        return (self._applied_dir() / f"{op_id}.done").exists()

    def _to_dead(self, item: QueueItem, error: str) -> None:
        d = self._dead_dir()
        d.mkdir(parents=True, exist_ok=True)
        payload = item.to_json()
        payload["error"] = error
        payload["failed_at"] = time.time()
        (d / f"{item.op_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def drain_queue(
        self,
        replay: Callable[[str, dict[str, Any]], Any],
        *,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """FIFO 排空队列。调用方必须已经持锁。

        `replay(op, payload)` 是真正的写动作，由 store 注入；它内部若再次
        经过本锁的重入守卫是安全的。
        """
        if self._depths.get(self._owner, 0) <= 0:
            raise RuntimeError("排空队列必须先持有库锁")
        applied = 0
        failed = 0
        skipped = 0
        for n, item in enumerate(self._queue_items()):
            if limit is not None and n >= limit:
                break
            path = self.queue_dir / f"{item.op_id}.json"
            if self.is_applied(item.op_id):
                skipped += 1
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            try:
                written = replay(item.op, item.payload)
            except Exception as exc:  # noqa: BLE001 - 单条失败不能拖垮整队
                item.attempts += 1
                failed += 1
                if item.attempts >= self.max_attempts:
                    self._to_dead(item, f"{type(exc).__name__}: {exc}")
                    try:
                        path.unlink()
                    except OSError:
                        pass
                else:
                    path.write_text(
                        json.dumps(item.to_json(), ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                continue
            item_id = getattr(written, "id", None)
            self._mark_applied(item.op_id, item_id)
            applied += 1
            try:
                path.unlink()
            except OSError:
                pass
        return {"applied": applied, "failed": failed, "skipped": skipped}

    def wait_applied(self, op_id: str, *, timeout: float | None = None) -> bool:
        """等自己的队列项被别人回放掉。"""
        limit = self.replay_timeout if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + limit
        while True:
            if self.is_applied(op_id):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL)

    # ---------------------------------------------------------------- 状态

    def status(self) -> dict[str, Any]:
        info = self._read_info()
        return {
            "lock_path": str(self.lock_path),
            "held": info is not None,
            "owner": info.owner if info else None,
            "depth": info.depth if info else 0,
            "stale": bool(info is not None and self._is_stale()),
            "queued": len(self._queue_items()),
            "dead": len(list(self._dead_dir().glob("*.json"))) if self._dead_dir().is_dir() else 0,
        }
