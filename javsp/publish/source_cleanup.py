"""批次结束后保护失败影片目录，核对转移与来源快照并事务清理残留。"""

import logging
import os
import re
import stat
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from string import Formatter

from javsp.publish.planner import FileOperation
from javsp.publish.transaction import FileTransaction, RecoveryError, _stamp
from javsp.scan.avid import get_cid, get_id
from javsp.workflow.models import JobError, Stage

logger = logging.getLogger(__name__)


class _UnsafeCleanup(ValueError):
    """目录尚未满足删除条件，保留来源数据。"""


@dataclass
class _Tree:
    files: dict[Path, tuple] = field(default_factory=dict)
    directories: dict[Path, tuple] = field(default_factory=dict)


class SourceCleanup:
    def __init__(self, root, cfg, scan, *, protected_paths=()):
        self.root = Path(os.path.abspath(root))
        self.enabled = cfg.summarizer.move_files and not cfg.summarizer.path.hard_link
        self.cfg = cfg
        self.extensions = set(cfg.scanner.filename_extensions)
        # 默认隐藏目录规则仅用于扫描；清理仍遵循其余显式目录排除。
        patterns = [pattern for pattern in cfg.scanner.ignored_folder_name_pattern if pattern != r"^\."]
        self.ignored = re.compile("|".join(patterns)) if patterns else None
        # skip_nfo_dir 和过小文件属于扫描筛选，不是清理排除规则。
        self.protected = set()
        self.protected_parents = set()
        self.snapshot = _Tree()
        self.moved_stamps = {}
        self.warnings = []
        self.source_files = {Path(os.path.abspath(source)) for movie in scan.movies for source in movie.files}
        self.output_prefix = self._output_prefix(cfg.summarizer.path.output_folder_pattern)
        if not self.enabled:
            return
        if self.output_prefix is None or self.output_prefix == self.root or self.root.is_relative_to(self.output_prefix):
            self.enabled = False
            self.warnings.append("无法确定独立的输出目录保护范围，跳过源目录清理")
            return
        self._protect(self.output_prefix)
        if cfg.summarizer.filemove_log:
            self._protect(self.root / "filemove.log")
        for handler in logging.getLogger("filemove").handlers:
            if isinstance(handler, logging.FileHandler):
                self._protect(Path(handler.baseFilename))
        for path in self.protected:
            if path != self.output_prefix and path.is_relative_to(self.root) and path.exists():
                self.warnings.append(f"保留正在使用的文件移动日志: {path}")
        self._protect_resources((cfg.translator.model_dir, cfg._config_path, *protected_paths))
        if self._protected(self.root):
            self.enabled = False
            return
        # 未进入本轮任务的分片也可能属于正片，按所在目录保留配套文件。
        for group in (*scan.duplicates.values(), scan.protected_files):
            for file in group:
                parent = Path(os.path.abspath(file)).parent
                if parent not in self.protected:
                    self._protect(parent)
                    self.warnings.append(f"保留重复影片或疑似分片所在目录: {parent}")
        try:
            self.root_stamp = _stamp(self.root)
            if self.root_stamp is None or not stat.S_ISDIR(self.root_stamp[2]):
                raise OSError("扫描根目录不是普通目录")
            self.snapshot = self._inventory(self.root, snapshot=True)
        except OSError as error:
            self.enabled = False
            self.warnings.append(f"无法检查扫描根目录，跳过清理: {error}")

    def _protect_resources(self, paths):
        for resource in paths:
            if resource is None:
                continue
            try:
                # 配置可能通过符号链接引用扫描目录内的资源。
                paths_to_keep = {Path(os.path.abspath(resource)), Path(resource).resolve()}
            except (OSError, RuntimeError) as error:
                self._protect(self.root)
                self.warnings.append(f"无法确认运行资源位置，跳过清理: {error}")
                return
            for path in paths_to_keep:
                if self.root.is_relative_to(path):
                    self._protect(self.root)
                    self.warnings.append(f"扫描目录位于运行资源目录内，跳过清理: {path}")
                    return
                if path.is_relative_to(self.root):
                    self._protect(path)
                    self.warnings.append(f"保留运行资源: {path}")

    def _output_prefix(self, pattern):
        # 只保护完整的固定目录组件，不将含字段的组件误当作固定前缀。
        fixed = []
        for component in Path(pattern).parts:
            if any(field is not None for _, field, _, _ in Formatter().parse(component)):
                break
            fixed.append(component.format())
        if not fixed:
            return None
        path = Path(os.path.abspath(self.root / Path(*fixed)))
        return path if path != Path(path.anchor) else None

    def _valid_video(self, path, stamp):
        return (path.suffix.lower() in self.extensions and stamp[3] >= self.cfg.scanner.minimum_size
                and bool(get_cid(str(path)) or get_id(str(path), self.cfg)))

    def _protect(self, path):
        self.protected.add(path)
        self.protected_parents.update(path.parents)

    def _protected(self, path):
        return path in self.protected or any(parent in self.protected for parent in path.parents)

    def _overlaps_protected(self, path):
        return path in self.protected_parents or self._protected(path)

    def _protect_hardlinks(self, moved):
        # 暂存任一别名都会更新同一 inode 的 ctime。保留关联路径，其他文件仍做完整快照校验。
        seen = {}
        for path, stamp in self.snapshot.files.items():
            first = seen.setdefault(stamp[:2], path)
            if first == path:
                continue
            for alias in (first, path):
                if alias not in moved and not self._protected(alias):
                    self._protect(alias)
                    self.warnings.append(f"保留指向同一文件的硬链接: {alias}")

    def _candidates(self):
        # 确定保护范围后再分组，每个条目只归属一棵最上层候选子树。
        groups = defaultdict(_Tree)
        for entries, is_dir in ((self.snapshot.directories, True), (self.snapshot.files, False)):
            for path, stamp in entries.items():
                if path == self.root or self._overlaps_protected(path):
                    continue
                top = path
                while top.parent != self.root and top.parent not in self.protected_parents:
                    top = top.parent
                tree = groups[top]
                if is_dir:
                    tree.directories[path] = stamp
                else:
                    tree.files[path] = stamp
        return groups

    def _check_ancestors(self, path, directories=None):
        # 根目录的大小和时间会随文件移动而变化，只比较身份与类型。
        root_stamp = _stamp(self.root)
        if root_stamp is None or root_stamp[:3] != self.root_stamp[:3] or not stat.S_ISDIR(root_stamp[2]):
            raise _UnsafeCleanup("扫描根目录已变化或不是普通目录")
        if not path.is_relative_to(self.root):
            raise _UnsafeCleanup("目录不在扫描根目录以内")
        # 不沿祖先符号链接进入其他位置，也不跨挂载点。
        for parent in reversed((path, *path.parents)):
            if parent == self.root or not parent.is_relative_to(self.root):
                continue
            stamp = _stamp(parent)
            if stamp is None or not stat.S_ISDIR(stamp[2]):
                raise _UnsafeCleanup(f"目录已消失或不是普通目录: {parent}")
            if stamp[0] != root_stamp[0] or parent.is_mount():
                raise _UnsafeCleanup(f"目录位于其他挂载点: {parent}")
            if parent.name.startswith(".javsp-") or (self.ignored and self.ignored.match(parent.name)):
                raise _UnsafeCleanup(f"目录属于恢复材料或扫描排除目录: {parent}")
            expected = (directories or {}).get(parent, self.snapshot.directories.get(parent))
            if expected is not None and stamp[:3] != expected:
                raise _UnsafeCleanup(f"源目录在清理前被替换: {parent}")
        return root_stamp

    def _inventory(self, path, *, snapshot=False):
        tree = _Tree()
        if not snapshot:
            if path == self.root or self._overlaps_protected(path):
                raise _UnsafeCleanup(f"保留扫描根目录或受保护路径: {path}")
            self._check_ancestors(path.parent)
        stamp = _stamp(path)
        if stamp is None:
            if snapshot:
                raise OSError(f"扫描根目录已消失: {path}")
            return tree

        def visit(current, identity):
            if current == self.root:
                if identity[:3] != self.root_stamp[:3]:
                    raise OSError(f"扫描根目录已变化: {current}")
            elif current.name.startswith(".javsp-") or current.name == "recovery.json":
                raise _UnsafeCleanup(f"保留恢复材料: {current}")
            elif identity[0] != self.root_stamp[0]:
                raise _UnsafeCleanup(f"位于其他文件系统: {current}")
            elif stat.S_ISREG(identity[2]):
                tree.files[current] = identity
                return
            elif not stat.S_ISDIR(identity[2]):
                raise _UnsafeCleanup(f"保留符号链接或特殊文件: {current}")
            elif current.is_mount() or (self.ignored and self.ignored.match(current.name)):
                raise _UnsafeCleanup(f"保留挂载点或扫描排除目录: {current}")
            if not snapshot and self.snapshot.directories.get(current) != identity[:3]:
                raise _UnsafeCleanup(f"源目录新增或被替换: {current}")
            tree.directories[current] = identity[:3]
            with os.scandir(current) as entries:
                children = [Path(entry.path) for entry in entries]
            for child in children:
                if snapshot and child in self.protected:
                    continue
                try:
                    child_stamp = _stamp(child)
                    if child_stamp is None:
                        raise _UnsafeCleanup(f"目录内容已变化: {child}")
                except (OSError, _UnsafeCleanup) as error:
                    if not snapshot:
                        raise
                    # 无法判断是否有有效影片，保留整个来源目录及配套文件。
                    self._protect(current)
                    self.warnings.append(f"无法确认 {child} 的状态，保留整个目录 {current}: {error}")
                    return
                try:
                    visit(child, child_stamp)
                except (OSError, _UnsafeCleanup) as error:
                    if not snapshot:
                        raise
                    self._protect(child)
                    self.warnings.append(f"保留 {child}: {error}")

        visit(path, stamp)
        return tree

    def _eligible(self, path, original, moved):
        targets = {}
        for source, source_stamp in original.files.items():
            if source in self.source_files and source not in moved:
                raise _UnsafeCleanup(f"本轮影片缺少成功转移记录: {source}")
            if source not in moved:
                continue
            target = moved[source]
            target_stamp = _stamp(target)
            if (os.path.lexists(source) or target_stamp is None or not stat.S_ISREG(target_stamp[2])
                    or target_stamp[3] != source_stamp[3] or target_stamp != self.moved_stamps.get(target)):
                raise _UnsafeCleanup(f"无法确认文件转移结果: {source} -> {target}")
            targets[target] = target_stamp
        current = self._inventory(path)
        expected = {file: stamp for file, stamp in original.files.items() if file not in moved}
        if current.directories != original.directories or current.files != expected:
            raise _UnsafeCleanup("源目录内容已变化或仍有未转移文件")
        return current, targets

    def _remove(self, selected, moved):
        tx = FileTransaction()
        targets = {}
        try:
            for path, original in selected.items():
                tree, transferred = self._eligible(path, original, moved)
                targets.update(transferred)
                for source, stamp in sorted(tree.files.items()):
                    # 每次移动前核对祖先身份，避免目录被替换后沿链接操作。
                    self._check_ancestors(source.parent, tree.directories)
                    target = tx.temp(self.root / "source-cleanup")
                    os.unlink(target)
                    tx.move(FileOperation(str(source), target, stamp))
            # 全部候选共用一次暂存，删除前统一复核，任何冲突均恢复本轮已暂存的残留。
            for path, tree in selected.items():
                remaining = self._inventory(path)
                if remaining.files or remaining.directories != tree.directories:
                    raise _UnsafeCleanup(f"暂存后源目录出现新增内容或目录变化: {path}")
            self._check_root_changes(tx.workspaces.values())
            self._check_boundaries(staged=True)
            for target, stamp in targets.items():
                tx.check(target, stamp)
            for entry in tx.entries:
                tx.check(entry.target, entry.stamp)
        except BaseException as cause:
            tx.recover(cause)
            self.warnings.extend(tx.cleanup())
            raise

        # 暂存全部成功才进入删除阶段；此后不回滚已授权删除的残留文件。
        try:
            warnings = tx.cleanup()
        except BaseException as cause:
            detail = "残留文件清理被中断；部分暂存文件可能已经删除"
            paths = tx.preserve(cause, [detail])
            self.warnings.append(f"{detail}，请保留并核对工作区: {', '.join(paths)}")
            raise
        self.warnings.extend(warnings)
        if warnings:
            tx.preserve(OSError("暂存目录清理失败"), warnings)
            return
        for path, tree in selected.items():
            for directory in sorted(tree.directories, key=lambda item: len(item.parts), reverse=True):
                try:
                    self._check_ancestors(directory, tree.directories)
                    os.rmdir(directory)
                except (OSError, _UnsafeCleanup) as error:
                    self.warnings.append(f"删除空源目录失败，保留 {directory}: {error}")
            if not path.exists():
                logger.info("已清理源目录残留: %s", path)

    def _prepare(self, batch):
        self._check_ancestors(self.root)
        moved = {}
        for job in batch.jobs:
            if job.success:
                for file in (*job.output.skipped_files, *job.output.artifacts, job.output.movie.save_dir):
                    self._protect(Path(os.path.abspath(file)))
                for source, target in job.output.moved_files:
                    destination = Path(os.path.abspath(target))
                    moved[Path(os.path.abspath(source))] = destination
                    self.moved_stamps[destination] = job.output.moved_stamps.get(target)
                    self._protect(destination)
        for source in self.source_files - moved.keys():
            self._protect(source.parent)
            self.warnings.append(f"保留失败或缺少成功转移记录的影片目录: {source.parent}")
        self._check_root_changes()

        for file, stamp in self.snapshot.files.items():
            if file not in moved and self._valid_video(file, stamp):
                if file.parent not in self.protected:
                    self._protect(file.parent)
                    self.warnings.append(f"保留有效未处理影片及配套目录: {file.parent}")
        return moved

    def _check_root_changes(self, workspaces=()):
        self._check_children(self.root, {Path(path) for path in workspaces})

    def _check_children(self, directory, workspaces=()):
        self._check_ancestors(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if (path not in self.snapshot.files and path not in self.snapshot.directories
                        and path not in workspaces and not self._overlaps_protected(path)):
                    raise _UnsafeCleanup(f"源目录出现新增内容，跳过清理: {path}")

    def _check_boundaries(self, *, staged=False):
        # 受保护子项使父目录被拆成多个候选，候选自身的复核无法发现新出现的兄弟文件。
        for directory in self.snapshot.directories:
            if directory == self.root or directory not in self.protected_parents or self._protected(directory):
                continue
            try:
                self._check_children(directory)
            except (OSError, _UnsafeCleanup) as error:
                if staged:
                    raise
                self._protect(directory)
                self.warnings.append(f"保留 {directory}: {error}")

    def run(self, batch):
        if (not self.enabled or batch.aborted or batch.error or batch.pending or len(batch.jobs) != batch.total
                or any(job.cancelled or job.interruption or (job.error and not job.error.recovered) for job in batch.jobs)):
            batch.warnings.extend(self.warnings)
            for warning in self.warnings:
                logger.warning(warning)
            return

        # 先核对所有候选，选取互不重叠的最上层合格目录，避免父子清理互相改变快照。
        selected = {}
        try:
            moved = self._prepare(batch)
            self._protect_hardlinks(moved)
            self._check_boundaries()
            for path, original in self._candidates().items():
                if self._protected(path):
                    continue
                try:
                    self._eligible(path, original, moved)
                    selected[path] = original
                except (OSError, _UnsafeCleanup) as error:
                    self.warnings.append(f"保留 {path}: {error}")
                    self._protect(path if original.directories else path.parent)
            if selected:
                self._remove(selected, moved)
        except (OSError, _UnsafeCleanup) as error:
            self.warnings.append(f"跳过源目录清理: {error}")
        except RecoveryError as error:
            batch.aborted = True
            batch.error = JobError("", Stage.CLEANUP, error, False, error.paths)
            logger.error("源目录清理恢复不完整，停止清理: %s", error)
        except (KeyboardInterrupt, SystemExit, GeneratorExit) as error:
            batch.aborted = True
            batch.error = JobError("", Stage.CLEANUP, error)
        finally:
            batch.warnings.extend(self.warnings)
            for warning in self.warnings:
                logger.warning(warning)
