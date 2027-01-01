"""只读输出规划、目标冲突校验和文件操作描述。"""

import os
import re
import stat
from copy import copy
from dataclasses import dataclass
from pathlib import Path

from javsp.datatype import Movie, MovieInfo
from javsp.publish.naming import generate_names, validate_output_paths
from javsp.publish.transaction import _key, _stamp
from javsp.scan.avid import get_id, normalize_id
from javsp.scan.file import SUB_EXTENSIONS


def _snapshot(movie, info=None):
    result = copy(movie)
    result.files = [os.path.abspath(path) for path in movie.files]
    selected = info if info is not None else movie.info
    result.info = selected.model_copy(deep=True) if selected is not None else None
    return result


@dataclass(frozen=True)
class FileOperation:
    source: str
    target: str
    source_stamp: tuple
    hardlink: bool = False
    skip: bool = False


@dataclass(frozen=True)
class OutputPlan:
    movie: Movie
    operations: tuple[FileOperation, ...]
    artifacts: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    generate: bool = True


_SUBTITLE_TAGS = re.compile(
    r"(?:\.(?:zh(?:[-_](?:cn|tw|hk|hans|hant))?|chs|cht|chi|zho|cmn|简中|繁中|简体|繁体|"
    r"en|eng|ja|jpn|jp|ko|kor|fr|fra|de|deu|es|spa|ru|rus|forced|default|sdh|cc))+$", re.I
)


def _disc_key(stem: str) -> tuple[str, int] | None:
    match = re.search(r"(?<![a-z])(?:cd|disc|disk|part)[ ._-]*(\d+)(?:[ ._-]+(?:\d{3,4}p|[248]k))?\s*$", stem, re.I)
    return (stem[:match.start()].casefold(), int(match[1])) if match else None


def _subtitle_matches(movie, cfg, video_suffixes, disc_suffixes):
    """精确配对优先，重名版本或无法对应到源盘号的字幕留在原处。"""
    parent = Path(movie.files[0]).parent
    entries = sorted(parent.iterdir())
    videos = set(movie.subtitle_peers)
    videos.update(path.name for path in entries if path.suffix.lower() in cfg.scanner.filename_extensions)
    videos.difference_update(Path(path).name for path in movie.files)
    other_stems = {Path(name).stem.casefold() for name in videos}
    other_discs = {key for stem in other_stems if (key := _disc_key(stem))}
    identity = normalize_id(movie.dvdid)
    shared = None
    exact, fallback, uncertain = [], [], []
    for source in entries:
        if source.suffix.lower() not in SUB_EXTENSIONS or not source.is_file():
            continue
        original, tags = source.stem, ""
        stem = original.casefold()
        if stem not in video_suffixes and stem not in other_stems and (match := _SUBTITLE_TAGS.search(original)):
            original, tags = original[:match.start()], match[0]
            stem = original.casefold()
        if stem in other_stems:
            if stem in video_suffixes:
                uncertain.append(source)
            continue
        if stem in video_suffixes:
            exact.append((source, video_suffixes[stem] + tags))
            continue
        disc = _disc_key(stem)
        if disc in other_discs:
            uncertain.append(source)
        elif disc in disc_suffixes:
            fallback.append((source, disc_suffixes[disc] + tags))
        elif disc and any(prefix == disc[0] for prefix, _ in disc_suffixes):
            uncertain.append(source)
        elif identity and normalize_id(get_id(original + source.suffix, cfg)) == identity:
            if shared is None:
                shared = any(normalize_id(get_id(name, cfg)) == identity for name in videos)
            if shared:
                uncertain.append(source)
                continue
            suffix = ""
            if disc and (len(movie.files) > 1 or disc_suffixes):
                candidates = [suffix for (_, number), suffix in disc_suffixes.items() if number == disc[1]]
                if len(candidates) != 1:
                    uncertain.append(source)
                    continue
                suffix = candidates[0]
            fallback.append((source, suffix + tags))
        elif stem.partition(".")[0] in video_suffixes:
            uncertain.append(source)
    return exact + fallback, uncertain


def matching_subtitles(movie, cfg):
    video_suffixes, disc_suffixes = {}, {}
    for index, source in enumerate(movie.files, 1):
        suffix = f"-CD{index}" if len(movie.files) > 1 else ""
        stem = Path(source).stem.casefold()
        video_suffixes[stem] = suffix
        if disc := _disc_key(stem):
            disc_suffixes[disc] = suffix
    return _subtitle_matches(movie, cfg, video_suffixes, disc_suffixes)


