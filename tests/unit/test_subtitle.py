import os

import pytest

from javsp.config import load_config
from javsp.datatype import Movie
from javsp.publish.output import OutputExecutor
from javsp.scan.file import Scanner, find_matching_subtitles

DEFAULT_SIZE = 512 * 2**20  # 512 MiB


def touch_file_size(path, size_bytes):
    with open(path, "wb") as f:
        f.seek(size_bytes - 1)
        f.write(b"\0")


# ===================== find_matching_subtitles =====================


@pytest.mark.parametrize(
    "names, sub_ext",
    [
        (("IPZ-380.mp4", "IPZ-380.srt"), ".srt"),
        (("IPZ-380.mp4", "IPZ-380.ass"), ".ass"),
    ],
)
def test_find_subtitle_exist(names, sub_ext, tmp_path):
    for name in names:
        touch_file_size(os.path.join(tmp_path, name), 1024)
    subtitles = find_matching_subtitles(os.path.join(tmp_path, names[0]))
    assert len(subtitles) == 1
    assert subtitles[0].endswith(sub_ext)


def test_find_subtitle_multiple_formats(tmp_path):
    touch_file_size(os.path.join(tmp_path, "IPZ-380.mp4"), 1024)
    touch_file_size(os.path.join(tmp_path, "IPZ-380.srt"), 1024)
    touch_file_size(os.path.join(tmp_path, "IPZ-380.ass"), 1024)
    subtitles = find_matching_subtitles(os.path.join(tmp_path, "IPZ-380.mp4"))
    assert len(subtitles) == 2
    basenames = {os.path.basename(s) for s in subtitles}
    assert basenames == {"IPZ-380.srt", "IPZ-380.ass"}


def test_find_subtitle_nonexist(tmp_path):
    touch_file_size(os.path.join(tmp_path, "IPZ-380.mp4"), 1024)
    subtitles = find_matching_subtitles(os.path.join(tmp_path, "IPZ-380.mp4"))
    assert len(subtitles) == 0


# ===================== OutputExecutor.execute_files 字幕移动 =====================


def _setup_scene(tmp_path, video, subtitle=None):
    """创建源目录和目标目录，返回 movie 对象"""
    src = tmp_path / "src"
    dst = tmp_path / "output"
    src.mkdir()
    dst.mkdir()
    touch_file_size(src / video, DEFAULT_SIZE)
    if subtitle:
        touch_file_size(src / subtitle, 1024)
    return src, dst


def test_rename_files_exact_match(tmp_path):
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "IPZ-380.srt")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    assert (dst / "IPZ-380.srt").exists()
    assert not (src / "IPZ-380.srt").exists()


def test_same_stem_subtitle_wins_over_fuzzy_id_and_leaves_unrelated_files(tmp_path):
    src, dst = _setup_scene(tmp_path, "movie.mp4", "movie.SRT")
    (src / "ABC-123.srt").write_bytes(b"fallback")
    (src / "other.ass").write_bytes(b"unrelated")
    movie = Movie("ABC-123")
    movie.files = [str(src / "movie.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "renamed"

    result = OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "renamed.srt").read_bytes() == bytes(1024)
    assert result.skipped_files == [str(src / "ABC-123.srt")]
    assert (src / "ABC-123.srt").read_bytes() == b"fallback"
    assert (src / "other.ass").read_bytes() == b"unrelated"


@pytest.mark.parametrize("stems", [("CD0", "CD1"), ("A", "B"), ("ABC-123.01", "ABC-123.02")])
def test_subtitles_follow_actual_slice_targets(tmp_path, stems):
    src, dst = _setup_scene(tmp_path, stems[0] + ".mp4")
    (src / (stems[1] + ".mp4")).write_bytes(b"second")
    for stem in stems:
        (src / (stem + ".ass")).write_text(stem)
    movie = Movie("ABC-123")
    movie.files = [str(src / (stem + ".mp4")) for stem in stems]
    movie.save_dir = str(dst)
    movie.basename = "renamed"

    result = OutputExecutor(load_config()).execute_files(movie)

    assert not result.skipped_files
    for index, stem in enumerate(stems, 1):
        assert (dst / f"renamed-CD{index}.mp4").exists()
        assert (dst / f"renamed-CD{index}.ass").read_text() == stem


def test_same_stem_subtitle_does_not_require_dvd_id(tmp_path):
    src, dst = _setup_scene(tmp_path, "123_0456.mp4", "123_0456.srt")
    movie = Movie(cid="123_0456")
    movie.files = [str(src / "123_0456.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "renamed"

    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "renamed.srt").exists()


@pytest.mark.parametrize("prefix", ["", "ABC-123-"])
def test_zero_padded_cd_subtitle_follows_video_numbering(tmp_path, prefix):
    src, dst = _setup_scene(tmp_path, f"{prefix}CD1.mp4", f"{prefix}CD01.srt")
    (src / f"{prefix}CD2.mp4").write_bytes(b"second")
    (src / "abc123-CD02.srt").write_bytes(b"fuzzy")
    (src / "DEF-456-CD01.ass").write_bytes(b"other")
    movie = Movie("ABC-123")
    movie.files = [str(src / f"{prefix}CD{i}.mp4") for i in (1, 2)]
    movie.save_dir = str(dst)
    movie.basename = "renamed"

    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "renamed-CD1.srt").exists()
    assert (dst / "renamed-CD2.srt").read_bytes() == b"fuzzy"
    assert (src / "DEF-456-CD01.ass").read_bytes() == b"other"


def test_rename_files_fuzzy_no_dash(tmp_path):
    """ipz380.srt 应通过番号 IPZ-380 匹配到视频"""
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "ipz380.srt")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    # 字幕被重命名为目标 basename
    assert (dst / "IPZ-380.srt").exists()
    assert not (src / "ipz380.srt").exists()


