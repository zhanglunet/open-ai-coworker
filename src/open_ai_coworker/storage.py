"""状态文件的跨进程锁、原子写与访问权限（纯标准库）。

状态文件含群消息和审批记录，新建时只允许本账号读写（文件 0600、目录 0700），
不依赖部署者设置 umask。Windows 没有这套权限位，由系统的目录权限控制。

锁文件与状态文件同目录（如 drafts.json.lock），进程退出或崩溃时
由操作系统自动释放。锁不可重入：同一把锁不要嵌套获取。
"""
from __future__ import annotations

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def make_private_dir(path: str | Path) -> None:
    """建数据目录，只允许本账号访问；已有的目录不改。"""
    Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)


def private_opener(path, flags: int) -> int:
    """给 open(..., opener=) 用：新建的文件只允许本账号读写。"""
    return os.open(path, flags, 0o600)


def tighten(directory: str | Path, names: tuple[str, ...]) -> list[str]:
    """收紧旧版本留下的状态文件权限，返回需要提醒部署者的问题。

    只改列出的文件。目录可能是别处共用的，不擅自修改，只提醒。
    """
    directory = Path(directory)
    if os.name != "posix" or not directory.is_dir():
        return []
    problems = []
    for name in names:
        path = directory / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                path.chmod(mode & 0o700)
        except OSError as exc:
            problems.append(f"无法收紧 {path} 的权限：{exc.strerror}")
    if stat.S_IMODE(directory.stat().st_mode) & 0o077:
        problems.append(f"数据目录 {directory} 允许其他账号访问，请运行 chmod 700 收紧")
    return problems


def _acquire(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # 约 10 秒拿不到会抛错
            return
        except OSError:
            continue


def _release(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextmanager
def file_lock(path: str | Path, suffix: str = ".lock"):
    """对 path 对应的锁文件加独占锁，跨进程、跨线程互斥。"""
    path = Path(path)
    make_private_dir(path.parent)
    fd = os.open(path.with_name(path.name + suffix), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _acquire(fd)
        try:
            yield
        finally:
            _release(fd)
    finally:
        os.close(fd)


def write_json(path: str | Path, data) -> None:
    """先写临时文件再替换，读者不会看到半截内容。调用方须持锁。"""
    path = Path(path)
    make_private_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)  # 上次中断留下的，权限可能较宽
    with open(tmp, "w", encoding="utf-8", opener=private_opener) as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)
