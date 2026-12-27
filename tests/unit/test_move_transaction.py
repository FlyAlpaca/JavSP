from javsp.config import load_config
from javsp.publish import transaction
from javsp.publish.output import OutputExecutor

"""文件移动失败时整组回滚，保留原始内容。"""

import errno
import json
from pathlib import Path

import pytest

from javsp.datatype import Movie
from javsp.publish import output


@pytest.fixture
def scene(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    movie = Movie("ABC-123")
    movie.files = [str(src / f"ABC-123-CD{i}.mp4") for i in (1, 2)]
    for i, file in enumerate(movie.files):
        Path(file).write_bytes(bytes([i]))
    movie.save_dir, movie.basename = str(dst), "renamed"
    return movie, src, dst


@pytest.mark.parametrize("hardlink", [False, True])
def test_conflict_checked_before_first_part(scene, hardlink):
    movie, src, dst = scene
    (dst / "renamed-CD2.mp4").write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        OutputExecutor(load_config()).execute_files(movie, hardlink)
    assert (src / "ABC-123-CD1.mp4").read_bytes() == b"\x00"
    assert not (dst / "renamed-CD1.mp4").exists()
    assert (dst / "renamed-CD2.mp4").read_bytes() == b"existing"


@pytest.mark.parametrize("hardlink", [False, True])
def test_partial_copy_failure_rolls_back(scene, monkeypatch, hardlink):
    movie, src, dst = scene
    real_rename = transaction._rename_new
    real_copy = transaction.shutil.copy2

    def rename(source, target):
        if str(source) in movie.files:
            raise OSError(errno.EXDEV, "cross device")
        return real_rename(source, target)

    def copy(source, target):
        if str(source) == movie.files[1]:
            Path(target).write_bytes(b"partial")
            raise OSError("disk full")
        return real_copy(source, target)

    monkeypatch.setattr(transaction, "_rename_new", rename)
    monkeypatch.setattr(transaction.shutil, "copy2", copy)
    if hardlink:
        def no_links(*args):
            raise OSError("unsupported")
        monkeypatch.setattr(output.os, "link", no_links)
    with pytest.raises(OSError, match="disk full"):
        OutputExecutor(load_config()).execute_files(movie, hardlink)
    assert (src / "ABC-123-CD1.mp4").read_bytes() == b"\x00"
    assert (src / "ABC-123-CD2.mp4").read_bytes() == b"\x01"
    assert list(dst.iterdir()) == []


def test_subtitle_failure_rolls_back_video(scene, monkeypatch):
    movie, src, dst = scene
    (src / "ABC-123.srt").write_bytes(b"subtitle")
    real_move = transaction._rename_new

    def move(source, target):
        if str(source).endswith(".srt"):
            raise OSError("subtitle failure")
        return real_move(source, target)

    monkeypatch.setattr(transaction, "_rename_new", move)
    with pytest.raises(OSError, match="subtitle failure"):
        OutputExecutor(load_config()).execute_files(movie)
    assert list(dst.iterdir()) == []
    assert len(list(src.iterdir())) == 3


def test_rollback_failure_reports_paths_and_keeps_recoverable_file(scene, monkeypatch):
    movie, src, dst = scene
    real_move = transaction._rename_new

    def move(source, target):
        if str(source) == movie.files[1] or str(source) == str(dst / "renamed-CD1.mp4"):
            raise OSError("permission denied")
        return real_move(source, target)

    monkeypatch.setattr(transaction, "_rename_new", move)
    with pytest.raises(RuntimeError, match="回滚不完整") as exc:
        OutputExecutor(load_config()).execute_files(movie)
    assert str(dst / "renamed-CD1.mp4") in str(exc.value)
    assert str(src / "ABC-123-CD1.mp4") in str(exc.value)
    assert (dst / "renamed-CD1.mp4").read_bytes() == b"\x00"
    assert (src / "ABC-123-CD2.mp4").read_bytes() == b"\x01"


@pytest.mark.parametrize("mode", ["cross_device", "rename", "hardlink"])
@pytest.mark.parametrize("change", ["missing", "replaced"])
def test_changed_target_after_publication_is_not_accepted(scene, monkeypatch, mode, change):
    movie, src, dst = scene
    source = src / "ABC-123-CD1.mp4"
    target = dst / "renamed-CD1.mp4"
    original = transaction.os.link if mode == "hardlink" else transaction._rename_new

    def publish(old, new):
        if mode == "cross_device" and Path(old) == source:
            raise OSError(errno.EXDEV, "cross device")
        original(old, new)
        if Path(new) == target:
            if change == "missing":
                target.unlink()
            else:
                replacement = dst / "replacement"
                replacement.write_bytes(b"x")
                transaction.shutil.copystat(target, replacement)
                replacement.replace(target)

    if mode == "hardlink":
        monkeypatch.setattr(transaction.os, "link", publish)
    else:
        monkeypatch.setattr(transaction, "_rename_new", publish)
    with pytest.raises(transaction.RecoveryError) as error:
        OutputExecutor(load_config()).execute_files(movie, hardlink=mode == "hardlink")
    if mode == "rename":
        assert not source.exists()
    else:
        assert source.read_bytes() == b"\x00"
    if change == "missing":
        assert not target.exists()
    else:
        assert target.read_bytes() == b"x"
    assert (src / "ABC-123-CD2.mp4").read_bytes() == b"\x01"
    manifest = json.loads((Path(error.value.paths[0]) / "recovery.json").read_text(encoding="utf-8"))
    assert manifest["errors"] and manifest["entries"][0]["target"] == str(target)


@pytest.mark.parametrize("changed", ["source", "target"])
def test_cross_device_rollback_rechecks_both_copies_before_unlink(scene, monkeypatch, changed):
    movie, src, dst = scene
    source = src / "ABC-123-CD1.mp4"
    target = dst / "renamed-CD1.mp4"
    rename = transaction._rename_new

    def publish(old, new):
        if Path(old) in (source, target):
            raise OSError(errno.EXDEV, "cross device")
        if old == movie.files[1]:
            raise OSError("second move failed")
        rename(old, new)
        if Path(new) == source:
            (source if changed == "source" else target).write_bytes(b"external")

    monkeypatch.setattr(transaction, "_rename_new", publish)
    with pytest.raises(transaction.RecoveryError) as error:
        OutputExecutor(load_config()).execute_files(movie)
    assert source.read_bytes() == (b"external" if changed == "source" else b"\x00")
    assert target.read_bytes() == (b"external" if changed == "target" else b"\x00")
    assert (Path(error.value.paths[0]) / "recovery.json").is_file()


@pytest.mark.parametrize("hardlink", [False, True])
def test_conflicting_external_link_to_source_is_not_rolled_back(scene, monkeypatch, hardlink):
    movie, _, dst = scene
    link = transaction.os.link

    def conflict(old, new):
        # 模拟另一个整理进程先创建了指向同一源文件的硬链接。
        link(old, new)
        raise FileExistsError(new)

    if hardlink:
        monkeypatch.setattr(transaction.os, "link", conflict)
    else:
        monkeypatch.setattr(transaction, "_rename_new", conflict)
    with pytest.raises(FileExistsError):
        OutputExecutor(load_config()).execute_files(movie, hardlink=hardlink)
    assert (dst / "renamed-CD1.mp4").samefile(movie.files[0])


def test_external_link_created_during_failed_copy_survives_rollback(scene, monkeypatch):
    movie, _, dst = scene
    target = dst / "renamed-CD1.mp4"

    def cross_device(source, destination):
        raise OSError(errno.EXDEV, "cross device")

    def failed_copy(source, staged):
        target.hardlink_to(source)
        raise OSError("disk full")

    monkeypatch.setattr(transaction, "_rename_new", cross_device)
    monkeypatch.setattr(transaction.shutil, "copy2", failed_copy)
    with pytest.raises(OSError, match="disk full"):
        OutputExecutor(load_config()).execute_files(movie)
    assert target.samefile(movie.files[0])
    assert not list(dst.glob(".javsp-*"))


def test_final_check_detects_same_size_replacement_of_earlier_disc(scene, monkeypatch):
    movie, src, dst = scene
    move = transaction.FileTransaction.move

    def swap(tx, op):
        move(tx, op)
        if op.source == movie.files[1]:
            replacement = dst / "other"
            replacement.write_bytes(b"X")
            replacement.replace(dst / "renamed-CD1.mp4")

    monkeypatch.setattr(transaction.FileTransaction, "move", swap)
    with pytest.raises(transaction.RecoveryError) as error:
        OutputExecutor(load_config()).execute_files(movie)
    assert (dst / "renamed-CD1.mp4").read_bytes() == b"X"
    assert (src / "ABC-123-CD2.mp4").read_bytes() == bytes([1])
    assert (Path(error.value.paths[0]) / "recovery.json").is_file()


@pytest.mark.parametrize("failure", ["encoding", "write", "workspace"])
def test_incomplete_rollback_cannot_be_masked_by_recovery_manifest_errors(scene, monkeypatch, failure):
    movie, src, dst = scene
    original = transaction._rename_new

    def fail(source, target):
        if source == movie.files[1]:
            raise OSError("second disc failed")
        if Path(source) == dst / "renamed-CD1.mp4":
            raise OSError("rollback failed " + chr(0xdcff))
        original(source, target)

    def unavailable(*args, **kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(transaction, "_rename_new", fail)
    if failure == "workspace":
        monkeypatch.setattr(transaction.tempfile, "mkdtemp", unavailable)
    elif failure == "write":
        monkeypatch.setattr(transaction.json, "dump", unavailable)
    with pytest.raises(transaction.RecoveryError, match="rollback failed") as error:
        OutputExecutor(load_config()).execute_files(movie)
    assert "second disc failed" in str(error.value.cause)
    assert (dst / "renamed-CD1.mp4").read_bytes() == bytes([0])
    if failure == "encoding":
        manifest = Path(error.value.paths[0]) / "recovery.json"
        assert chr(0xdcff) in json.loads(manifest.read_text(encoding="utf-8"))["errors"][0]
    else:
        assert "no space left" in str(error.value)