def test_rename_files_fuzzy_zero_padding(tmp_path):
    """ipz00380.srt 应通过番号规范化（00380→380）匹配到视频"""
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "ipz00380.srt")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    assert (dst / "IPZ-380.srt").exists()
    assert not (src / "ipz00380.srt").exists()


def test_rename_files_low_serial_zero_padding(tmp_path):
    src, dst = _setup_scene(tmp_path, "URE-013.mp4", "ure00013.srt")
    movie = Movie("URE-013")
    movie.files = [str(src / "URE-013.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "URE-013"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "URE-013.srt").exists()
    assert not (src / "ure00013.srt").exists()


def test_rename_files_different_dvdid_not_match(tmp_path):
    """ABC-123.srt 不应匹配 IPZ-380 的视频"""
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "ABC-123.srt")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    assert (src / "ABC-123.srt").exists()
    assert not (dst / "ABC-123.srt").exists()


def test_rename_files_ass_format(tmp_path):
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "IPZ-380.ass")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    assert (dst / "IPZ-380.ass").exists()
    assert not (src / "IPZ-380.ass").exists()


def test_rename_files_subtitle_name_follows_video(tmp_path):
    """字幕文件名应跟随目标 basename（custom_name），而非原始文件名"""
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "IPZ-380.srt")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "custom_name"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "custom_name.mp4").exists()
    assert (dst / "custom_name.srt").exists()


def test_rename_files_multicd_video_single_subtitle(tmp_path):
    """单文件但名称含 CD1，视频被重命名为 basename，字幕跟随 basename"""
    src, dst = _setup_scene(tmp_path, "IPZ-380-CD1.mp4", "IPZ-380.srt")
    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380-CD1.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    assert (dst / "IPZ-380.srt").exists()


def test_rename_files_subtitle_already_in_dest(tmp_path):
    """目标已存在同名字幕文件时，应跳过不移动"""
    src, dst = _setup_scene(tmp_path, "IPZ-380.mp4", "IPZ-380.srt")
    touch_file_size(dst / "IPZ-380.srt", 1024)

    movie = Movie("IPZ-380")
    movie.files = [str(src / "IPZ-380.mp4")]
    movie.save_dir = str(dst)
    movie.basename = "IPZ-380"
    OutputExecutor(load_config()).execute_files(movie)

    assert (dst / "IPZ-380.mp4").exists()
    assert (dst / "IPZ-380.srt").exists()
    # 目标已存在时源字幕文件不会被删除
    assert (src / "IPZ-380.srt").exists()


def test_subtitle_search_observes_new_files(tmp_path):
    from javsp.scan.file import find_subtitle_in_dir

    cfg = load_config()
    assert find_subtitle_in_dir(str(tmp_path), 'ABC-123', cfg=cfg) is None
    target = tmp_path / 'ABC-123.srt'
    target.write_text('subtitle', encoding='utf-8')
    assert find_subtitle_in_dir(str(tmp_path), 'ABC-123', cfg=cfg) == str(target)


