#!/usr/bin/env python3
"""Cross-process locks for 个人音视频工作台.

Two independent scopes
----------------------
  root_lock(home)   short transaction: manifest read/modify/write + player
                    publish. Kept as short as possible; model inference is
                    deliberately OUTSIDE this lock.
  heavy_lock()      long-running model admission, one per user + machine.
                    Held from before a model is loaded until the child exits;
                    covers `add` / `batch` / `realign` across different --home.

Both use OS-level advisory locks on a dedicated lock file (POSIX flock,
Windows msvcrt.locking). The OS releases them when the process dies, so a
leftover lock FILE never means "busy" -- stale files are harmless. The lock
file is separate from the data file and is never shipped.
"""
from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path


class LockBusy(Exception):
    """Another heavy model job owns the admission slot right now."""


class LockTimeout(Exception):
    """Timed out waiting for a root transaction lock."""


@contextlib.contextmanager
def file_lock(path: Path, wait: float = 30.0):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    system = os.name
    acquired = False
    try:
        deadline = time.time() + max(0.0, wait)
        if system == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise LockTimeout("等待文件锁超时：%s" % path.name)
                    time.sleep(0.05)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.time() >= deadline:
                        raise LockTimeout("等待文件锁超时：%s" % path.name)
                    time.sleep(0.05)
        try:
            yield
        finally:
            if acquired:
                if system == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def root_lock(home: Path, wait: float = 30.0):
    """Short root-level transaction lock (manifest + player publish)."""
    return file_lock(Path(home) / ".workspace.lock", wait)


def heavy_scope() -> str:
    """One admission slot per user + machine, independent of --home."""
    import platform
    node = (platform.node() or "host").replace("/", "_").replace("\\", "_")
    return node[:40]


def heavy_lock(wait: float = 0.0):
    """Global heavy-job admission.

    wait=0 means fail-fast with a retryable `LockBusy`; set
    MEDIA_HEAVY_WAIT_SEC to queue briefly instead. Child processes inherit the
    parent's admission and must NOT take this lock again.
    """
    p = (Path.home() / ".personal-media-workspace" / "locks"
         / ("heavy-%s.lock" % heavy_scope()))
    return file_lock(p, wait)


@contextlib.contextmanager
def admitted(wait: float = 0.0):
    """Wrap heavy_lock and translate a fast failure into a clear message."""
    try:
        with heavy_lock(wait):
            yield
    except LockTimeout as exc:
        raise LockBusy(
            "已有另一个转写/对齐任务正在占用本机模型（%s）。"
            "请等它结束再运行，或稍后重试；不要同时启动第二个重任务。" % exc)
