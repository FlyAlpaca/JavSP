"""Linux inotify 目录监听。只传递变更提示，实际候选始终由扫描器确认。"""

import ctypes
import errno
import logging
import os
import struct
import sys

from javsp.scan.file import SUB_EXTENSIONS

logger = logging.getLogger(__name__)

_ATTRIB, _CLOSE_WRITE = 0x04, 0x08
_MOVED_FROM, _MOVED_TO, _CREATE, _DELETE = 0x40, 0x80, 0x100, 0x200
_DELETE_SELF, _MOVE_SELF, _UNMOUNT = 0x400, 0x800, 0x2000
_OVERFLOW, _IGNORED, _ISDIR = 0x4000, 0x8000, 0x40000000
_ONLYDIR, _DONT_FOLLOW = 0x01000000, 0x02000000
_MASK = _ATTRIB | _CLOSE_WRITE | _MOVED_FROM | _MOVED_TO | _CREATE | _DELETE | _DELETE_SELF | _MOVE_SELF
_HEADER = struct.Struct("iIII")


class Watcher:
    def __init__(self, cfg):
        if sys.platform != "linux":
            raise OSError("常驻模式需要 Linux inotify")
        self.lib = ctypes.CDLL(None, use_errno=True)
        self.fd = self.lib.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "初始化 inotify 失败")
        self.limited = False
        self.watches = set()
        self.current = set()
        self.configure(cfg)

    def configure(self, cfg):
        self.extensions = {*cfg.scanner.filename_extensions, *SUB_EXTENSIONS, ".nfo"}
        self.periodic = bool(cfg.service.scan_interval)

    def fileno(self):
        return self.fd

    def close(self):
        os.close(self.fd)

    def add(self, path, *, missing_ok=False):
        wd = self.lib.inotify_add_watch(self.fd, os.fsencode(path), _MASK | _ONLYDIR | _DONT_FOLLOW)
        if wd < 0:
            code = ctypes.get_errno()
            if missing_ok and code in (errno.ENOENT, errno.ENOTDIR):
                return False
            if code == errno.ENOSPC and self.periodic:
                if not self.limited:
                    logger.warning("inotify 监听数量达到上限，未监听目录依靠周期扫描发现变化")
                    self.limited = True
                return True
            raise OSError(code, f"无法监听目录，{os.strerror(code)}", str(path))
        self.current.add(wd)
        self.watches.add(wd)
        return True

    def finish_scan(self):
        for wd in self.watches - self.current:
            self.lib.inotify_rm_watch(self.fd, wd)
            self.watches.discard(wd)
        self.current.clear()

    def changed(self):
        data = os.read(self.fd, 65536)
        offset = 0
        changed = False
        while offset < len(data):
            wd, mask, _, length = _HEADER.unpack_from(data, offset)
            offset += _HEADER.size
            name = os.fsdecode(data[offset:offset + length].rstrip(b"\0"))
            offset += length
            if mask & _OVERFLOW:
                logger.warning("inotify 事件队列溢出，重新扫描输入目录")
                changed = True
            elif mask & _IGNORED:
                self.watches.discard(wd)
            elif not name.startswith(".javsp-") and (
                mask & (_ISDIR | _MOVE_SELF | _DELETE_SELF | _UNMOUNT) or os.path.splitext(name)[1].lower() in self.extensions
            ):
                changed = True
        return changed
