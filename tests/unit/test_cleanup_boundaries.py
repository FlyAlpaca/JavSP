"""源目录清理的快照错误、受保护子项、硬链接及运行资源边界。"""

import os
from collections import Counter
from pathlib import Path

import pytest

from javsp.config import load_config
from javsp.publish import source_cleanup
from javsp.publish.source_cleanup import SourceCleanup
from javsp.publish.transaction import FileTransaction
from javsp.scan.file import Scanner
from javsp.workflow.models import BatchResult, ScanResult


@pytest.fixture
def scene(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    cfg = load_config()
    scanner = cfg.scanner.model_copy(update={"minimum_size": 4, "skip_nfo_dir": True})
    return root, cfg.model_copy(update={"scanner": scanner})


@pytest.mark.parametrize("at_root", [False, True])
@pytest.mark.parametrize("failure", ["unreadable", "missing"])
def test_incomplete_file_stamp_protects_source_and_companions(scene, monkeypatch, at_root, failure):
    root, cfg = scene
    folder = root if at_root else root / "group"
    folder.mkdir(exist_ok=True)
    video = folder / "ABC-123.mp4"
    video.write_bytes(b"video")
    subtitle = folder / "ABC-123.srt"
    subtitle.write_bytes(b"subtitle")
    nfo = folder / "old.nfo"
    nfo.write_bytes(b"metadata")
    unrelated = root / "elsewhere.txt"
    unrelated.write_bytes(b"unrelated")
    scan = ScanResult() if at_root else Scanner(cfg).scan(root)
    assert not scan.movies
    stamp = source_cleanup._stamp

    def fail(path):
        if Path(path) == video:
            if failure == "unreadable":
                raise PermissionError("unreadable")
            return None
        return stamp(path)

    with monkeypatch.context() as patch:
        patch.setattr(source_cleanup, "_stamp", fail)
        cleanup = SourceCleanup(root, cfg, scan)
    batch = BatchResult(0)
    cleanup.run(batch)
    assert video.read_bytes() == b"video"
    assert subtitle.read_bytes() == b"subtitle" and nfo.read_bytes() == b"metadata"
    assert unrelated.exists() == at_root
    assert batch.warnings and not batch.aborted


@pytest.mark.parametrize("during_staging", [False, True])
@pytest.mark.parametrize("level", ["parent", "ancestor"])
def test_new_video_above_protected_child_stops_deletion(scene, monkeypatch, during_staging, level):
    root, cfg = scene
    parent = root / "group" / "nested"
    (parent / ".javsp-recovery").mkdir(parents=True)
    (parent / ".javsp-recovery" / "recovery.json").write_bytes(b"keep")
    subtitle = parent / "ABC-123.srt"
    subtitle.write_bytes(b"subtitle")
    unrelated = root / "unrelated.txt"
    unrelated.write_bytes(b"other")
    cleanup = SourceCleanup(root, cfg, ScanResult())
    video = (parent if level == "parent" else parent.parent) / "ABC-123.mp4"
    move = FileTransaction.move

    def add_video(tx, operation):
        move(tx, operation)
        if not video.exists():
            video.write_bytes(b"video")

    if during_staging:
        monkeypatch.setattr(FileTransaction, "move", add_video)
    else:
        video.write_bytes(b"video")
    batch = BatchResult(0)
    cleanup.run(batch)
    assert subtitle.read_bytes() == b"subtitle" and video.read_bytes() == b"video"
    assert unrelated.exists() == during_staging
    assert any(str(video) in warning for warning in batch.warnings) and not batch.aborted
    assert not list(root.glob(".javsp-*"))


def test_protected_parent_scans_are_bounded(scene, monkeypatch):
    root, cfg = scene
    parent = root / "group"
    (parent / ".javsp-recovery").mkdir(parents=True)
    for index in range(50):
        (parent / f"{index}.nfo").write_bytes(b"nfo")
    visits = Counter()
    scandir = os.scandir

    def counted(path):
        if not isinstance(path, int):
            visits[Path(path)] += 1
        return scandir(path)

    monkeypatch.setattr(source_cleanup.os, "scandir", counted)
    SourceCleanup(root, cfg, ScanResult()).run(BatchResult(0))
    assert visits[root] == visits[parent] == 3
    assert list(parent.iterdir()) == [parent / ".javsp-recovery"]


def test_hardlinks_do_not_block_cleanup_of_other_files(scene):
    root, cfg = scene
    first, second = root / "first", root / "second"
    first.mkdir()
    second.mkdir()
    original = first / "old.nfo"
    original.write_bytes(b"linked")
    alias = second / "same.nfo"
    alias.hardlink_to(original)
    for _ in range(2):
        unrelated = first / "old.jpg"
        unrelated.write_bytes(b"image")
        batch = BatchResult(0)
        SourceCleanup(root, cfg, ScanResult()).run(batch)
        assert original.samefile(alias) and original.read_bytes() == b"linked"
        assert not unrelated.exists() and not list(root.glob(".javsp-*"))
        assert any("硬链接" in warning for warning in batch.warnings) and not batch.aborted


@pytest.mark.parametrize("alias", [False, True])
def test_model_directory_and_download_parts_are_protected(scene, tmp_path, monkeypatch, alias):
    root, cfg = scene
    models = root / "data" / "models"
    models.mkdir(parents=True)
    model = models / "model.gguf"
    part = models / ".model.part-v2-0"
    model.write_bytes(b"model")
    part.write_bytes(b"part")
    old = models.parent / "old.txt"
    old.write_bytes(b"old")
    monkeypatch.chdir(tmp_path)
    model_dir = models.relative_to(tmp_path)
    if alias:
        model_dir = tmp_path / "model-link"
        model_dir.symlink_to(models, target_is_directory=True)
    translator = cfg.translator.model_copy(update={"model_dir": model_dir})
    cfg = cfg.model_copy(update={"translator": translator})
    SourceCleanup(root, cfg, ScanResult()).run(BatchResult(0))
    assert model.read_bytes() == b"model" and part.read_bytes() == b"part"
    assert not old.exists()


def test_protected_runtime_files_and_cache_directory(scene):
    root, cfg = scene
    cache = root / "runtime" / "config"
    cache.mkdir(parents=True)
    config = cache.parent / "custom.yml"
    resources = [config, cache / "r18dev.sqlite", cache / "actor-mapping.xml", cache / "actor-mapping.json"]
    for path in resources:
        path.write_bytes(b"resource")
    old = cache.parent / "old.txt"
    old.write_bytes(b"old")
    SourceCleanup(root, cfg, ScanResult(), protected_paths=(cache, config)).run(BatchResult(0))
    assert all(path.read_bytes() == b"resource" for path in resources)
    assert not old.exists()


@pytest.mark.parametrize("failure", ["missing", "loop", "denied"])
def test_cleanup_requires_resolvable_resource_paths(scene, tmp_path, monkeypatch, failure):
    root, cfg = scene
    models = root / "models"
    models.mkdir()
    model = models / "model.gguf"
    model.write_bytes(b"model")
    alias = tmp_path / "model-link"
    if failure == "loop":
        alias.symlink_to(alias)
    elif failure == "denied":
        alias.symlink_to(models, target_is_directory=True)
        readlink = os.readlink

        def denied(path, *args, **kwargs):
            if Path(path) == alias:
                raise PermissionError("readlink denied")
            return readlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "readlink", denied)
    batch = BatchResult(0)
    SourceCleanup(root, cfg, ScanResult(), protected_paths=[alias]).run(batch)
    if failure == "missing":
        assert not model.exists()
    else:
        assert model.read_bytes() == b"model"
        assert any("无法确认运行资源位置" in warning for warning in batch.warnings)
