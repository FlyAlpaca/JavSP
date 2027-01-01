"""常驻模式只使用临时目录、模拟数据源和本机文件事件。"""

import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from multiprocessing.connection import Connection, wait
from pathlib import Path
from types import SimpleNamespace

import pytest

from javsp.config import load_config
from javsp.service import IDLE_TIMEOUT, run_service
from javsp.service.queue import Queue, SourceChanged
from javsp.service.watch import Watcher
from javsp.service.worker import LazyTranslator

linux = pytest.mark.skipif(sys.platform != "linux", reason="常驻模式依赖 Linux inotify")


@pytest.fixture
def queue(tmp_path, monkeypatch):
    root = tmp_path / "src"
    root.mkdir()
    cfg = load_config(["--oservice.mode", "service", "--oscanner.input_directory", str(root), "--oscanner.minimum_size", "1"])
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr("javsp.service.queue.time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    return Queue(cfg, root, tmp_path / "state.json"), clock


def test_service_waits_independently_for_discs_subtitles_and_writes(queue):
    tasks, clock = queue
    single = tasks.root / "ABC-111.mp4"
    first = tasks.root / "ABC-112-CD1.mp4"
    other = tasks.root / "ABC-113.mp4"
    for path in (single, first, other):
        path.write_bytes(b"film")
    tasks.scan()
    assert tasks.pending[str(single)].due == 130
    assert tasks.pending[str(first)].due == 400
    clock.now = 121
    single.write_bytes(b"larger")
    (tasks.root / "ABC-112-CD2.mp4").write_bytes(b"film")
    tasks.scan()
    assert tasks.pending[str(single)].due == 151
    assert tasks.pending[str(first)].due == 421
    clock.now = 129
    single.with_suffix(".zh.srt").write_text("sub")
    tasks.scan()
    assert tasks.pending[str(single)].due == 159
    assert tasks.pending[str(other)].due == 130
    assert tasks.pending[str(first)].due == 421
    assert len(tasks.pending[str(first)].movie.files) == 2
    assert IDLE_TIMEOUT == 600


@pytest.mark.parametrize("marker", ["-1", "-A", "-CD01", "-Disc1", "-Part1"])
def test_first_slice_alone_still_waits(queue, marker):
    tasks, _ = queue
    path = tasks.root / f"ABC-111{marker}.mp4"
    path.write_bytes(b"film")
    tasks.scan()
    assert tasks.pending[str(path)].due == 400


@pytest.mark.parametrize("names", [
    ("ABC-111-1.mp4", "ABC-111-2.mp4"),
    ("ABC-111-01-1080p.mp4", "ABC-111-02-1080p.mp4"),
    ("ABC-111-A.mp4", "ABC-111-B.mp4"),
    ("01.mp4", "02.mp4"),
])
def test_later_slice_waits_for_first_even_when_it_arrives_last(queue, names):
    tasks, clock = queue
    folder = tasks.root / "ABC-111"
    folder.mkdir()
    first, second = (folder / name for name in names)
    second.write_bytes(b"film")
    tasks.scan()
    assert not tasks.pending
    clock.now = 450
    first.write_bytes(b"film")
    tasks.scan()
    item, = tasks.pending.values()
    assert item.movie.files == [str(first), str(second)]
    assert item.due == 750


@pytest.mark.parametrize("name", ["ABC-12.mp4", "ABC-12-C.mp4", "ABC-12-U.mp4"])
def test_regular_numbers_and_attribute_tags_are_ready_on_single_movie_schedule(queue, name):
    tasks, _ = queue
    folder = tasks.root / "ABC-12"
    folder.mkdir()
    path = folder / name
    path.write_bytes(b"film")
    tasks.scan()
    assert tasks.pending[str(path)].due == 130


@linux
def test_non_regular_files_and_disappearing_directories_do_not_block_ready_movie(queue, monkeypatch):
    tasks, _ = queue
    movie = tasks.root / "ABC-111.mp4"
    movie.write_bytes(b"film")
    (tasks.root / "ABC-111-CD1.mp4").mkdir()
    (tasks.root / "ABC-111-CD2.mp4").symlink_to(tasks.root / "gone")
    (tasks.root / "linked").symlink_to(tasks.root / "ABC-111-CD1.mp4", target_is_directory=True)
    leaving = tasks.root / "leaving"
    leaving.mkdir()
    with closing(Watcher(tasks.cfg)) as watcher:
        add = watcher.add

        def remove_during_scan(path, **kwargs):
            if path == leaving:
                path.rmdir()
            return add(path, **kwargs)

        monkeypatch.setattr(watcher, "add", remove_during_scan)
        tasks.scan(watcher)
    assert list(tasks.pending) == [str(movie)]
    tasks.pending[str(movie)].verify(tasks.cfg)


def test_failed_state_replace_preserves_previous_state_and_removes_temporary_file(queue, monkeypatch):
    tasks, _ = queue
    tasks.save()
    original = tasks.state_path.read_bytes()

    def fail(*_):
        raise PermissionError("state write failed")

    monkeypatch.setattr(os, "replace", fail)
    tasks.records["new record"] = {}
    with pytest.raises(PermissionError, match="state write failed"):
        tasks.save()
    assert tasks.state_path.read_bytes() == original
    assert not list(tasks.state_path.parent.glob(".javsp-service-*"))


def test_incomplete_discs_exclusions_and_late_change(queue):
    tasks, _ = queue
    for name in ("ABC-111-CD1", "ABC-111-CD3", "ABC-112-CD2", "ABC-113-CD1"):
        (tasks.root / f"{name}.mp4").write_bytes(b"film")
    for folder in ("#整理完成", ".javsp-backup", "#不要扫描"):
        path = tasks.root / folder
        path.mkdir()
        (path / "ABC-222.mp4").write_bytes(b"film")
    tasks.scan()
    item, = tasks.pending.values()
    item.verify(tasks.cfg)
    (tasks.root / "ABC-113-CD2.mp4").write_bytes(b"film")
    with pytest.raises(SourceChanged):
        item.verify(tasks.cfg)


@pytest.mark.parametrize("status,delay", [("missing", 86400), ("failed", 300)])
def test_failure_retry_survives_restart_until_content_changes(queue, status, delay):
    tasks, clock = queue
    path = tasks.root / "ABC-111.mp4"
    path.write_bytes(b"film")
    tasks.scan()
    tasks.complete(dict(tasks.pending), [(str(path), status, {})])
    tasks = Queue(tasks.cfg, tasks.root, tasks.state_path)
    tasks.scan()
    assert tasks.pending[str(path)].due == 100 + delay
    clock.now += 20
    path.write_bytes(b"changed")
    tasks.scan()
    assert tasks.pending[str(path)].due == 150


@linux
def test_recursive_inotify_new_directory_and_overflow(queue, monkeypatch):
    tasks, _ = queue
    with closing(Watcher(tasks.cfg)) as watcher:
        tasks.scan(watcher)
        nested = tasks.root / "incoming"
        nested.mkdir()
        assert wait([watcher], 1) and watcher.changed()
        tasks.scan(watcher)
        (nested / "ABC-123.mp4").write_bytes(b"test")
        assert wait([watcher], 1) and watcher.changed()
        tasks.scan(watcher)
        assert len(tasks.pending) == 1
        (nested / "poster.jpg").write_bytes(b"pic")
        assert wait([watcher], 1) and not watcher.changed()
        import struct
        monkeypatch.setattr(os, "read", lambda *_: struct.pack("iIII", -1, 0x4000, 0, 0))
        assert watcher.changed()


@linux
def test_pause_marker_prevents_restart(queue, monkeypatch, tmp_path):
    tasks, _ = queue
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/.javsp-service.paused").touch()
    assert run_service(tasks.cfg) == 1


def test_lazy_model_serializes_start_and_closes_once(queue, monkeypatch):
    tasks, _ = queue
    calls = []

    class Model:
        def __enter__(self):
            calls.append("start")
            return self

        def __exit__(self, *_):
            calls.append("stop")

        def translate(self, text, field):
            return text

    monkeypatch.setattr("javsp.translate.LocalTranslator", lambda *a, **kw: Model())
    with ExitStack() as stack:
        translator = LazyTranslator(tasks.cfg, stack)
        assert not calls
        with ThreadPoolExecutor(3) as pool:
            assert list(pool.map(lambda text: translator.translate(text, "title"), "abc")) == list("abc")
        assert calls == ["start"]
    assert calls == ["start", "stop"]


def test_model_startup_failure_stops_work(queue, monkeypatch):
    from javsp.concurrency import BatchCancelled
    from javsp.translate import TranslateError

    calls = []

    def fail(_):
        calls.append("start")
        raise TranslateError("model missing")

    monkeypatch.setattr("javsp.translate.LocalTranslator.__enter__", fail)
    with ExitStack() as stack:
        translator = LazyTranslator(queue[0].cfg, stack)
        for _ in range(2):
            with pytest.raises(BatchCancelled):
                translator.translate("title", "title")
    assert calls == ["start"]


def _until(process, condition, log, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process.poll() is None:
        if condition():
            return
        time.sleep(0.05)
    pytest.fail(log.read_text())


@linux
@pytest.mark.parametrize("case", ["idle", "preparing", "reporting", "worker_crash"])
def test_service_cli_reuses_worker_then_releases_and_stops(tmp_path, case):
    media = tmp_path / "media"
    media.mkdir()
    (media / "keep.txt").write_bytes(b"keep")
    log = tmp_path / "service.log"
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]), TEST_SERVICE_CASE=case)
    with log.open("w") as stream:
        process = subprocess.Popen(
            [sys.executable, "-u", __file__, "--oservice.mode", "service", "--oservice.scan_interval", "0",
             "--oscanner.input_directory", str(media), "--oscanner.minimum_size", "1"],
            cwd=tmp_path, env=env, stdout=stream, stderr=subprocess.STDOUT,
        )
        try:
            _until(process, lambda: "常驻监听" in log.read_text(), log)
            assert not (tmp_path / "starts").exists()
            if case == "preparing":
                (media / "ABC-999.mp4").write_bytes(b"film")
                _until(process, lambda: (tmp_path / "started").exists(), log)
                process.terminate()
                assert process.wait(timeout=5) == 0
                assert (tmp_path / "finished").exists()
                assert (media / "ABC-999.mp4").read_bytes() == b"film"
                assert not list(media.rglob("*.nfo"))
                return
            if case == "reporting":
                (media / "ABC-111.mp4").write_bytes(b"film")
                _until(process, lambda: (tmp_path / "reporting").exists(), log)
                process.terminate()
                assert process.wait(timeout=5) == 0
                state = tmp_path / "config/.javsp-service.json"
                assert state.is_file()
                assert list((media / "#整理完成").rglob("ABC-111.mp4"))
                return
            if case == "worker_crash":
                (media / "ABC-111.mp4").write_bytes(b"film")
                assert process.wait(timeout=5) == 1
                assert "意外退出，状态码 7" in log.read_text()
                assert (media / "ABC-111.mp4").is_file()
                return
            for name in ("ABC-111", "ABC-112"):
                (media / f"{name}.mp4").write_bytes(b"film")
                _until(process, lambda: list((media / "#整理完成").rglob(f"{name}.mp4")), log)
            _until(process, lambda: "业务进程已退出" in log.read_text(), log)
            assert (tmp_path / "starts").read_text() == "start"
            assert (media / "keep.txt").read_bytes() == b"keep"
            assert not list((tmp_path / "config").glob("*.sqlite"))
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


