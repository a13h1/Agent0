"""Exclusive non-blocking POSIX process lock protecting AgentO's local data directory (E3)."""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path

from agento.domain.errors import ProcessLockError


class DataDirectoryLock:
    """Holds an exclusive flock on `<data_dir>/agento.lock` for the process lifetime."""

    def __init__(self, data_dir: Path, filename: str = "agento.lock") -> None:
        self._lock_path = data_dir / filename
        self._fd: int | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        """Acquire exclusive non-blocking lock or raise ProcessLockError immediately."""
        if self._fd is not None:
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise ProcessLockError(
                    f"Another AgentO process is already running on {self._lock_path.parent} "
                    f"(lock held: {self._lock_path}). Stop the existing process before starting."
                ) from exc
            raise ProcessLockError(f"Failed to acquire lock {self._lock_path}: {exc}") from exc

        # Record owning PID for local diagnostics (informational only; flock is authoritative)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        self._fd = fd

    def release(self) -> None:
        """Release the lock cleanly on shutdown."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