@pytest.mark.parametrize("language", [".chs", ".zh-Hans", ".eng.forced"])
def test_language_suffix_follows_parent_numbered_disc(tmp_path, language):
    src, dst = _setup_scene(tmp_path, "CD01.mp4", f"CD01{language}.srt")
    (src / "CD02.mp4").write_bytes(b"second")
    (src / f"CD02{language}.srt").write_bytes(b"tail")
    movie = Movie("ABC-123")
    movie.files = [str(src / f"CD0{i}.mp4") for i in (1, 2)]
    movie.save_dir, movie.basename = str(dst), "test"
    OutputExecutor(load_config()).execute_files(movie)
    assert (dst / f"test-CD1{language}.srt").exists()
    assert (dst / f"test-CD2{language}.srt").read_bytes() == b"tail"


def test_fuzzy_subtitle_uses_actual_zero_based_disc_index(tmp_path):
    src, dst = _setup_scene(tmp_path, "ABC-123-CD0.mp4", "abc123-CD0.srt")
    (src / "ABC-123-CD1.mp4").write_bytes(b"second")
    (src / "abc123-CD1.srt").write_bytes(b"second")
    (src / "abc123-CD3.srt").write_bytes(b"unknown")
    movie = Movie("ABC-123")
    movie.files = [str(src / f"ABC-123-CD{i}.mp4") for i in (0, 1)]
    movie.save_dir, movie.basename = str(dst), "test"
    result = OutputExecutor(load_config()).execute_files(movie)
    assert (dst / "test-CD1.srt").read_bytes() == bytes(1024)
    assert (dst / "test-CD2.srt").read_bytes() == b"second"
    assert result.skipped_files == [str(src / "abc123-CD3.srt")]
    assert (src / "abc123-CD3.srt").read_bytes() == b"unknown"


@pytest.mark.parametrize("first,conflict", [("IPX-658", False), ("118ipx00658", True)])
def test_exact_subtitle_owner_cannot_be_displaced_by_another_version(tmp_path, first, conflict):
    src, dst = _setup_scene(tmp_path, "IPX-658.mp4")
    touch_file_size(src / "118ipx00658.mp4", DEFAULT_SIZE)
    exact = src / "118ipx00658.srt"
    exact.write_bytes(b"version")
    ambiguous = src / "ipx658.ass"
    ambiguous.write_bytes(b"uncertain")
    if conflict:
        (dst / "cid.srt").write_bytes(b"existing")
    cfg = load_config()
    scan = Scanner(cfg).scan(src)
    assert len(scan.movies) == 2
    for movie in sorted(scan.movies, key=lambda m: not m.files[0].endswith(first + ".mp4")):
        movie.save_dir, movie.basename = str(dst), "cid" if movie.cid else "dvd"
        result = OutputExecutor(cfg).execute_files(movie)
        assert str(ambiguous) in result.skipped_files
    assert not (dst / "dvd.srt").exists()
    assert ambiguous.read_bytes() == b"uncertain"
    if conflict:
        assert exact.read_bytes() == b"version" and (dst / "cid.srt").read_bytes() == b"existing"
    else:
        assert not exact.exists() and (dst / "cid.srt").read_bytes() == b"version"


def test_missing_disc_subtitle_is_preserved_for_parent_named_movie(tmp_path):
    src, dst = _setup_scene(tmp_path, "CD01.mp4", "CD03.chs.srt")
    (src / "CD02.mp4").write_bytes(b"second")
    movie = Movie("ABC-123")
    movie.files = [str(src / f"CD0{i}.mp4") for i in (1, 2)]
    movie.save_dir, movie.basename = str(dst), "test"
    result = OutputExecutor(load_config()).execute_files(movie)
    assert result.skipped_files == [str(src / "CD03.chs.srt")]


def test_fuzzy_subtitle_uses_original_casing_for_ignored_pattern(tmp_path):
    src, dst = _setup_scene(tmp_path, "ABC-123.mp4", "XYZ-999 abc123.srt")
    movie = Movie("ABC-123")
    movie.files = [str(src / "ABC-123.mp4")]
    movie.save_dir, movie.basename = str(dst), "test"
    cfg = load_config()
    cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"ignored_id_pattern": ["XYZ-999"]})})
    OutputExecutor(cfg).execute_files(movie)
    assert (dst / "test.srt").exists()
