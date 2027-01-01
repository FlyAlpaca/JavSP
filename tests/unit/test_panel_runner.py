"""本地影片替身验证暂停边界、继续本批和常驻配置切换。"""

import multiprocessing
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from javsp import service, startup
from javsp.config import validate_config_data
from javsp.crawl import dispatcher
from javsp.datatype import MovieInfo
from javsp.panel.runner import run_batch, session
from javsp.runtime import RuntimeContext
from javsp.service.queue import SourceChanged
from javsp.workflow.control import RunControl, record_unsafe


@pytest.fixture
def scene(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "media"
    root.mkdir()
    (tmp_path / "config").mkdir()
    (root / "keep.txt").write_text("暂停时不能清理")
    Image.new("RGB", (100, 60), "blue").save(tmp_path / "cover.jpg")

    def lookup(path, movie):
        return MovieInfo(movie, title="Example", cover=str(tmp_path / "cover.jpg"), uncensored=False)

    def prepare(cfg):
        runtime = RuntimeContext.create(cfg)
        runtime.root = root
        runtime.translator = object()
        runtime.database_path = tmp_path / "mock.sqlite"
        return runtime

    monkeypatch.setattr(dispatcher, "lookup", lookup)
    monkeypatch.setattr(startup, "prepare_startup", prepare)

    def build(threads=2, method="move", count=5):
        for idx in range(count):
            sub = root / f"ABC-{100 + idx}"
            sub.mkdir(exist_ok=True)
            (sub / f"{sub.name}.mp4").write_bytes(b"film")
        cfg = validate_config_data({
            "scanner": {"input_directory": str(root), "minimum_size": 1},
            "concurrency": {"movies": threads},
            "summarizer": {"move_files": method != "local", "path": {"hard_link": method == "link"}},
        })
        return prepare(cfg)
    return build


def recording():
    messages = []
    pause = SimpleNamespace(value=False)

    def send(msg):
        messages.append(msg)
        if msg["kind"] == "result":
            pause.value = True

    return RunControl(SimpleNamespace(send=send), pause, None), messages


@pytest.mark.parametrize("threads", [1, 2])
@pytest.mark.parametrize("method", ["link", "local", "move"])
def test_pause_drains_inflight_then_resumes_remaining_only(scene, threads, method):
    runtime = scene(threads, method)
    control, messages = recording()
    assert run_batch(runtime, control) == 0
    done = [m["movie"] for m in messages if m["kind"] == "result" and m["success"]]
    assert len(done) == threads
    assert (runtime.root / "keep.txt").is_file()
    remaining = next(m["continuation"] for m in messages if m["kind"] == "remaining")
    assert len(remaining.pending) == 5 - threads and remaining.reserved
    assert not list(runtime.root.rglob(".javsp-*"))
    control.connection.send = messages.append
    control.pause.value = False
    assert run_batch(runtime, control, remaining) == 0
    results = [m["movie"] for m in messages if m["kind"] == "result" and m["success"]]
    assert len(results) == len(set(results)) == 5
    assert len(list(runtime.root.rglob("*.nfo"))) == 5
    assert (runtime.root / "keep.txt").is_file()


def test_changed_source_rejected_on_continue(scene):
    runtime = scene()
    control, messages = recording()
    run_batch(runtime, control)
    remaining = next(m["continuation"] for m in messages if m["kind"] == "remaining")
    source = Path(next(iter(remaining.pending)))
    source.write_bytes(b"new file")
    control.pause.value = False
    with pytest.raises(SourceChanged):
        run_batch(runtime, control, remaining)
    assert source.read_bytes() == b"new file"


@pytest.mark.parametrize("suffix", [".mp4", ".srt"])
def test_pause_drain_does_not_adopt_replaced_source(scene, suffix):
    runtime = scene(threads=1)
    for video in runtime.root.rglob("*.mp4"):
        video.with_suffix(".srt").write_bytes(b"old subtitle")
    control, messages = recording()
    send = control.connection.send
    changed = None

    def replace_while_pausing(event):
        nonlocal changed
        send(event)
        if event["kind"] == "result":
            changed = next(runtime.root.glob("ABC-*/ABC-*.mp4")).with_suffix(suffix)
            changed.unlink()
            changed.write_bytes(b"replacement")

    control.connection.send = replace_while_pausing
    assert run_batch(runtime, control) == 0
    remaining = next(m["continuation"] for m in messages if m["kind"] == "remaining")
    assert str(changed.with_suffix(".mp4")) in remaining.pending
    control.connection.send = messages.append
    control.pause.value = False
    with pytest.raises(SourceChanged):
        run_batch(runtime, control, remaining)
    assert changed.read_bytes() == b"replacement"


def test_recovery_marker_written_if_panel_pipe_is_closed(tmp_path):
    marker = tmp_path / ".javsp-service.paused"

    def disconnected(kind):
        assert kind == "unsafe"
        raise BrokenPipeError

    with pytest.raises(BrokenPipeError):
        record_unsafe(marker, SimpleNamespace(send=disconnected))
    assert marker.is_file()


@pytest.mark.parametrize("count", [0, 1])
def test_pause_at_end_or_empty_scan_skips_cleanup(scene, count):
    runtime = scene(count=count)
    control, messages = recording()
    control.pause.value = not count
    assert run_batch(runtime, control) == 0
    assert (runtime.root / "keep.txt").is_file()
    assert not any(m["kind"] == "remaining" for m in messages)


def wait_for(conn, kind):
    deadline = time.monotonic() + 10
    while conn.poll(max(0, deadline - time.monotonic())):
        msg = conn.recv()
        assert msg["kind"] not in ("error", "unsafe"), msg
        if msg["kind"] == kind:
            return msg
    pytest.fail(f"未收到 {kind}")


def service_child(cfg, control, without_events=False):
    # 与面板一致，独立的单线程调度器按需 fork，测试替身在子进程内安装。
    def prepare(settings):
        runtime = RuntimeContext.create(settings)
        runtime.root = settings.scanner.input_directory
        runtime.database_path = Path("mock.sqlite")
        return runtime

    def lookup(path, movie):
        if Path("wait").exists():
            Path("started").touch()
            deadline = time.monotonic() + 10
            while Path("wait").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
        return MovieInfo(movie, title="Example", cover=str(Path("cover.jpg").resolve()), uncensored=False)

    if without_events:
        # 模拟网络挂载未上报写入事件。保持真实调度器、控制管道及稳定时间复查。
        service.Watcher.add = lambda *args, **kwargs: True
    service.queue.STABLE_TIME = 0.05
    startup.prepare_startup = prepare
    dispatcher.lookup = lookup
    session(cfg, control, None)


@pytest.mark.skipif(sys.platform != "linux", reason="inotify")
@pytest.mark.parametrize("manual", [False, True])
def test_service_control_wakes_idle_worker_and_switches_config(scene, manual):
    runtime = scene(1, count=1)
    cfg = runtime.cfg.model_copy(update={"service": service_settings(runtime.cfg, 0)})
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    control = RunControl(child, ctx.RawValue("b"), ctx.RawValue("b"))
    process = ctx.Process(target=service_child, args=(cfg, control, manual))
    process.start()
    child.close()
    try:
        wait_for(parent, "idle")
        assert wait_for(parent, "result")["success"]
        wait_for(parent, "idle")
        if manual:
            parent.send("scan")
            assert not wait_for(parent, "scanned")["error"]
            (runtime.root / "ABC-888.mp4").write_bytes(b"film")
            parent.send("scan")
            assert not wait_for(parent, "scanned")["error"]
            assert wait_for(parent, "result")["success"]
            wait_for(parent, "idle")
        new = cfg.model_copy(update={
            "service": service_settings(cfg, 90),
            "scanner": cfg.scanner.model_copy(update={"filename_extensions": [".mkv"]}),
            "summarizer": cfg.summarizer.model_copy(update={"nfo": cfg.summarizer.nfo.model_copy(
                update={"basename_pattern": "new"})}),
        })
        parent.send(new)
        assert wait_for(parent, "interval")["seconds"] == 90
        assert wait_for(parent, "applied")["cfg"] == new
        (runtime.root / "ABC-999.mkv").write_bytes(b"film")
        if manual:
            parent.send("scan")
        assert wait_for(parent, "result")["success"]
        wait_for(parent, "idle")
        assert len(list(runtime.root.rglob("new.nfo"))) == 1
        control.pause.value = True
        parent.send(None)
        assert wait_for(parent, "finished")["code"] == 0
        process.join(5)
        assert process.exitcode == 0
        assert not Path("config/.javsp-service.paused").exists()
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        parent.close()


@pytest.mark.skipif(sys.platform != "linux", reason="inotify")
def test_service_pause_allows_current_commit_and_does_not_dispatch_the_rest(scene):
    runtime = scene(1, count=4)
    cfg = runtime.cfg.model_copy(update={"service": service_settings(runtime.cfg, 0)})
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    control = RunControl(child, ctx.RawValue("b"), ctx.RawValue("b"))
    process = ctx.Process(target=service_child, args=(cfg, control))
    Path("wait").touch()
    process.start()
    child.close()
    try:
        wait_for(parent, "start")
        deadline = time.monotonic() + 5
        while not Path("started").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert Path("started").exists()
        control.pause.value = True
        parent.send(None)
        Path("wait").unlink()
        assert wait_for(parent, "result")["success"]
        assert wait_for(parent, "finished")["code"] == 0
        process.join(5)
        assert process.exitcode == 0
        assert len(list(runtime.root.rglob("movie.nfo"))) == 1
        assert len(list(runtime.root.glob("ABC-*/*.mp4"))) == 3
        assert not Path("config/.javsp-service.paused").exists()
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        parent.close()


def service_settings(cfg, interval):
    return cfg.service.model_copy(update={"mode": "service", "scan_interval": interval})


@pytest.mark.parametrize("method", ["move", "link", "local"])
def test_separate_output_uses_same_transaction_and_skips_library(scene, method):
    runtime = scene(1, method, count=1)
    library = runtime.root / "library"
    library.mkdir()
    existing = library / "ABC-999.mp4"
    if method != "local":
        existing.write_bytes(b"previous movie")
    runtime.cfg = validate_config_data({
        "scanner": {"input_directory": str(runtime.root), "minimum_size": 1},
        "summarizer": {
            "move_files": method != "local", "path": {"hard_link": method == "link", "output_directory": str(library)},
        },
    })
    events = []
    control = RunControl(SimpleNamespace(send=events.append), SimpleNamespace(value=False), None)
    assert run_batch(runtime, control) == 0
    assert sum(e["kind"] == "result" for e in events) == 1
    source = runtime.root / "ABC-100" / "ABC-100.mp4"
    assert source.exists() == (method != "move")
    if method == "local":
        assert source.with_name("movie.nfo").exists() and not list(library.iterdir())
    else:
        target, = (library / "#整理完成").rglob("ABC-100.mp4")
        assert target.read_bytes() == b"film" and target.with_name("movie.nfo").exists()
        assert existing.read_bytes() == b"previous movie"
