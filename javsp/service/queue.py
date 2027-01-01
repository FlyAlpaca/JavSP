"""以同一影片的分片和配套字幕为单位等待稳定，持久化保留源文件的结果和失败退避。"""

import json
import logging
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from javsp.datatype import Movie
from javsp.publish.planner import matching_subtitles
from javsp.publish.source_cleanup import output_prefix
from javsp.publish.transaction import _stamp
from javsp.scan.file import _DISC_MARKER, SUB_EXTENSIONS, Scanner, _video_identity

logger = logging.getLogger(__name__)
STABLE_TIME = 30
MULTI_CD_WAIT = 300
_SLICE_SUFFIX = re.compile(r"(?:(.+)[ ._-])?(\d{1,2}|[a-z])(?:[ ._-]+(?:\d{3,4}p|[248]k))?", re.I)


class SourceChanged(Exception):
    """候选已变动，交给下一次扫描重新判断。"""


def signature(movie, cfg, *, subtitles=True):
    paths = list(movie.files)
    if subtitles and cfg.summarizer.match_subtitles:
        matches, _ = matching_subtitles(movie, cfg)
        paths.extend(str(path) for path, _ in matches)
    stamps = {}
    for path in paths:
        stamp = _stamp(path)
        if stamp is None or not stat.S_ISREG(stamp[2]):
            raise SourceChanged(path)
        # 硬链接及事务恢复会改变 ctime，持久化只比较身份、类型、大小和 mtime。
        stamps[path] = list(stamp[:5])
    return stamps


def _slice_number(path, identity, cfg):
    stem = Path(path).stem.strip()
    if disc := _DISC_MARKER.search(stem):
        return int(disc[1])
    if part := _SLICE_SUFFIX.fullmatch(stem):
        prefix, number = part.groups()
        # 有番号的单文件可能用 -C 或 -U 标注字幕及无码属性。
        if prefix is not None and number.lower() in ("c", "u"):
            return None
        if prefix is None or _video_identity(prefix + ".mp4", cfg)[0] == identity:
            return int(number) if number.isdigit() else ord(number.lower()) - ord("a") + 1
    return None


@dataclass
class Candidate:
    movie: Movie
    stamps: dict
    due: float

    def verify(self, cfg):
        """等待初始化和准备产物期间可能又有分片、字幕到达。"""
        parent = Path(self.movie.files[0]).parent
        if parent.resolve() != parent or signature(self.movie, cfg) != self.stamps:
            raise SourceChanged(str(parent))
        identity = _video_identity(self.movie.files[0], cfg)[0]
        peers = set(self.movie.subtitle_peers)
        with os.scandir(parent) as entries:
            for entry in entries:
                if (entry.name not in peers and os.path.splitext(entry.name)[1].lower() in cfg.scanner.filename_extensions
                        and entry.is_file(follow_symlinks=False) and _video_identity(entry.path, cfg)[0] == identity):
                    raise SourceChanged(entry.path)


class Queue:
    def __init__(self, cfg, root, state_path):
        self.root, self.state_path = root, state_path
        self.configure(cfg)
        self.pending = {}
        self.records = {}
        self.targets = {}
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.records = state["records"]
            self.targets = state["targets"]

    def configure(self, cfg):
        self.cfg = cfg
        self.output = output_prefix(self.root, cfg.summarizer.path.output_folder_pattern) if cfg.summarizer.move_files else None
        if self.output and self.root.is_relative_to(self.output):
            self.output = None  # 固定前缀包含输入目录时，逐个记录实际生成的影片。

    def save(self):
        temporary = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.state_path.parent,
                                                prefix=".javsp-service-", delete=False)
        try:
            with temporary as f:
                json.dump({"records": self.records, "targets": self.targets}, f)
            os.replace(temporary.name, self.state_path)
        finally:
            Path(temporary.name).unlink(missing_ok=True)

    def scan(self, watcher=None):
        subtitle_dirs = set()
        if watcher:
            watcher.add(self.root)

        def visit(folder, dirs, files):
            dirs[:] = [d for d in dirs if not d.startswith(".javsp-") and Path(folder, d) != self.output]
            if watcher:
                # 进入子目录前注册，移入整个目录时已有文件由本次遍历发现。
                dirs[:] = [name for name in dirs if watcher.add(Path(folder, name), missing_ok=True)]
            if self.targets:
                files[:] = [name for name in files if os.path.join(folder, name) not in self.targets]
            if any(os.path.splitext(name)[1].lower() in SUB_EXTENSIONS for name in files):
                subtitle_dirs.add(folder)

        old_count = len(self.records) + len(self.targets)
        for path, stamp in list(self.targets.items()):
            current = _stamp(path)
            if current is None or list(current[:5]) != stamp:
                del self.targets[path]
        scan = Scanner(self.cfg).scan(self.root, visit=visit)
        if watcher:
            watcher.finish_scan()
        now, wall = time.monotonic(), time.time()
        pending = {}
        for movie in scan.movies:
            key = movie.files[0]
            disc = _slice_number(key, movie.cid or movie.dvdid, self.cfg)
            if len(movie.files) == 1 and disc is not None and disc > 1:
                continue  # 只有后续盘时继续等待同组分片。
            try:
                stamps = signature(movie, self.cfg, subtitles=os.path.dirname(key) in subtitle_dirs)
            except (SourceChanged, FileNotFoundError, NotADirectoryError):
                continue
            record = self.records.get(key)
            if record and record["stamps"] != stamps:
                del self.records[key]
                record = None
            if record and not record["retry"]:
                continue
            previous = self.pending.get(key)
            delay = MULTI_CD_WAIT if len(movie.files) > 1 or disc is not None else STABLE_TIME
            due = previous.due if previous and previous.stamps == stamps else now + delay
            if record:
                due = max(due, now + record["retry"] - wall)
            pending[key] = Candidate(movie, stamps, due)
        self.pending = pending
        for key in list(self.records):
            if _stamp(key) is None:
                del self.records[key]
        if len(self.records) + len(self.targets) != old_count:
            self.save()

    def complete(self, active, results):
        for key, status, targets in results:
            candidate = active[key]
            self.pending.pop(key, None)
            if status == "changed":
                continue
            for path, stamp in targets.items():
                target = Path(path)
                if target.is_relative_to(self.root) and not (self.output and target.is_relative_to(self.output)):
                    self.targets[path] = stamp
            if status == "success" and self.cfg.summarizer.move_files and not self.cfg.summarizer.path.hard_link:
                self.records.pop(key, None)
                continue
            attempts, retry = 0, 0
            if status != "success":
                attempts = self.records.get(key, {}).get("attempts", 0) + 1
                delay = 86400 if status == "missing" else min(3600, 300 * 2 ** min(attempts - 1, 4))
                retry = time.time() + delay
                logger.warning("将在 %s 秒后重试 %s", delay, key)
            self.records[key] = {"stamps": candidate.stamps, "attempts": attempts, "retry": retry}
        if results:
            self.save()
