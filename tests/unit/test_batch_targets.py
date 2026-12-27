"""串行和并发批次共享文件目标冲突规则，使用临时媒体和本地查询替身。"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from javsp.config import load_config
from javsp.crawl import dispatcher
from javsp.datatype import Movie, MovieInfo
from javsp.publish import transaction
from javsp.publish.transaction import FileTransaction
from javsp.workflow.models import JobResult, OutputResult, Stage
from javsp.workflow.pipeline import JobRunner, Pipeline


@pytest.fixture(params=[1, 2], ids=["serial", "concurrent"])
def batch_scene(tmp_path, request, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    for number, color in ((123, "blue"), (124, "red")):
        (source / f"ABC-{number}.mp4").write_bytes(str(number).encode())
        Image.new("RGB", (80, 60), color).save(tmp_path / f"ABC-{number}.jpg")

    def lookup(path, movie):
        return MovieInfo(movie, title="local title", cover=str(tmp_path / f"{movie.dvdid}.jpg"), uncensored=False)

    monkeypatch.setattr(dispatcher, "lookup", lookup)
    cfg = load_config()
    paths = cfg.summarizer.path.model_copy(update={"output_folder_pattern": str(tmp_path / "out")})
    cfg = cfg.model_copy(update={
        "concurrency": cfg.concurrency.model_copy(update={"movies": request.param}),
        "scanner": cfg.scanner.model_copy(update={"minimum_size": 0}),
        "summarizer": cfg.summarizer.model_copy(update={"path": paths}),
    })

    def run(*, move=True, on_result=None):
        settings = cfg.model_copy(update={"summarizer": cfg.summarizer.model_copy(update={"move_files": move})})
        runtime = SimpleNamespace(database_path="mock.sqlite", actor_mapping=None, translator=object())
        return Pipeline(settings, runtime=runtime).run(
            source, review=lambda movies, _: movies.sort(key=lambda movie: movie.dvdid), on_result=on_result,
        )

    return source, run


@pytest.mark.parametrize("move", [True, False])
def test_batch_conflict_keeps_first_artifacts(batch_scene, tmp_path, move):
    source, run = batch_scene
    target = tmp_path / "out" if move else source
    seen, first = [], {}

    def collect(job):
        seen.append(job)
        if len(seen) == 1 and job.success:
            first.update({Path(path): Path(path).read_bytes() for path in job.output.artifacts})

    batch = run(move=move, on_result=collect)
    assert not batch.aborted and batch.exit_code == 1 and not batch.pending
    assert seen == batch.jobs and len(seen) == 2 and seen[0].success
    assert seen[1].error.stage == Stage.COMMIT and "批次目标冲突" in str(seen[1].error)
    assert b"ABC-123" in first[target / "movie.nfo"]
    assert all(path.read_bytes() == data for path, data in first.items())
    assert (source / "ABC-124.mp4").read_bytes() == b"124"
    assert not list(tmp_path.rglob(".javsp-*"))


def test_rolled_back_job_does_not_reserve_targets(batch_scene, tmp_path, monkeypatch):
    source, run = batch_scene
    publish = FileTransaction.publish

    def fail_first(tx, staged, target, expected):
        publish(tx, staged, target, expected)
        if target.endswith(".nfo") and b"ABC-123" in Path(target).read_bytes():
            raise OSError("cannot publish first movie")

    monkeypatch.setattr(FileTransaction, "publish", fail_first)
    batch = run()
    assert not batch.aborted and not batch.jobs[0].success and batch.jobs[1].success
    assert (source / "ABC-123.mp4").read_bytes() == b"123"
    assert b"ABC-124" in (tmp_path / "out" / "movie.nfo").read_bytes()
    assert not list(tmp_path.rglob(".javsp-*"))


def test_result_callback_cancel_preserves_success_and_pending(batch_scene, tmp_path):
    source, run = batch_scene
    seen = []

    def cancel(job):
        seen.append(job)
        raise KeyboardInterrupt()

    batch = run(on_result=cancel)
    assert batch.aborted and batch.exit_code == 1
    assert seen == batch.jobs and len(seen) == 1 and seen[0].success
    assert [movie.dvdid for movie in batch.pending] == ["ABC-124"]
    assert (source / "ABC-124.mp4").read_bytes() == b"124"
    assert not list(tmp_path.rglob(".javsp-*"))


def test_cancel_during_conflict_discard_keeps_job_pending(batch_scene, tmp_path, monkeypatch):
    source, run = batch_scene
    cleanup = FileTransaction.cleanup
    interrupted = False

    def cancel(tx, remove_dirs=False):
        nonlocal interrupted
        if remove_dirs and not interrupted:
            interrupted = True
            raise KeyboardInterrupt()
        return cleanup(tx, remove_dirs)

    monkeypatch.setattr(FileTransaction, "cleanup", cancel)
    batch = run()
    assert interrupted and batch.aborted and len(batch.jobs) == 1 and batch.jobs[0].success
    assert [movie.dvdid for movie in batch.pending] == ["ABC-124"]
    assert (source / "ABC-124.mp4").read_bytes() == b"124"
    assert not list(tmp_path.rglob(".javsp-*"))


def test_custom_components_keep_serial_run(monkeypatch):
    cfg = load_config()
    movies = [Movie("ABC-123"), Movie("ABC-124")]
    runner = JobRunner(cfg, translator=object(), crawler=object())
    visited = []

    def run(movie):
        visited.append(movie)
        return JobResult(movie, OutputResult(movie))

    monkeypatch.setattr(runner, "run", run)
    assert runner.run_batch(movies).exit_code == 0
    assert visited == movies


@pytest.mark.parametrize("manifest_error", [False, True])
def test_incomplete_rollback_always_stops_before_second_commit(batch_scene, tmp_path, monkeypatch, manifest_error):
    source, run = batch_scene
    old = source / "old.txt"
    old.write_bytes(b"keep")
    publish = FileTransaction.publish
    rename = transaction._rename_new

    def fail_after_publish(tx, staged, target, expected):
        publish(tx, staged, target, expected)
        if target.endswith(".nfo"):
            raise OSError("metadata publish failed")

    def fail_rollback(src, dst):
        if Path(dst) == source / "ABC-123.mp4":
            raise PermissionError("cannot restore " + chr(0xdcff))
        rename(src, dst)

    def no_space(*args, **kwargs):
        raise OSError("recovery disk full")

    monkeypatch.setattr(FileTransaction, "publish", fail_after_publish)
    monkeypatch.setattr(transaction, "_rename_new", fail_rollback)
    if manifest_error:
        monkeypatch.setattr(transaction.json, "dump", no_space)
    batch = run()

    assert batch.exit_code == 1 and batch.aborted and not batch.error.recovered
    assert len(batch.jobs) == 1 and [movie.dvdid for movie in batch.pending] == ["ABC-124"]
    assert (source / "ABC-124.mp4").read_bytes() == b"124" and old.read_bytes() == b"keep"
    assert (tmp_path / "out" / "ABC-123.mp4").read_bytes() == b"123"
    assert batch.error.recovery_paths and all(Path(p).is_dir() for p in batch.error.recovery_paths)
    manifest = Path(batch.error.recovery_paths[0]) / "recovery.json"
    if manifest_error:
        assert "recovery disk full" in str(batch.error) and not manifest.exists()
    else:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        assert "metadata publish failed" in data["cause"]
        assert chr(0xdcff) in data["errors"][0]
