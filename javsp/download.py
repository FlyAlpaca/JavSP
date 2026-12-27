"""带对象身份约束的分片下载与断点续传。"""

import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests
from tqdm import tqdm

from javsp.concurrency import finish_executor
from javsp.lib import format_bytes

CHUNK_SIZE = 1024 * 1024
PART_SIZE = 4 * 1024 * 1024
MAX_CONNECTIONS = 4
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


class DownloadError(Exception):
    """下载响应与预期对象不符。"""


class RangeUnsupported(DownloadError):
    """服务器或代理未可靠执行范围请求。"""


class ObjectChanged(DownloadError):
    """下载过程中远端对象已变化。"""


@dataclass(frozen=True)
class DownloadSpec:
    url: str
    size: int
    prefix: Path
    etag: str | None = None
    part_size: int | None = None


def parts(spec: DownloadSpec) -> list[tuple[int, int, Path]]:
    part_size = spec.part_size if spec.part_size is not None else PART_SIZE
    return [
        (start, min(start + part_size, spec.size) - 1, Path(f"{spec.prefix}.part-v2-{start // part_size}"))
        for start in range(0, spec.size, part_size)
    ]


def clear_parts(spec: DownloadSpec) -> None:
    for _, _, part in parts(spec):
        part.unlink(missing_ok=True)
    # 旧版四等分分片与当前范围不兼容。
    for index in range(4):
        Path(f"{spec.prefix}.part{index}").unlink(missing_ok=True)
    Path(f"{spec.prefix}.single.part").unlink(missing_ok=True)


