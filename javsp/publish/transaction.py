"""文件事务、备份、逆序恢复及恢复清单。"""

import ctypes
import errno
import json
import logging
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


def _rename_new(source, target):
    """发布普通文件，原子拒绝已有目标；Linux 使用 RENAME_NOREPLACE。"""
    if os.name == "nt":
        # Windows 的 rename 原生拒绝已有目标。
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is not None:
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) == 0:
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(error, os.strerror(error), str(target))
    # 缺少不覆盖重命名的平台：link 原子拒绝已有目标，再删除源名称。
    expected = _stamp(source)
    os.link(source, target)
    _verified_stamp(source, expected)
    _verified_stamp(target, expected)
    os.unlink(source)


def _stamp(path):
    """lstat 同时识别替换、内容修改和符号链接；不存在返回 None。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _same_file(current, expected):
    # rename/link 会改变 ctime，核对身份、类型、大小及修改时间。
    return current is not None and expected is not None and current[:5] == expected[:5]


def _verified_stamp(path, expected):
    current = _stamp(path)
    if not _same_file(current, expected):
        raise OSError(f"文件在转移时已消失或被修改: {path}")
    return current


def _key(path):
    return os.path.normcase(os.path.abspath(path))


@dataclass
class _Entry:
    target: str
    source: str | None = None
    backup: str | None = None
    stamp: tuple | None = None
    backup_stamp: tuple | None = None
    installed: bool = False
    source_removed: bool = False
    hardlink: bool = False
    source_stamp: tuple | None = None
    incoming_stamp: tuple | None = None
    backup_origin_stamp: tuple | None = None


class RecoveryError(RuntimeError):
    """保留恢复目录，禁止随后任务继续覆盖可能需要恢复的路径。"""

    def __init__(self, cause, errors, paths):
        self.cause, self.paths = cause, paths
        super().__init__("输出失败且回滚不完整: " + "; ".join(errors) + " | 恢复清单: " + ", ".join(paths))


class FileTransaction:
    def __init__(self):
        self.entries: list[_Entry] = []
        self.workspaces: dict[str, str] = {}
        self.created_dirs: list[str] = []
        self.directory_stamps: dict[str, tuple] = {}

    def _guard_directory(self, directory, *, record=False):
        """只在正向转移时登记新目录，回滚时必须逐级匹配既有身份。"""
        directory = Path(os.path.abspath(directory))
        # 同目录的后续文件复用已登记的祖先。恢复时始终从根开始逐级检查。
        parents = (directory,)
        if not record or str(directory) not in self.directory_stamps:
            parents = (*reversed(directory.parents), directory)
        for parent in parents:
            key = str(parent)
            current = _stamp(parent)
            if current is None or not stat.S_ISDIR(current[2]):
                raise OSError(f"目录消失或不是普通目录: {parent}")
            if record:
                self.directory_stamps.setdefault(key, current[:3])
            if current[:3] != self.directory_stamps.get(key):
                raise OSError(f"文件所在目录已被替换: {parent}")

    def _guard(self, *paths, record=False):
        for directory in dict.fromkeys(Path(path).parent for path in paths if path):
            self._guard_directory(directory, record=record)

    def verify(self):
        """整片提交前复核全部已发布文件，返回用于批次清理的转移凭证。"""
        moved = {}
        for directory, expected in self.directory_stamps.items():
            current = _stamp(directory)
            if current is None or current[:3] != expected:
                raise OSError(f"文件所在目录已被替换: {directory}")
        for entry in self.entries:
            self.check(entry.target, entry.stamp)
            if entry.source:
                if entry.hardlink:
                    self.check(entry.source, entry.source_stamp)
                elif os.path.lexists(entry.source):
                    raise OSError(f"源路径重新出现: {entry.source}")
                moved[entry.target] = entry.stamp
        return moved

    def temp(self, target, suffix=""):
        parent = Path(target).parent
        while not parent.is_dir():
            if parent == parent.parent:
                raise OSError(f"找不到目标文件系统: {target}")
            parent = parent.parent
        key = str(parent)
        if key not in self.workspaces:
            self.workspaces[key] = tempfile.mkdtemp(prefix=".javsp-", dir=parent)
            self._guard_directory(self.workspaces[key], record=True)
        fd, path = tempfile.mkstemp(dir=self.workspaces[key], suffix=suffix)
        os.close(fd)
        return path

    def mkdir(self, parent):
        missing = []
        current = Path(parent)
        while not current.exists():
            missing.append(current)
            current = current.parent
        for path in reversed(missing):
            path.mkdir()
            self.created_dirs.append(str(path))

    @staticmethod
    def check(path, expected):
        if _stamp(path) != expected:
            raise OSError(f"文件在规划/准备后被修改: {path}")

    @staticmethod
    def _install(entry, source, *, link=False):
        try:
            if link:
                os.link(source, entry.target)
            else:
                _rename_new(source, entry.target)
        except FileExistsError:
            # 已明确发布失败，即使目标恰好是同一源文件的硬链接也不能由回滚删除。
            entry.incoming_stamp = None
            raise
        # 先登记系统调用成功，再核对发布前的文件身份。回滚时不能把外部替换当作本次写入。
        entry.installed = True
        entry.source_removed = not link and source == entry.source
        entry.stamp = _verified_stamp(entry.target, entry.incoming_stamp)

    def move(self, operation):
        self.check(operation.source, operation.source_stamp)
        if os.path.lexists(operation.target):
            raise FileExistsError(f"File exists: {operation.target}")
        self.mkdir(Path(operation.target).parent)
        self._guard(operation.source, operation.target, record=True)
        entry = _Entry(operation.target, operation.source, hardlink=operation.hardlink,
                       source_stamp=operation.source_stamp, incoming_stamp=operation.source_stamp)
        self.entries.append(entry)
        try:
            self._install(entry, operation.source, link=operation.hardlink)
        except OSError as error:
            if entry.installed or isinstance(error, FileExistsError):
                raise
            if operation.hardlink:
                if os.path.lexists(operation.target):
                    raise
                logger.warning(f"创建硬链接失败，回退为复制文件: '{operation.source}' -> '{operation.target}'")
            elif error.errno != errno.EXDEV:
                raise
        else:
            if operation.hardlink:
                entry.source_stamp = entry.stamp
                self.check(operation.source, entry.source_stamp)
            return
        staged = self.temp(operation.target)
        shutil.copy2(operation.source, staged)
        self.check(operation.source, operation.source_stamp)
        entry.incoming_stamp = _stamp(staged)
        if entry.incoming_stamp is None or entry.incoming_stamp[3] != operation.source_stamp[3]:
            raise OSError(f"跨设备复制大小校验失败: {operation.source}")
        if os.path.lexists(operation.target):
            raise FileExistsError(f"File exists: {operation.target}")
        self._install(entry, staged)
        if not operation.hardlink:
            self.check(operation.source, operation.source_stamp)
            self.check(operation.target, entry.stamp)
            os.unlink(operation.source)
            entry.source_removed = True

    def publish(self, staged, target, expected):
        self.check(target, expected)
        self.mkdir(Path(target).parent)
        self._guard(target, staged, record=True)
        entry = _Entry(target, incoming_stamp=_stamp(staged))
        self.entries.append(entry)
        if expected is not None:
            backup = self.temp(target)
            entry.backup, entry.backup_origin_stamp = backup, expected
            os.replace(target, backup)
            entry.backup_stamp = _verified_stamp(backup, expected)
        self._install(entry, staged)

    def _reconcile(self, entry):
        """信号可能在系统调用成功后、登记完成前到达，从文件身份补全状态。"""
        current = _stamp(entry.target)
        if entry.stamp is None and _same_file(current, entry.incoming_stamp):
            entry.installed, entry.stamp = True, current
        elif entry.installed and entry.stamp is None:
            raise OSError(f"无法确认已发布文件的身份，停止恢复: {entry.target}")
        if entry.installed and _same_file(entry.stamp, entry.source_stamp):
            # 硬链接操作被中断时，源和目标的 ctime 已同时更新。
            entry.source_stamp = entry.stamp
        if entry.source and not os.path.lexists(entry.source):
            if not entry.installed:
                raise OSError(f"源文件已消失且无法确认转移结果: {entry.source}")
            entry.source_removed = True
        if entry.backup and entry.backup_stamp is None:
            backup_stamp = _stamp(entry.backup)
            if _same_file(backup_stamp, entry.backup_origin_stamp):
                entry.backup_stamp = backup_stamp
            elif not entry.installed and current == entry.backup_origin_stamp:
                # 备份移动未发生，旧目标仍在原位置；空占位文件只需清理。
                entry.backup = None
            else:
                raise OSError(f"备份操作状态不明，保留文件: {entry.backup}")

    def rollback(self):
        errors = []
        for entry in reversed(self.entries):
            try:
                self._guard(entry.source, entry.target, entry.backup)
                self._reconcile(entry)
                if entry.installed:
                    self.check(entry.target, entry.stamp)
                    if entry.source and entry.source_removed:
                        if os.path.lexists(entry.source):
                            raise FileExistsError(f"回滚源路径已存在: {entry.source}")
                        # 回跨设备时先复制验证，再删除可恢复的目标副本。
                        try:
                            _rename_new(entry.target, entry.source)
                        except OSError as error:
                            if error.errno != errno.EXDEV:
                                raise
                            staged = self.temp(entry.source)
                            shutil.copy2(entry.target, staged)
                            self.check(entry.target, entry.stamp)
                            staged_stamp = _stamp(staged)
                            if staged_stamp is None or staged_stamp[3] != entry.stamp[3]:
                                raise OSError(f"回滚复制大小校验失败: {entry.source}")
                            if os.path.lexists(entry.source):
                                raise FileExistsError(f"回滚源路径已存在: {entry.source}")
                            self._guard(entry.source, entry.target, staged)
                            _rename_new(staged, entry.source)
                            self.check(entry.target, entry.stamp)
                            _verified_stamp(entry.source, staged_stamp)
                            os.unlink(entry.target)
                        else:
                            _verified_stamp(entry.source, entry.stamp)
                        entry.source_removed = False
                    else:
                        if entry.source:
                            self.check(entry.source, entry.source_stamp)
                        os.unlink(entry.target)
                    entry.installed = False
                if entry.backup:
                    self.check(entry.backup, entry.backup_stamp)
                    if os.path.lexists(entry.target):
                        raise FileExistsError(f"回滚目标路径已存在: {entry.target}")
                    self._guard(entry.backup, entry.target)
                    _rename_new(entry.backup, entry.target)
                    _verified_stamp(entry.target, entry.backup_stamp)
                    entry.backup = None
                    entry.backup_stamp = None
            except BaseException as error:
                errors.append(f"{entry.target} -> {entry.source or entry.backup}: {error}")
        return errors

    def recover(self, cause):
        """恢复不完整始终升级为 RecoveryError，写清单失败不能解除批次中断。"""
        try:
            errors = self.rollback()
        except BaseException as error:
            errors = [f"回滚过程被中断: {error!r}"]
        if errors:
            try:
                paths = self.preserve(cause, errors)
            except BaseException as error:
                errors.append(f"无法保存恢复清单: {error!r}")
                paths = list(self.workspaces.values())
            raise RecoveryError(cause, errors, paths) from cause

    def preserve(self, cause, errors):
        paths = list(self.workspaces.values())
        if not paths and self.entries:
            self.temp(self.entries[0].target)
            paths = list(self.workspaces.values())
        payload = {"cause": repr(cause), "errors": errors, "entries": [vars(entry) for entry in self.entries],
                   "created_dirs": self.created_dirs, "workspaces": paths, "directories": self.directory_stamps}
        for workspace in paths:
            try:
                path = os.path.join(workspace, "recovery.json")
                self._guard(path)
                # 使用 ASCII 转义保留 POSIX 文件名中的 surrogateescape 字符。
                with tempfile.NamedTemporaryFile(mode="w", dir=workspace, encoding="utf-8", delete=False) as stream:
                    json.dump(payload, stream, ensure_ascii=True, indent=2)
                _rename_new(stream.name, path)
            except Exception as error:
                errors.append(f"无法写入恢复清单 {workspace}: {error}")
                logger.error(errors[-1])
        return paths

    def cleanup(self, remove_dirs=False):
        warnings = []
        for path in self.workspaces.values():
            try:
                self._guard_directory(path)
                shutil.rmtree(path)
            except OSError as error:
                warnings.append(f"清理临时目录失败，保留路径 {path}: {error}")
        if remove_dirs:
            for path in reversed(self.created_dirs):
                try:
                    self._guard_directory(path)
                    os.rmdir(path)
                except OSError:
                    pass
        return warnings