def _file_operations(movie, cfg, hardlink):
    operations, warnings, occupied = [], [], set()
    for index, source in enumerate(movie.files, 1):
        suffix = f"-CD{index}" if len(movie.files) > 1 else ""
        target = os.path.abspath(os.path.join(movie.save_dir, movie.basename + suffix + os.path.splitext(source)[1]))
        if os.path.lexists(target) or _key(target) in occupied:
            raise FileExistsError(f"File exists: {target}")
        occupied.add(_key(target))
        stamp = _stamp(source)
        if stamp is None or not stat.S_ISREG(stamp[2]):
            raise ValueError(f"影片源文件不存在或不是普通文件: {source}")
        operations.append(FileOperation(source, target, stamp, hardlink))
    if cfg.summarizer.match_subtitles and movie.files:
        subtitles, uncertain = matching_subtitles(movie, cfg)
        for source in uncertain:
            warnings.append(f"字幕归属或分片号不明确，保留源文件: '{source}'")
            operations.append(FileOperation(str(source), str(source), _stamp(source), hardlink, skip=True))
        if len(movie.files) > 1 and len(subtitles) not in (0, len(movie.files)):
            warnings.append(f"多CD视频({len(movie.files)}个)与匹配字幕({len(subtitles)}个)数量不一致，仍将一起移动")
        for source, suffix in subtitles:
            target = os.path.abspath(os.path.join(movie.save_dir, movie.basename + suffix + source.suffix.lower()))
            skip = os.path.lexists(target) or _key(target) in occupied
            if skip:
                warnings.append(f"字幕文件已存在，跳过: '{target}'")
            occupied.add(_key(target))
            stamp = _stamp(source)
            if not skip and (stamp is None or not stat.S_ISREG(stamp[2])):
                raise ValueError(f"字幕源文件不存在或不是普通文件: {source}")
            operations.append(FileOperation(str(source), target, stamp, hardlink, skip))
    return tuple(operations), tuple(warnings)


def _artifact_stamp(path):
    stamp = _stamp(path)
    if stamp is not None and not stat.S_ISREG(stamp[2]):
        raise ValueError(f"产物目标不是普通文件: {path}")
    return stamp


def _validate_targets(operations, artifacts, sources=()):
    targets = {_key(op.target) for op in operations if not op.skip}
    source_keys = {_key(path) for path in sources}
    for target in artifacts:
        key = _key(target)
        if key in targets or key in source_keys:
            raise ValueError(f"输出目标重叠: {target}")
        targets.add(key)
    # 一个操作的文件目标不能同时成为另一操作的父目录。
    for target in targets:
        if any(_key(parent) in targets for parent in Path(target).parents):
            raise ValueError(f"输出文件与目录重叠: {target}")


class OutputPlanner:
    def __init__(self, cfg, *, root=None):
        self.cfg = cfg
        self.root = Path(root or Path.cwd()).resolve()

    def plan(self, movie: Movie, info: MovieInfo) -> OutputPlan:
        planned = _snapshot(movie, info)
        generate_names(planned, self.cfg, base_dir=self.root)
        if not planned.save_dir:
            raise ValueError("无法按命名规则生成目标文件夹")
        for attr in ("save_dir", "nfo_file", "fanart_file", "poster_file"):
            setattr(planned, attr, os.path.abspath(getattr(planned, attr)))
        if self.cfg.summarizer.move_files:
            operations, warnings = _file_operations(planned, self.cfg, self.cfg.summarizer.path.hard_link)
        else:
            operations, warnings = (), ()
        artifacts = [planned.fanart_file, planned.poster_file, planned.nfo_file]
        folder = os.path.join(planned.save_dir, "folder.jpg")
        if _key(folder) not in {_key(planned.fanart_file), _key(planned.poster_file)}:
            artifacts.append(folder)
        validate_output_paths([op.target for op in operations if not op.skip] + artifacts, self.cfg)
        _validate_targets(operations, artifacts, planned.files)
        for path in artifacts:
            _artifact_stamp(path)
        return OutputPlan(planned, operations, tuple(artifacts), warnings)