if __name__ == "__main__":
    # 在隔离进程中缩短时间，实际走入口、inotify、跨进程管道、流水线和文件事务。
    from PIL import Image

    from javsp import service, startup
    from javsp.__main__ import entry
    from javsp.crawl import dispatcher
    from javsp.datatype import MovieInfo
    from javsp.runtime import RuntimeContext

    service.queue.STABLE_TIME = 0.1
    service.IDLE_TIMEOUT = 1.5
    case = os.environ["TEST_SERVICE_CASE"]
    send = Connection.send

    def report(connection, message):
        if isinstance(message, tuple) and case == "reporting":
            Path("reporting").touch()
            time.sleep(0.5)
        return send(connection, message)

    Connection.send = report

    def prepare(cfg):
        with Path("starts").open("a") as counter:
            counter.write("start")
        Image.new("RGB", (800, 600), "blue").save("cover.jpg")
        runtime = RuntimeContext.create(cfg)
        runtime.root = cfg.scanner.input_directory
        runtime.database_path = Path("dummy")
        return runtime

    def lookup(path, movie):
        if case == "worker_crash":
            os._exit(7)
        if movie.dvdid == "ABC-999":
            Path("started").touch()
            time.sleep(0.5)
            Path("finished").touch()
        info = MovieInfo(movie)
        info.title, info.cover = "example", str(Path("cover.jpg").resolve())
        return info

    startup.prepare_startup = prepare
    dispatcher.lookup = lookup
    entry()


def test_separate_output_skipped_and_manual_recheck_keeps_deadlines(queue):
    tasks, clock = queue
    library = tasks.root / "out"
    library.mkdir()
    (library / "ABC-002.mp4").write_bytes(b"old")
    video = tasks.root / "ABC-123.mp4"
    video.write_bytes(b"new")
    paths = tasks.cfg.summarizer.path.model_copy(update={"output_directory": library, "output_folder_pattern": "{num}"})
    tasks.configure(tasks.cfg.model_copy(update={"summarizer": tasks.cfg.summarizer.model_copy(update={"path": paths})}))
    tasks.scan()
    assert list(tasks.pending) == [str(video)]
    clock.now += 10
    tasks.scan()
    assert tasks.pending[str(video)].due == 130
