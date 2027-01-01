from javsp.cli import summarize_batch
from javsp.publish import transaction

"""离线贯通扫描、抓取、合并、规划和输出，验证批次停止边界。"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from lxml import etree
from PIL import Image

from javsp.config import load_config
from javsp.crawl import dispatcher
from javsp.datatype import Movie, MovieInfo
from javsp.runtime import RuntimeContext
from javsp.workflow.models import Stage
from javsp.workflow.pipeline import JobRunner, Pipeline


def run_in_id_order(pipeline, source):
    """批次边界测试需要固定处理顺序，扫描本身不保证文件顺序。"""
    return pipeline.run(source, review=lambda movies, root: movies.sort(key=lambda movie: movie.dvdid))


def local_executor(self, cfg, *, runtime=None, resources=None):
    self.cfg, self.resources = cfg, resources
    self.local_path = "test.sqlite"


@pytest.fixture
def scene(tmp_path, monkeypatch):
    cfg = load_config()
    cfg = cfg.model_copy(
        update={
            "concurrency": cfg.concurrency.model_copy(update={"movies": 1}),
            "scanner": cfg.scanner.model_copy(update={"minimum_size": 0, "skip_nfo_dir": False}),
            "r18dev": cfg.r18dev.model_copy(update={"normalize_actress_name": False}),
            "summarizer": cfg.summarizer.model_copy(
                update={
                    "path": cfg.summarizer.path.model_copy(update={"output_folder_pattern": str(tmp_path / "out" / "{num}")}),
                    "extra_fanarts": cfg.summarizer.extra_fanarts.model_copy(update={"enabled": False}),
                }
            ),
        }
    )
    source = tmp_path / "src"
    source.mkdir()
    for identity in ("ABC-123", "ABC-124"):
        (source / f"{identity}.mp4").write_bytes(identity.encode())
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (800, 600), "blue").save(cover)

    def parse(path, info):
        info.title, info.cover = "local title", str(cover)
        info.uncensored = False
        return info

    lookup_calls = []
    def lookup(path, movie):
        lookup_calls.append(movie.dvdid)
        return parse(path, MovieInfo(movie))
    monkeypatch.setattr(dispatcher, "lookup", lookup)
    # 使用本地查询替身，不读取真实数据库或执行启动下载。
    monkeypatch.setattr(dispatcher.CrawlerExecutor, "__init__", local_executor)
    return cfg, source, lookup_calls


def test_offline_pipeline_end_to_end(scene, tmp_path):
    cfg, source, lookup_calls = scene
    events = []
    result = run_in_id_order(Pipeline(cfg, events.append, translator=SimpleNamespace(translate=lambda text, field: text)), source)
    assert result.exit_code == 0 and len(result.jobs) == 2
    assert result.scan.movies == [job.movie for job in result.jobs]
    for job in result.jobs:
        target = tmp_path / "out" / job.movie.dvdid
        assert (target / "movie.nfo").exists()
        assert Path(job.movie.files[0]).read_bytes() == job.movie.dvdid.encode()
        assert job.movie.info.field_sources["title"] == "r18dev"
    assert lookup_calls == ["ABC-123", "ABC-124"]
    assert [e.stage for e in events] == [Stage.SCAN] + [
        Stage.CRAWL,
        Stage.CRAWL,
        Stage.MERGE,
        Stage.TRANSLATE,
        Stage.PLAN,
        Stage.PREPARE,
        Stage.COMMIT,
        Stage.DONE,
    ] * 2
    successful, stats = summarize_batch(result, True)
    assert len(successful) == stats["success"] == 2 and stats["failed"] == 0
    assert len(stats["filemove_list"]) == 2
    assert source.is_dir()


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_pipeline_logs_one_completion_or_cover_error_per_movie(scene, monkeypatch, caplog, concurrent, failure):
    from javsp.cli import ProgressDisplay
    from javsp.publish import media

    caplog.set_level("INFO")
    cfg, source, _ = scene
    if concurrent:
        cfg = concurrent_config(cfg)
    if failure:
        def failed_download(*args, **kwargs):
            raise OSError("download unavailable")
        monkeypatch.setattr(media, "download", failed_download)
    display = ProgressDisplay()
    display.terminal = False
    batch = run_in_id_order(Pipeline(cfg, display.on_event, translator=object()), source)
    records = [record.message for record in caplog.records if record.name.startswith("javsp.")]
    for job in batch.jobs:
        identity = job.movie.dvdid
        if failure:
            assert not job.success and "download unavailable" in str(job.error)
            errors = [message for message in records if identity in message and "下载封面图片失败" in message]
            assert len(errors) == 1 and "整理失败" in errors[0]
        else:
            assert job.success
            completions = [message for message in records if identity in message and "整理完成" in message]
            assert len(completions) == 1 and job.movie.save_dir in completions[0]


def test_local_translation_updates_nfo_and_directory_name(scene, tmp_path, monkeypatch):
    cfg, source, _ = scene
    path_cfg = cfg.summarizer.path.model_copy(update={"output_folder_pattern": str(tmp_path / "out" / "{num} {title}")})
    cfg = cfg.model_copy(update={"summarizer": cfg.summarizer.model_copy(update={"path": path_cfg})})
    original = dispatcher.lookup

    def parse(path, info):
        info = original(path, info)
        info.title = "日本語タイトル"
        info.plot = "日本語の紹介。"
        return info

    class Translator:
        def translate(self, text, field):
            return {"title": "中文标题", "plot": "中文简介。"}[field]

    monkeypatch.setattr(dispatcher, "lookup", parse)
    result = run_in_id_order(Pipeline(cfg, translator=Translator()), source)
    assert result.exit_code == 0
    target = tmp_path / "out" / "ABC-123 中文标题"
    nfo = etree.parse(str(target / "movie.nfo"))
    assert nfo.xpath("/movie/title/text()") == ["ABC-123 中文标题"]
    assert nfo.xpath("/movie/originaltitle/text()") == ["日本語タイトル"]
    assert nfo.xpath("/movie/plot/text()") == ["中文简介。"]


def test_batch_continues_after_crawl_failure(scene, monkeypatch):
    cfg, source, lookup_calls = scene
    parser = dispatcher.lookup

    def parse(path, info):
        if info.dvdid == "ABC-123":
            return None
        return parser(path, info)

    monkeypatch.setattr(dispatcher, "lookup", parse)
    result = run_in_id_order(Pipeline(cfg, translator=SimpleNamespace(translate=lambda text, field: text)), source)
    assert result.exit_code == 1 and not result.aborted
    assert result.jobs[0].error.stage == Stage.CRAWL
    assert result.jobs[1].success
    assert lookup_calls == ["ABC-124"]
    assert (source / "ABC-123.mp4").exists()


@pytest.mark.parametrize("failure", ["publish", "cancel", "recovery"])
def test_batch_recovery_and_stop_policy(scene, tmp_path, monkeypatch, failure):
    cfg, source, lookup_calls = scene
    publish = transaction.FileTransaction.publish

    def fail(tx, staged, target, stamp):
        publish(tx, staged, target, stamp)
        if "ABC-123" in target:
            if failure == "cancel":
                raise KeyboardInterrupt()
            if failure == "recovery":
                Path(target).write_bytes(b"external content")
            raise OSError("output failed")

    monkeypatch.setattr(transaction.FileTransaction, "publish", fail)
    result = run_in_id_order(Pipeline(cfg, translator=SimpleNamespace(translate=lambda text, field: text)), source)
    assert result.exit_code == 1
    assert result.jobs[0].error.stage == Stage.COMMIT
    assert (source / "ABC-123.mp4").read_bytes() == b"ABC-123"
    if failure == "publish":
        assert not result.aborted and len(result.jobs) == 2
        assert result.jobs[1].success
    else:
        assert result.aborted and len(result.jobs) == 1 and len(result.pending) == 1
        assert (source / "ABC-124.mp4").exists()
        assert not (tmp_path / "out" / "ABC-124").exists()


def test_cancel_between_jobs_keeps_successful_commit(scene, monkeypatch):
    cfg, source, _ = scene

    def cancel(event):
        if event.stage == Stage.DONE:
            raise KeyboardInterrupt()

    result = run_in_id_order(Pipeline(cfg, cancel, translator=SimpleNamespace(translate=lambda text, field: text)), source)
    assert result.aborted and result.exit_code == 1
    assert result.jobs[0].success and len(result.pending) == 1
    assert result.error.stage == Stage.DONE
    assert (source / "ABC-124.mp4").exists()


def test_runner_does_not_publish_metadata_on_failure(scene):
    cfg, source, _ = scene
    movie = Movie("ABC-123")
    movie.files = [str(source / "ABC-123.mp4")]
    cfg = cfg.model_copy(update={"r18dev": cfg.r18dev.model_copy(update={"required_keys": ["plot"]})})
    job = JobRunner(cfg, translator=SimpleNamespace(translate=lambda text, field: text)).run(movie)
    assert job.error.stage == Stage.MERGE
    assert movie.info is None and movie.save_dir is None


def test_cancel_after_commit_keeps_successful_result(scene, tmp_path, monkeypatch):
    cfg, source, _ = scene
    cleanup = transaction.FileTransaction.cleanup
    interrupted = False

    def cancel(tx, remove_dirs=False):
        nonlocal interrupted
        result = cleanup(tx, remove_dirs)
        if not remove_dirs and not interrupted:
            interrupted = True
            raise KeyboardInterrupt("cancel after commit")
        return result

    monkeypatch.setattr(transaction.FileTransaction, "cleanup", cancel)
    result = run_in_id_order(Pipeline(cfg, translator=SimpleNamespace(translate=lambda text, field: text)), source)
    assert result.aborted and result.exit_code == 1
    assert result.jobs[0].success and len(result.jobs) == 1
    assert result.jobs[0].movie.files == [str(tmp_path / "out" / "ABC-123" / "ABC-123.mp4")]
    assert (tmp_path / "out" / "ABC-123" / "movie.nfo").exists()
    assert len(result.pending) == 1 and (source / "ABC-124.mp4").exists()
    assert summarize_batch(result)[1]["success"] == 1


def test_relative_output_uses_scan_root_without_chdir(scene, monkeypatch, tmp_path):
    cfg, source, _ = scene
    path = cfg.summarizer.path.model_copy(update={'output_folder_pattern': '#整理完成/{num}'})
    cfg = cfg.model_copy(update={'summarizer': cfg.summarizer.model_copy(update={'path': path})})
    unrelated = tmp_path / 'unrelated'
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    before = Path.cwd()
    translator = SimpleNamespace(translate=lambda text, field: text)
    batch = run_in_id_order(Pipeline(cfg, translator=translator), source)
    assert batch.exit_code == 0
    assert Path.cwd() == before
    for job in batch.jobs:
        target = source / '#整理完成' / job.movie.dvdid
        assert Path(job.movie.save_dir) == target
        assert (target / 'movie.nfo').exists()
    assert list(unrelated.iterdir()) == []


def test_pipeline_requires_prepared_translator(scene):
    cfg, source, _ = scene
    movie = Movie('ABC-123')
    movie.files = [str(source / 'ABC-123.mp4')]
    with pytest.raises(ValueError, match='翻译器未初始化'):
        JobRunner(cfg).run(movie)
    assert Path(movie.files[0]).exists()
    assert movie.info is None


def test_scan_progress_callback_failure_does_not_abort(scene):
    cfg, source, _ = scene

    def failed_callback(event):
        raise ValueError('display unavailable')

    batch = run_in_id_order(Pipeline(cfg, failed_callback, translator=object()), source)
    assert batch.exit_code == 0


def test_pipeline_cleans_shared_nested_source_directory_after_all_jobs(scene):
    cfg, source, _ = scene
    group = source / "group"
    disc = group / "disc"
    disc.mkdir(parents=True)
    for video in source.glob("*.mp4"):
        video.rename(disc / video.name)
    (group / "old.nfo").write_bytes(b"old")
    (disc / "unmatched.ass").write_bytes(b"ordinary subtitle")
    observed = []
    batch = Pipeline(cfg, translator=object()).run(
        source, on_result=lambda job: observed.append(group.is_dir()),
    )
    assert batch.exit_code == 0 and len(batch.jobs) == 2
    assert observed == [True, True]
    assert not group.exists() and source.is_dir() and not batch.warnings


@pytest.mark.parametrize("blocker", ["unrecognized", "small", "duplicate", "failed", "conflict_subtitle"])
def test_pipeline_keeps_source_directory_with_unprocessed_files(scene, tmp_path, monkeypatch, blocker):
    cfg, source, _ = scene
    group = source / "group"
    group.mkdir()
    (source / "ABC-123.mp4").rename(group / "ABC-123.mp4")
    (group / "notes.txt").write_bytes(b"keep")
    if blocker == "unrecognized":
        (group / "unknown-video.mp4").write_bytes(b"unrecognized")
    elif blocker == "small":
        (group / "ABC-125.mp4").write_bytes(b"x")
        cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"minimum_size": 4})})
    elif blocker == "duplicate":
        (source / "ABC-125.mp4").write_bytes(b"one")
        (group / "ABC-125.mp4").write_bytes(b"two")
    elif blocker == "failed":
        (group / "ABC-125.mp4").write_bytes(b"failed")
        parser = dispatcher.lookup
        def parse(path, info):
            if info.dvdid == "ABC-125":
                return None
            return parser(path, info)
        monkeypatch.setattr(dispatcher, "lookup", parse)
    else:
        (group / "ABC-123.srt").write_bytes(b"source subtitle")
        destination = tmp_path / "out" / "ABC-123"
        destination.mkdir(parents=True)
        (destination / "ABC-123.srt").write_bytes(b"existing subtitle")
    batch = Pipeline(cfg, translator=object()).run(source)
    if blocker in ("duplicate", "failed"):
        assert group.is_dir() and (group / "notes.txt").read_bytes() == b"keep"
    elif blocker == "conflict_subtitle":
        assert group.is_dir() and not (group / "notes.txt").exists()
    else:
        assert not group.exists()
    if blocker == "unrecognized":
        assert batch.scan.unrecognized
    elif blocker == "small":
        assert str(group / "ABC-125.mp4") in batch.scan.skipped
    elif blocker == "duplicate":
        assert batch.scan.duplicates
    elif blocker == "failed":
        assert batch.exit_code == 1 and not batch.aborted
    else:
        job = next(job for job in batch.jobs if job.movie.dvdid == "ABC-123")
        assert job.success and job.output.skipped_files == [str(group / "ABC-123.srt")]
        assert (group / "ABC-123.srt").read_bytes() == b"source subtitle"


def test_pipeline_failure_protects_failed_directory_and_cleans_successful_sibling(scene, monkeypatch):
    cfg, source, _ = scene
    parent = source / "group"
    failed, completed = parent / "failed", parent / "completed"
    historical = source / "historical"
    historical.mkdir()
    (historical / "old.nfo").write_bytes(b"old")
    (source / "old.jpg").write_bytes(b"old")
    for directory, identity in ((failed, "ABC-123"), (completed, "ABC-124")):
        directory.mkdir(parents=True)
        (source / f"{identity}.mp4").rename(directory / f"{identity}.mp4")
        (directory / "notes.txt").write_bytes(b"notes")
    parser = dispatcher.lookup
    def parse(path, info):
        if info.dvdid == "ABC-123":
            return None
        return parser(path, info)
    monkeypatch.setattr(dispatcher, "lookup", parse)
    batch = run_in_id_order(Pipeline(cfg, translator=object()), source)
    assert batch.exit_code == 1 and not batch.aborted
    assert failed.is_dir() and parent.is_dir() and not completed.exists()
    assert (failed / "notes.txt").read_bytes() == b"notes"
    assert not historical.exists() and not (source / "old.jpg").exists()


def test_cancelled_pipeline_retains_completed_source_directory(scene, monkeypatch):
    cfg, source, _ = scene
    group = source / "group"
    group.mkdir()
    (source / "ABC-123.mp4").rename(group / "ABC-123.mp4")
    (group / "notes.txt").write_bytes(b"keep")
    def cancel(event):
        if event.stage == Stage.DONE:
            raise KeyboardInterrupt()
    batch = run_in_id_order(Pipeline(cfg, cancel, translator=object()), source)
    assert batch.aborted and batch.jobs[0].success
    assert group.is_dir() and (group / "notes.txt").read_bytes() == b"keep"


def concurrent_config(cfg, *, movies=3):
    return cfg.model_copy(update={
        "concurrency": cfg.concurrency.model_copy(update={"movies": movies}),
    })


def test_concurrent_preparation_is_bounded_and_commits_in_order(scene, monkeypatch, tmp_path):
    import threading

    from javsp.publish.output import OutputExecutor

    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    for number in range(125, 129):
        (source / f"ABC-{number}.mp4").write_bytes(str(number).encode())
    barrier = threading.Barrier(3, timeout=5)
    prepare = OutputExecutor._prepare
    threads, commits, callbacks = set(), [], []
    main = threading.current_thread()

    def concurrent_prepare(self, plan, tx):
        threads.add(threading.current_thread())
        if int(plan.movie.dvdid.split("-")[1]) < 126:
            barrier.wait()
        return prepare(self, plan, tx)

    def event(event):
        callbacks.append(threading.current_thread())
        if event.stage == Stage.COMMIT:
            commits.append(event.movie_id)

    monkeypatch.setattr(OutputExecutor, "_prepare", concurrent_prepare)
    batch = Pipeline(cfg, event, translator=object()).run(
        source, review=lambda movies, _: movies.sort(key=lambda movie: movie.dvdid),
        on_result=lambda job: callbacks.append(threading.current_thread()),
    )
    assert batch.exit_code == 0 and len(batch.jobs) == 6
    assert commits == [f"ABC-{number}" for number in range(123, 129)]
    assert len(threads) == 3 and all(not thread.is_alive() for thread in threads)
    assert callbacks and all(thread is main for thread in callbacks)
    assert [job.task_id for job in batch.jobs] == [str(i) for i in range(1, 7)]
    assert not list(tmp_path.rglob(".javsp-*"))


@pytest.mark.parametrize("failure", ["publish", "cancel", "recovery", "after_commit"])
def test_concurrent_batch_failure_and_cancellation(scene, tmp_path, monkeypatch, failure):
    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    publish = transaction.FileTransaction.publish
    cleanup = transaction.FileTransaction.cleanup

    def fail(tx, staged, target, stamp):
        publish(tx, staged, target, stamp)
        if "ABC-123" in target:
            if failure == "cancel":
                raise KeyboardInterrupt()
            if failure == "recovery":
                Path(target).write_bytes(b"external content")
            if failure != "after_commit":
                raise OSError("output failed")

    def cancel_after_commit(tx, remove_dirs=False):
        result = cleanup(tx, remove_dirs)
        if not remove_dirs:
            raise KeyboardInterrupt("after commit")
        return result

    monkeypatch.setattr(transaction.FileTransaction, "publish", fail)
    if failure == "after_commit":
        monkeypatch.setattr(transaction.FileTransaction, "cleanup", cancel_after_commit)
    batch = run_in_id_order(Pipeline(cfg, translator=object()), source)
    assert batch.exit_code == 1
    if failure == "publish":
        assert not batch.aborted and len(batch.jobs) == 2 and batch.jobs[1].success
    else:
        assert batch.aborted and len(batch.jobs) == 1 and len(batch.pending) == 1
        assert (source / "ABC-124.mp4").exists()
        assert not (tmp_path / "out" / "ABC-124").exists()
    if failure == "after_commit":
        assert batch.jobs[0].success and (tmp_path / "out" / "ABC-123" / "movie.nfo").exists()
    else:
        assert (source / "ABC-123.mp4").exists()
    if failure == "recovery":
        assert batch.jobs[0].error.recovery_paths
        assert list(tmp_path.rglob("recovery.json"))
    else:
        assert not list(tmp_path.rglob(".javsp-*"))


def test_concurrent_batch_target_conflict_keeps_first_outputs(scene, tmp_path):
    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    path = cfg.summarizer.path.model_copy(update={"output_folder_pattern": str(tmp_path / "out")})
    cfg = cfg.model_copy(update={"summarizer": cfg.summarizer.model_copy(update={"path": path})})
    batch = run_in_id_order(Pipeline(cfg, translator=object()), source)
    assert not batch.aborted and batch.exit_code == 1
    assert batch.jobs[0].success and "批次目标冲突" in str(batch.jobs[1].error)
    assert "ABC-123" in (tmp_path / "out" / "movie.nfo").read_text()
    assert (source / "ABC-124.mp4").exists()
    assert not list(tmp_path.rglob(".javsp-*"))


def test_concurrent_cancel_waits_for_actual_writer_before_cleanup(scene, tmp_path, monkeypatch):
    import threading

    from javsp.publish.output import OutputExecutor
    from javsp.workflow.models import StageEvent

    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    started, interrupted, release = threading.Event(), threading.Event(), threading.Event()
    prepare = OutputExecutor._prepare
    workers, workspaces, observations = [], [], []

    def blocked_prepare(self, plan, tx):
        result = prepare(self, plan, tx)
        if plan.movie.dvdid == "ABC-123":
            workers.append(threading.current_thread())
            workspaces.extend(tx.workspaces.values())
            started.set()
            self.on_event(StageEvent("ABC-123", Stage.PREPARE, "blocked"))
            assert release.wait(5)
            # 模拟取消发生后仍在写入的在途任务。
            (Path(workspaces[0]) / "late-write").write_bytes(b"done")
        return result

    def event(event):
        if event.detail == "blocked":
            interrupted.set()
            raise KeyboardInterrupt()

    def inspect():
        try:
            assert started.wait(5) and interrupted.wait(5)
            observations.append(all(Path(path).is_dir() for path in workspaces))
            observations.append(workers[0].is_alive())
        finally:
            release.set()

    monkeypatch.setattr(OutputExecutor, "_prepare", blocked_prepare)
    observer = threading.Thread(target=inspect)
    observer.start()
    try:
        batch = run_in_id_order(Pipeline(cfg, event, translator=object()), source)
    finally:
        release.set()
        observer.join(5)
    assert observations == [True, True]
    assert batch.aborted and not batch.jobs and len(batch.pending) == 2
    assert all(not worker.is_alive() for worker in workers)
    assert len(list(source.glob("*.mp4"))) == 2
    assert not list(tmp_path.rglob(".javsp-*"))


def test_later_preparation_cancellation_stops_earlier_commit(scene, monkeypatch, tmp_path):
    import threading

    from javsp.publish.output import OutputExecutor

    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    ready = threading.Event()
    prepare = OutputExecutor._prepare

    def fail_later(self, plan, tx):
        if plan.movie.dvdid == "ABC-124":
            ready.set()
            raise KeyboardInterrupt("later worker")
        assert ready.wait(5)
        return prepare(self, plan, tx)

    monkeypatch.setattr(OutputExecutor, "_prepare", fail_later)
    batch = run_in_id_order(Pipeline(cfg, translator=object()), source)
    assert batch.aborted and len(batch.jobs) == 1 and batch.jobs[0].movie.dvdid == "ABC-124"
    assert [movie.dvdid for movie in batch.pending] == ["ABC-123"]
    assert len(list(source.glob("*.mp4"))) == 2
    assert not list(tmp_path.rglob(".javsp-*"))


def test_batch_throughput_with_local_http(scene, tmp_path, monkeypatch):
    import io
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    cfg, source, _ = scene
    image = io.BytesIO()
    Image.new("RGB", (80, 60), "blue").save(image, format="JPEG")
    payload = image.getvalue()
    lock = threading.Lock()
    active, maximum = 0, 0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(active, maximum)
            try:
                time.sleep(0.08)
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            finally:
                with lock:
                    active -= 1

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    service = threading.Thread(target=server.serve_forever)
    service.start()
    def parse(path, movie):
        info = MovieInfo(movie)
        info.title, info.cover = "local title", f"http://127.0.0.1:{server.server_port}/cover.jpg"
        info.uncensored = False
        return info
    monkeypatch.setattr(dispatcher, "lookup", parse)
    results = []
    try:
        for count in (1, 3):
            root = source / str(count)
            root.mkdir()
            for number in range(130, 139):
                (root / f"ABC-{number}.mp4").write_bytes(b"test")
            run_cfg = concurrent_config(cfg, movies=count)
            path = run_cfg.summarizer.path.model_copy(update={"output_folder_pattern": str(tmp_path / f"out-{count}" / "{num}")})
            run_cfg = run_cfg.model_copy(update={"summarizer": run_cfg.summarizer.model_copy(update={"path": path})})
            maximum = 0
            start = time.monotonic()
            batch = Pipeline(run_cfg, translator=object()).run(root)
            elapsed = time.monotonic() - start
            assert batch.exit_code == 0 and len(batch.jobs) == 9
            assert maximum == count
            results.append((count, elapsed, maximum))
    finally:
        server.shutdown()
        service.join(5)
        server.server_close()
    print("本地 HTTP 模拟，9 部影片: " + "; ".join(
        f"movies={count}, {elapsed:.3f}s, 峰值请求={maximum}" for count, elapsed, maximum in results
    ))


def test_prepared_jobs_hold_window_until_first_commit(scene, tmp_path, monkeypatch):
    import threading

    from javsp.publish.output import OutputExecutor

    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    for number in range(125, 129):
        (source / f"ABC-{number}.mp4").write_bytes(b"test")
    first, two_prepared, release = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    started, prepared = set(), set()
    observations = []
    original = OutputExecutor._prepare

    def prepare(self, plan, tx):
        with lock:
            started.add(plan.movie.dvdid)
        result = original(self, plan, tx)
        if plan.movie.dvdid == "ABC-123":
            first.set()
            assert release.wait(5)
        else:
            with lock:
                prepared.add(plan.movie.dvdid)
                if len(prepared) == 2:
                    two_prepared.set()
        return result

    def inspect():
        try:
            if first.wait(5) and two_prepared.wait(5):
                with lock:
                    observations.append(set(started))
                observations.append(len(list(source.glob("*.mp4"))))
        finally:
            release.set()

    monkeypatch.setattr(OutputExecutor, "_prepare", prepare)
    observer = threading.Thread(target=inspect)
    observer.start()
    try:
        batch = run_in_id_order(Pipeline(cfg, translator=object()), source)
    finally:
        release.set()
        observer.join(5)
    assert observations == [{"ABC-123", "ABC-124", "ABC-125"}, 6]
    assert batch.exit_code == 0 and len(batch.jobs) == 6
    assert not list(tmp_path.rglob(".javsp-*"))


def test_concurrent_commit_callback_cancels_before_file_moves(scene, monkeypatch, tmp_path):
    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    def event(event):
        if event.stage == Stage.COMMIT:
            raise KeyboardInterrupt("before commit")
    batch = run_in_id_order(Pipeline(cfg, event, translator=object()), source)
    assert batch.aborted and batch.exit_code == 1
    assert len(list(source.glob("*.mp4"))) == 2
    assert not list((tmp_path / "out").glob("*"))
    assert not list(tmp_path.rglob(".javsp-*"))


def test_stop_arriving_at_commit_boundary_keeps_job_pending(scene, monkeypatch, tmp_path):
    from javsp.publish.output import OutputExecutor

    cfg, source, _ = scene
    cfg = concurrent_config(cfg)
    commit = OutputExecutor.commit
    def stopped_commit(self, prepared):
        self.resources.stopped.set()
        return commit(self, prepared)
    monkeypatch.setattr(OutputExecutor, "commit", stopped_commit)
    batch = run_in_id_order(Pipeline(cfg, translator=object()), source)
    assert batch.aborted and not batch.jobs and len(batch.pending) == 2
    assert len(list(source.glob("*.mp4"))) == 2 and not list(tmp_path.rglob(".javsp-*"))


def test_empty_pipeline_reaches_cleanup_and_review_without_processing(scene):
    from javsp.cli import ProgressDisplay
    from javsp.scan.file import Scanner

    cfg, source, _ = scene
    for video in source.glob("*.mp4"):
        video.unlink()
    historical = source / "historical"
    historical.mkdir()
    (historical / "old.nfo").write_bytes(b"old")
    (source / "poster.jpg").write_bytes(b"old")
    cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"skip_nfo_dir": True})})
    scan = Scanner(cfg).scan(source)
    assert not scan.movies and (historical / "old.nfo").exists()
    with ProgressDisplay() as display:
        batch = Pipeline(cfg, translator=object()).run(source, review=display.review)
    assert batch.total == 0 and not batch.jobs and batch.exit_code == 0
    assert list(source.iterdir()) == []


@pytest.mark.parametrize("failure", ["walk", "nfo"])
def test_scan_error_prevents_end_cleanup(scene, monkeypatch, failure):
    import os

    from javsp.scan import file as scanner_file

    cfg, source, _ = scene
    historical = source / "historical"
    historical.mkdir()
    (historical / "old.nfo").write_bytes(b"keep")
    if failure == "nfo":
        cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"skip_nfo_dir": True})})
    unreadable = historical if failure == "nfo" else source
    scandir = os.scandir

    def fail_scandir(path):
        if Path(path) == unreadable:
            raise PermissionError("unreadable directory")
        return scandir(path)

    monkeypatch.setattr(scanner_file.os, "scandir", fail_scandir)
    with pytest.raises(PermissionError, match="unreadable directory"):
        Pipeline(cfg, translator=object()).run(source)
    assert (historical / "old.nfo").read_bytes() == b"keep"
    assert (source / "ABC-123.mp4").exists()


@pytest.mark.parametrize("stems", [("movie",), ("CD1", "CD2"), ("CD01", "CD02")])
def test_parent_id_keeps_matching_subtitles_and_small_last_disc(scene, tmp_path, stems):
    cfg, source, _ = scene
    cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"minimum_size": 4})})
    folder = source / "XYZ-123"
    folder.mkdir()
    for index, stem in enumerate(stems):
        (folder / f"{stem}.mp4").write_bytes(b"main" if index == 0 else b"end")
        (folder / f"{stem}.srt").write_text(stem)
    (folder / "广告.mp4").write_bytes(b"x")
    batch = Pipeline(cfg, translator=object()).run(source)
    assert batch.exit_code == 0 and batch.total == 3
    for index, stem in enumerate(stems):
        suffix = f"-CD{index + 1}" if len(stems) > 1 else ""
        target = tmp_path / "out" / "XYZ-123" / f"XYZ-123{suffix}"
        assert target.with_suffix(".mp4").read_bytes() == (b"main" if index == 0 else b"end")
        assert target.with_suffix(".srt").read_text() == stem
    assert not folder.exists()


def test_ambiguous_small_disc_is_not_cleaned(scene):
    cfg, source, _ = scene
    cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"minimum_size": 4})})
    folder = source / "XYZ-123"
    folder.mkdir()
    (folder / "CD1.mp4").write_bytes(b"main")
    (folder / "CD3.mp4").write_bytes(b"end")
    result = Pipeline(cfg, translator=object()).run(source)
    assert "XYZ-123" in result.scan.duplicates
    assert (folder / "CD1.mp4").read_bytes() == b"main"
    assert (folder / "CD3.mp4").read_bytes() == b"end"


def test_configured_uppercase_extension_survives_scan_and_cleanup(scene, tmp_path):
    from javsp.config import Cfg

    cfg, source, _ = scene
    data = cfg.model_dump()
    data["scanner"]["filename_extensions"] = [" .MP4 "]
    (source / "ABC-123.mp4").rename(source / "ABC-123.MP4")
    batch = Pipeline(Cfg.model_validate(data), translator=object()).run(source)
    assert batch.exit_code == 0 and batch.total == 2
    assert (tmp_path / "out" / "ABC-123" / "ABC-123.MP4").read_bytes() == b"ABC-123"


@pytest.mark.parametrize("other_disc", [True, False])
def test_small_disc_and_its_subtitles_survive_cleanup_in_another_directory(scene, other_disc):
    cfg, source, _ = scene
    cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"minimum_size": 4})})
    if other_disc:
        (source / "first").mkdir()
        (source / "first" / "XYZ-123-CD1.mp4").write_bytes(b"main")
    separate = source / "second"
    separate.mkdir()
    (separate / "XYZ-123-CD2.mp4").write_bytes(b"end")
    (separate / "XYZ-123-CD2.chs.srt").write_text("caption")
    result = Pipeline(cfg, translator=object()).run(source)
    assert not result.aborted and result.warnings
    assert (separate / "XYZ-123-CD2.mp4").read_bytes() == b"end"
    assert (separate / "XYZ-123-CD2.chs.srt").read_text() == "caption"


def test_parent_id_language_subtitles_follow_disc_and_unknown_tag_survives(scene, tmp_path):
    cfg, source, _ = scene
    folder = source / "XYZ-123"
    folder.mkdir()
    for disc in (1, 2):
        (folder / f"CD0{disc}.mp4").write_bytes(b"video")
        (folder / f"CD0{disc}.chs.srt").write_text(str(disc))
    (folder / "CD01.unknown.srt").write_text("unresolved")
    result = Pipeline(cfg, translator=object()).run(source)
    assert result.exit_code == 0
    for disc in (1, 2):
        assert (tmp_path / "out" / "XYZ-123" / f"XYZ-123-CD{disc}.chs.srt").read_text() == str(disc)
    assert (folder / "CD01.unknown.srt").read_text() == "unresolved"


@pytest.mark.parametrize("settings", ["", "scanner: {}"])
def test_empty_batch_keeps_active_config_and_caches_under_scan_root(tmp_path, settings):
    from javsp.runtime import RuntimeContext

    root = tmp_path / "library"
    base = root / "run"
    cache = base / "config"
    cache.mkdir(parents=True)
    custom = root / "custom.yml"
    custom.write_text(settings)
    cfg = load_config(["-c", str(custom)]).model_copy()
    runtime = RuntimeContext.create(cfg, base_dir=base)
    runtime.database_path = root / "elsewhere.sqlite"
    resources = [runtime.database_cache_path, runtime.actor_mapping_path, runtime.database_path, cache / "cache.part-v2-0"]
    for resource in resources:
        resource.write_bytes(b"active")
    (root / "old.txt").write_text("old")
    batch = Pipeline(cfg, translator=object(), runtime=runtime).run(root)
    assert batch.exit_code == 0 and not (root / "old.txt").exists()
    assert custom.read_text() == settings
    assert all(path.read_bytes() == b"active" for path in resources)


@pytest.mark.parametrize("mode", ["move", "hardlink", "inplace"])
def test_service_selects_only_ready_movies_and_preserves_residuals(scene, tmp_path, mode):
    from javsp.service.queue import Queue
    from javsp.service.worker import run_selected

    cfg, source, calls = scene
    if mode == "inplace":
        cfg = cfg.model_copy(update={"summarizer": cfg.summarizer.model_copy(update={"move_files": False})})
    if mode == "hardlink":
        path = cfg.summarizer.path.model_copy(update={"hard_link": True, "output_folder_pattern": str(source / "{num}")})
        cfg = cfg.model_copy(update={"summarizer": cfg.summarizer.model_copy(update={"path": path})})
    runtime = RuntimeContext(cfg, tmp_path, root=source, translator=object())
    first = source / "ABC-123.mp4"
    parent = source / "waiting"
    parent.mkdir()
    key = str(first.rename(parent / first.name))
    (source / "old.nfo").write_bytes(b"stay")
    state = tmp_path / "state.json"
    tasks = Queue(cfg, source, state)
    tasks.scan()
    active = {key: tasks.pending[key]}
    results, aborted = run_selected(runtime, active, tmp_path / "pause")
    assert not aborted and results[0][:2] == (key, "success")
    assert calls == ["ABC-123"]
    assert parent.exists() == (mode != "move")
    assert (source / "old.nfo").read_bytes() == b"stay"
    assert (source / "ABC-124.mp4").is_file()
    tasks.complete(active, results)
    restarted = Queue(cfg, source, state)
    restarted.scan()
    assert list(restarted.pending) == [str(source / "ABC-124.mp4")]


@pytest.mark.parametrize("concurrent", [True, False])
def test_service_rechecks_before_commit_and_rolls_back_staging(scene, tmp_path, monkeypatch, concurrent):
    from javsp.publish.output import OutputExecutor
    from javsp.service.queue import Queue
    from javsp.service.worker import run_selected

    cfg, source, _ = scene
    if concurrent:
        cfg = concurrent_config(cfg)
    tasks = Queue(cfg, source, tmp_path / "state.json")
    tasks.scan()
    original = OutputExecutor.commit

    def changed(self, prepared):
        Path(prepared.plan.movie.files[0]).with_suffix(".srt").write_text("new")
        return original(self, prepared)

    monkeypatch.setattr(OutputExecutor, "commit", changed)
    runtime = RuntimeContext(cfg, tmp_path, root=source, translator=object())
    results, aborted = run_selected(runtime, tasks.pending, tmp_path / "pause")
    assert not aborted and [status for _, status, _ in results] == ["changed", "changed"]
    assert len(list(source.glob("*.mp4"))) == len(list(source.glob("*.srt"))) == 2
    assert not list(tmp_path.rglob("*.nfo")) and not list(tmp_path.rglob(".javsp-*"))


def test_service_pauses_after_incomplete_recovery(scene, tmp_path, monkeypatch):
    from javsp.service.queue import Queue
    from javsp.service.worker import run_selected

    cfg, source, _ = scene
    tasks = Queue(cfg, source, tmp_path / "state.json")
    tasks.scan()
    pause = tmp_path / "pause"
    original = transaction.FileTransaction.publish

    def conflict(tx, staged, target, stamp):
        original(tx, staged, target, stamp)
        Path(target).write_bytes(b"external content")
        raise OSError("publish")

    monkeypatch.setattr(transaction.FileTransaction, "publish", conflict)
    runtime = RuntimeContext(cfg, tmp_path, root=source, translator=object())
    results, aborted = run_selected(runtime, tasks.pending, pause)
    assert aborted and len(results) == 1 and pause.is_file()
    assert list(tmp_path.rglob("recovery.json"))
