"""观测台单实例守卫：同一台机器（同一用户）只允许一个 analyze 后端。

锁文件只写在系统临时目录，**不进记忆库、不进库目录** —— 观测台对库的只读承诺
不能被这条进程约束破坏。锁里记的是 ``pid`` / ``url`` / ``port`` / ``started``。

判定「已有实例」不看 pid 是否还活着（pid 会复用），而是直接 GET
``<url>/api/status``：只有返回观测台自己的签名结构才算活；打不通或结构不对就当
崩溃残留，清掉锁重新抢。这样重复启动时能拿到**真实在跑的那个网页路径**，
而不是一句「端口被占用」。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

LOCK_NAME = "humanity-memory-analyze.lock"
PROBE_TIMEOUT = 1.0
_STATUS_KEYS = ("starmap", "recall", "review", "memory", "library")


class AlreadyRunning(Exception):
    """已有活着的观测台；``url`` 是对方在控制台打印过的网页路径。"""

    def __init__(self, url: str, pid: int | None = None) -> None:
        super().__init__(url)
        self.url = url
        self.pid = pid


def lock_path() -> Path:
    """锁文件位置（可被测试 monkeypatch）。系统 TEMP 通常是按用户隔离的。"""
    return Path(tempfile.gettempdir()) / LOCK_NAME


def _probe(url: str) -> bool:
    """探活：必须是本项目自己的 /api/status 结构，避免误把别的服务当观测台。"""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/status", timeout=PROBE_TIMEOUT) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - 网络/超时/坏 JSON 都算「没活着」
        return False
    return isinstance(data, dict) and all(k in data for k in _STATUS_KEYS)


def _read_lock(path: Path | None = None) -> dict[str, Any] | None:
    try:
        info = json.loads((path or lock_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or not isinstance(info.get("url"), str):
        return None
    return info


def running_instance(path: Path | None = None) -> dict[str, Any] | None:
    """返回正在运行的实例信息（含 url）；没有则返回 None。"""
    info = _read_lock(path)
    if info and _probe(info["url"]):
        return info
    return None


def _clear_stale(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


@contextmanager
def guard(url: str, port: int, *, path: Path | None = None) -> Iterator[None]:
    """抢全局锁直至退出；已有活实例时抛 :class:`AlreadyRunning`。

    ``port`` 可以不是实际监听端口（测试里传 0），但 ``url`` 必须是外部能访问的
    那个地址 —— 重复启动时打印的就是它。
    """
    target = path or lock_path()
    fd: int | None = None
    for _ in range(3):
        existing = running_instance(target)
        if existing:
            raise AlreadyRunning(existing["url"], existing.get("pid"))
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            # 锁在，但探活失败 = 上次崩在锁里；清掉重试，别把人永久锁死
            _clear_stale(target)
    if fd is None:
        raise RuntimeError(f"无法获取观测台单实例锁：{target}")

    try:
        payload = json.dumps(
            {"pid": os.getpid(), "url": url, "port": port, "started": int(time.time())},
            ensure_ascii=False,
        )
        os.write(fd, payload.encode("utf-8"))
        try:
            os.fsync(fd)
        except OSError:  # 某些文件系统不支持 fsync，不致命
            pass
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            target.unlink()
        except OSError:
            pass
