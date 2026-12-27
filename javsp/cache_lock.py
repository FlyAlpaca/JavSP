"""启动资源的跨进程互斥。锁文件保留在资源旁，关闭文件即可释放系统锁。"""

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
    import time
else:
    import fcntl


class CacheLockError(Exception):
    """无法获取资源锁，只允许复用已校验的缓存。"""


@contextmanager
def cache_lock(path: Path) -> Iterator[None]:
    """不同资源可独立更新；加锁后再检查版本，直到发布和分片清理结束。"""
    with ExitStack() as stack:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 等待中的进程可能已经打开此文件，不能在解锁时删除并重建它。
            lock_path = path.with_name(f".javsp-{path.name}.lock")
            try:
                lock = stack.enter_context(lock_path.open("a+b"))
            except PermissionError:
                if os.name == "nt":
                    raise
                # Linux 本地 flock 允许对其他 UID 创建的只读锁文件取得排他锁。
                lock = stack.enter_context(lock_path.open("rb"))
            if os.name == "nt":
                lock.seek(0)
                while True:
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except PermissionError:
                        time.sleep(0.1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        except OSError as error:
            raise CacheLockError(f"无法锁定缓存 {path}: {error}") from error
        yield
