from __future__ import annotations

import os
import secrets
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def file_update_lock(path):
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(target.with_name(target.name + ".lock"), flags, 0o600), "rb+") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def update_env_keys(path, updates, *, writer, keep_existing=False):
    path = Path(path)
    if any("\r" in value or "\n" in value for value in updates.values()):
        raise ValueError("配置值不能包含换行")
    with file_update_lock(path):
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        values = dict(updates)
        result, seen = [], set()
        for line in lines:
            key, separator, old = line.partition("=")
            if not separator or key not in updates:
                result.append(line)
            elif key not in seen:
                if keep_existing and old.strip():
                    values[key] = old.strip()
                result.append(f"{key}={values[key]}")
                seen.add(key)
        result.extend(f"{key}={value}" for key, value in values.items() if key not in seen)
        if result != lines:
            writer(path, ("\n".join(result) + "\n").encode("utf-8"))
        os.environ.update(values)
        return values


def secure_atomic_write(path: Path, payload: bytes, mode: int = 0o600) -> None:
    """把完整字节内容安全地原子替换到目标路径。"""
    target = Path(path)
    temporary = target.with_name(f"{target.name}.{secrets.token_hex(16)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    fd: int | None = None
    created = False

    try:
        fd = os.open(temporary, flags, mode)
        created = True
        offset = 0
        while offset < len(payload):
            written = os.write(fd, payload[offset:])
            if written <= 0:
                raise OSError("os.write 未写入任何字节")
            offset += written
        os.fsync(fd)
        closing_fd = fd
        fd = None
        os.close(closing_fd)
        os.replace(temporary, target)
        created = False
        os.chmod(target, mode)
    except BaseException:
        if fd is not None:
            closing_fd = fd
            fd = None
            try:
                os.close(closing_fd)
            except OSError:
                pass
        if created:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError:
                pass
        raise