def _part_stat(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DownloadError(f"下载临时文件不能是链接或特殊文件: {path}")
    return info


def _part_length(path: Path, maximum: int) -> int:
    try:
        length = _part_stat(path).st_size
    except FileNotFoundError:
        return 0
    if length > maximum:
        path.unlink()
        return 0
    return length


def _headers(spec: DownloadSpec, requested_range: str | None = None) -> dict[str, str]:
    headers = {"Accept-Encoding": "identity"}
    if requested_range is not None:
        headers["Range"] = requested_range
    if spec.etag is not None:
        headers["If-Match"] = spec.etag
    return headers


def _check_identity(response, spec: DownloadSpec) -> None:
    if response.status_code == 412:
        raise ObjectChanged("下载期间对象 ETag 已变化")
    response.raise_for_status()
    if spec.etag is not None and response.headers.get("ETag") != spec.etag:
        raise ObjectChanged("下载响应 ETag 与对象列表不一致")


def _check_range(response, spec: DownloadSpec, start: int, end: int) -> bool:
    # 416 错误页可缺 ETag。回退的完整响应仍须通过身份校验。
    if response.status_code == 416:
        if spec.etag is not None and response.headers.get("ETag", spec.etag) != spec.etag:
            raise ObjectChanged("下载响应 ETag 与对象列表不一致")
        return False
    _check_identity(response, spec)
    match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
    return response.status_code == 206 and match is not None and tuple(map(int, match.groups())) == (start, end, spec.size)


class DownloadProgress:
    def __init__(self, size: int, initial: int, label: str, logger: logging.Logger):
        self.size = size
        self.current = initial
        self.label = label
        self.logger = logger
        self.lock = threading.Lock()
        # 控制台日志经 tqdm.write 输出到 stdout；进度条也使用同一输出流。
        self.terminal = sys.stdout.isatty()
        self.last_percent = initial * 100 // size
        self.last_report_at = time.monotonic()
        self.bar = tqdm(
            total=size,
            initial=initial,
            desc=label,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            file=sys.stdout,
            disable=not self.terminal,
        )
        if not self.terminal:
            self._log()

    def _log(self):
        percent = min(self.current * 100 // self.size, 100)
        self.logger.info("%s: %d%% (%s / %s)", self.label, percent, format_bytes(self.current), format_bytes(self.size))

    def update(self, count: int):
        with self.lock:
            self.current += count
            self.bar.update(count)
            if not self.terminal:
                now = time.monotonic()
                percent = min(self.current * 100 // self.size, 100)
                if percent >= self.last_percent + 5 or now - self.last_report_at >= 10 or self.current == self.size:
                    self._log()
                    self.last_percent = percent
                    self.last_report_at = now

    def close(self):
        self.bar.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _save_response(response, path: Path, expected: int, progress: DownloadProgress, offset: int = 0) -> None:
    remaining = expected
    # 从请求发出到响应返回期间路径可能变化。先核对打开的文件，再截断或续写。
    with path.open("ab") as file:
        info = _part_stat(path)
        if not os.path.samestat(info, os.fstat(file.fileno())) or (offset and info.st_size != offset):
            raise DownloadError(f"下载临时文件已变化: {path}")
        if not offset:
            file.truncate(0)
        for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
            if chunk:
                if len(chunk) > remaining:
                    raise DownloadError("下载响应超过预期大小")
                file.write(chunk)
                remaining -= len(chunk)
                progress.update(len(chunk))
    if remaining:
        raise requests.ConnectionError("下载响应提前结束")


def _download_part(spec: DownloadSpec, part, client, options, progress: DownloadProgress) -> None:
    start, end, path = part
    offset = _part_length(path, end - start + 1)
    if start + offset > end:
        return
    with client.get(
        spec.url,
        headers=_headers(spec, f"bytes={start + offset}-{end}"),
        stream=True,
        timeout=(30, 120),
        **options,
    ) as response:
        if not _check_range(response, spec, start + offset, end):
            raise RangeUnsupported(f"分片范围响应无效: {response.status_code} {response.headers.get('Content-Range')}")
        _save_response(response, path, end - start + 1 - offset, progress, offset)


def _download_parts(spec, segments, options, progress):
    """每个工作线程用自己的会话连续领取分片，先等在途请求退出再处理回退。"""
    remaining = iter(segments)
    dispatch = threading.Lock()
    stopped = threading.Event()

    def worker():
        try:
            with requests.Session() as client:
                while True:
                    with dispatch:
                        if stopped.is_set() or (part := next(remaining, None)) is None:
                            return
                    _download_part(spec, part, client, options, progress)
        except BaseException:
            stopped.set()
            raise

    count = min(len(segments), MAX_CONNECTIONS)
    pool = ThreadPoolExecutor(max_workers=count)
    futures, errors = [], []
    try:
        for _ in range(count):
            futures.append(pool.submit(worker))
        for future in futures:
            try:
                future.result()
            except Exception as error:
                errors.append(error)
    finally:
        stopped.set()
        finish_executor(pool, futures)
    return errors


def _download_single(spec: DownloadSpec, client, options, progress: DownloadProgress) -> None:
    path = Path(f"{spec.prefix}.single.part")
    offset = _part_length(path, spec.size)
    if offset == spec.size:
        return
    requested_range = f"bytes={offset}-{spec.size - 1}" if offset else None
    with client.get(spec.url, headers=_headers(spec, requested_range), stream=True, timeout=(30, 120), **options) as response:
        if not offset:
            _check_identity(response, spec)
        elif not _check_range(response, spec, offset, spec.size - 1):
            progress.logger.warning("续传范围响应无效（HTTP %s），重新下载完整文件", response.status_code)
            if response.status_code == 200:
                progress.update(-offset)
                _save_response(response, path, spec.size, progress)
                return
            response.close()
            with client.get(spec.url, headers=_headers(spec), stream=True, timeout=(30, 120), **options) as fresh:
                _check_identity(fresh, spec)
                progress.update(-offset)
                _save_response(fresh, path, spec.size, progress)
            return
        _save_response(response, path, spec.size - offset, progress, offset)


def download_file(
    spec: DownloadSpec,
    *,
    client,
    options: dict,
    label: str,
    logger: logging.Logger,
) -> Path:
    """返回已组装的临时文件；调用方验证并发布后清理分片。"""
    if spec.size <= 0:
        raise ValueError("下载对象大小必须为正数")
    temporary = None
    with client.get(spec.url, headers=_headers(spec, "bytes=0-0"), stream=True, timeout=(30, 120), **options) as probe:
        ranged = _check_range(probe, spec, 0, 0)
        if probe.status_code in (206, 416) and not ranged:
            logger.warning("范围探测响应无效（HTTP %s），回退单连接", probe.status_code)
    single = Path(f"{spec.prefix}.single.part")
    initial_single = _part_length(single, spec.size)
    if initial_single:
        # 上次回退下载尚未完成，优先续传，避免与旧分片、组装文件同时占用空间。
        ranged = False
    if ranged:
        segments = parts(spec)
        initial = sum(_part_length(part, end - start + 1) for start, end, part in segments)
        with DownloadProgress(spec.size, initial, label, logger) as progress:
            errors = _download_parts(spec, segments, options, progress) if initial < spec.size else []
        if errors:
            changed = next((error for error in errors if isinstance(error, ObjectChanged)), None)
            if changed is not None:
                raise changed
            range_error = next((error for error in errors if isinstance(error, RangeUnsupported)), None)
            if range_error is None:
                raise errors[0]
            logger.warning("分片下载不可用，回退单连接: %s", range_error)
            ranged = False
    if not ranged:
        logger.debug("使用单连接下载")
        with DownloadProgress(spec.size, initial_single, label, logger) as progress:
            _download_single(spec, client, options, progress)

    try:
        with tempfile.NamedTemporaryFile(
            prefix=f"{spec.prefix.name}.", suffix=".assembling", dir=spec.prefix.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            if ranged:
                for _, _, source_path in segments:
                    with source_path.open("rb") as source:
                        shutil.copyfileobj(source, file, CHUNK_SIZE)
        if not ranged:
            # 单连接文件已经完整，同目录改名移交校验，无需再复制一份。
            single.replace(temporary)
        if temporary.stat().st_size != spec.size:
            raise DownloadError("组装文件大小与对象列表不一致")
        return temporary
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
