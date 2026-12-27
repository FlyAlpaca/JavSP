import os
from collections import Counter
from pathlib import Path

import pytest

from javsp.config import load_config
from javsp.scan.file import Scanner, get_fmt_size

DEFAULT_SIZE = 512 * 2**20  # 512 MiB


def test_file_size_and_rate_keep_display_precision(tmp_path):
    path = tmp_path / "image"
    path.write_bytes(b"x" * 100)
    assert get_fmt_size(path) == "100.00 B"
    assert get_fmt_size(512.5) == "512.50 B"
    assert get_fmt_size(1024**2 - 5) == "1.00 MiB"


def touch_file_size(path: str, size_bytes: int):
    with open(path, "wb") as f:
        f.seek(size_bytes - 1)
        f.write(b"\0")


@pytest.fixture
def prepare_files(files, tmp_path):
    """按照指定的文件列表创建对应的文件"""
    if not isinstance(files, dict):
        files = {i: DEFAULT_SIZE for i in files}
    for name, size in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        touch_file_size(str(path), size)
    return str(tmp_path)


# 根文件夹下的单个影片文件
@pytest.mark.parametrize("files", [("ABC-123.mp4",)])
def test_single_movie(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 1
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123.mp4"


@pytest.mark.parametrize("skip_nfo", [True, False])
def test_scan_reads_each_directory_once_and_prunes_subtrees(tmp_path, monkeypatch, skip_nfo):
    regular = tmp_path / "regular"
    tagged = tmp_path / "tagged"
    nested = tagged / "nested"
    ignored = tmp_path / "#不要扫描"
    for number, folder in enumerate((tmp_path, regular, tagged, nested, ignored), start=123):
        folder.mkdir(exist_ok=True)
        (folder / f"ABC-{number}.mp4").write_bytes(b"video")
    for folder in (tmp_path, tagged):
        (folder / "movie.NFO").touch()
    cfg = load_config()
    scanner = Scanner(cfg.model_copy(update={
        "scanner": cfg.scanner.model_copy(update={"minimum_size": 0, "skip_nfo_dir": skip_nfo}),
    }))
    visits = Counter()
    scandir = os.scandir

    def counted(path):
        visits[Path(path)] += 1
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", counted)
        patch.setattr(os, "listdir", lambda path: pytest.fail(f"额外遍历了目录 {path}"))
        result = scanner.scan(tmp_path)

    expected = [tmp_path, regular, tagged] if skip_nfo else [tmp_path, regular, tagged, nested]
    assert visits == Counter(expected)
    assert {Path(path) for path in result.skipped} == ({ignored, tagged} if skip_nfo else {ignored})
    assert {movie.dvdid for movie in result.movies} == (
        {"ABC-123", "ABC-124"} if skip_nfo else {"ABC-123", "ABC-124", "ABC-125", "ABC-126"}
    )


# 多个分片以数字排序: 012
@pytest.mark.parametrize("files", [("ABC-123-0.mp4", "ABC-123-1.mp4", "ABC-123- 2.mp4")])
def test_scan_movies__012(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123-0.mp4"
    assert basenames[1] == "ABC-123-1.mp4"
    assert basenames[2] == "ABC-123- 2.mp4"


# 多个分片以数字排序: 123
@pytest.mark.parametrize("files", [("ABC-123.1.mp4", "ABC-123. 2.mp4", "ABC-123.3.mp4")])
def test_scan_movies__123(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123.1.mp4"
    assert basenames[1] == "ABC-123. 2.mp4"
    assert basenames[2] == "ABC-123.3.mp4"


# 多个分片以字母排序
@pytest.mark.parametrize("files", [("ABC-123-A.mp4", "ABC-123-B.mp4", "ABC-123- C .mp4")])
def test_scan_movies__abc(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123-A.mp4"
    assert basenames[1] == "ABC-123-B.mp4"
    assert basenames[2] == "ABC-123- C .mp4"


# 多个分片以.CDx编号
@pytest.mark.parametrize("files", [("ABC-123.CD1.mp4", "ABC-123.CD2 .mp4", "ABC-123.CD3.mp4")])
def test_scan_movies__cdx(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123.CD1.mp4"
    assert basenames[1] == "ABC-123.CD2 .mp4"
    assert basenames[2] == "ABC-123.CD3.mp4"


@pytest.mark.parametrize("files", [("abc123cd1.mp4", "abc123cd2.mp4")])
def test_scan_movies__cdx_without_delimeter(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 2
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "abc123cd1.mp4"
    assert basenames[1] == "abc123cd2.mp4"


# 文件夹以番号命名，分片位于文件夹内且无番号信息
@pytest.mark.parametrize("files", [("ABC-123/CD1.mp4", "ABC-123/CD2 .mp4", "ABC-123/CD3.mp4")])
def test_scan_movies__from_folder(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "CD1.mp4"
    assert basenames[1] == "CD2 .mp4"
    assert basenames[2] == "CD3.mp4"


@pytest.mark.parametrize("first,last", [("CD1", "CD2"), ("影片1", "影片2"), ("A", "B"), ("01", "02")])
def test_small_slice_uses_parent_id_and_excludes_ads(tmp_path, first, last):
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    main, tail = folder / f"{first}.mp4", folder / f"{last}.mp4"
    touch_file_size(main, DEFAULT_SIZE)
    tail.write_bytes(b"tail")
    ad = folder / "广告1.mp4"
    ad.write_bytes(b"ad")

    result = Scanner(load_config()).scan(tmp_path)

    assert [(movie.dvdid, movie.files) for movie in result.movies] == [("ABC-123", [str(main), str(tail)])]
    assert result.skipped == [str(ad)]


def test_small_slices_with_same_name_are_grouped_by_folder(tmp_path):
    expected = {}
    for avid in ("ABC-123", "DEF-456"):
        folder = tmp_path / avid
        folder.mkdir()
        main, tail = folder / "CD1.mp4", folder / "CD2.mp4"
        touch_file_size(main, DEFAULT_SIZE)
        tail.write_bytes(b"tail")
        expected[avid] = [str(main), str(tail)]

    result = Scanner(load_config()).scan(tmp_path)

    assert {movie.dvdid: movie.files for movie in result.movies} == expected
    assert not result.duplicates and not result.skipped


@pytest.mark.parametrize("name", ["CD3.mp4", "CD2.mkv", "part2.mp4", "CD2 1080p.mp4", "CD02-720p.mp4"])
def test_uncertain_small_slice_preserves_entire_group(tmp_path, name):
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    main, tail = folder / "CD1.mp4", folder / name
    touch_file_size(main, DEFAULT_SIZE)
    tail.write_bytes(b"tail")

    result = Scanner(load_config()).scan(tmp_path)

    assert not result.movies and not result.skipped
    assert result.duplicates == {"ABC-123": [str(main), str(tail)]}


# 分片以多位数字编号
@pytest.mark.parametrize("files", [("ABC-123.01.mp4", "ABC-123.02.mp4", "ABC-123.03.mp4")])
def test_scan_movies__0x123(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123.01.mp4"
    assert basenames[1] == "ABC-123.02.mp4"
    assert basenames[2] == "ABC-123.03.mp4"


# 无效: 没有可以匹配到番号的文件
@pytest.mark.parametrize("files", [("什么也没有.mp4",)])
def test_scan_movies__nothing(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 无效: 在CWD下没有可以匹配到番号的文件
@pytest.mark.parametrize("files", [("什么也没有.mp4",)])
def test_scan_movies__nothing_in_cwd(prepare_files):
    cwd = os.getcwd()
    os.chdir(prepare_files)
    try:
        movies = Scanner(load_config()).scan('.').movies
    finally:
        os.chdir(cwd)
    assert len(movies) == 0


# 无效：多个分片命名杂乱
@pytest.mark.parametrize("files", [("ABC-123-1.mp4", "ABC-123-第2部分.mp4", "ABC-123-3.mp4")])
def test_scan_movies__strange_names(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 无效：同一影片的分片和非分片混合
@pytest.mark.parametrize("files", [("ABC-123.mp4", "ABC-123-1.mp4", "ABC-123-2.mp4")])
def test_scan_movies__mix_slices(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 无效：多个分片位于不同文件夹
@pytest.mark.parametrize("files", [("ABC-123.CD1.mp4", "sub/ABC-123.CD2.mp4", "ABC-123.CD3.mp4")])
def test_scan_movies__wrong_structure(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 无效：分片的起始编号不合法
@pytest.mark.parametrize("files", [("ABC-123.CD2.mp4", "ABC-123.CD3.mp4", "ABC-123.CD4.mp4")])
def test_scan_movies__wrong_initial_id(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 无效：分片的编号不连续
@pytest.mark.parametrize("files", [("ABC-123.CD1.mp4", "ABC-123.CD3.mp4", "ABC-123.CD4.mp4")])
def test_scan_movies__not_consecutive(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 无效：分片的编号重复
@pytest.mark.parametrize("files", [("ABC-123-1.mp4", "ABC-123-1 .mp4", "ABC-123-3.mp4")])
def test_scan_movies__duplicate_index(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 0


# 混合有效和无效数据
@pytest.mark.parametrize(
    "files",
    [("DEF-456/movie.mp4", "ABC-123.1.mp4", "sub/ABC-123.2.mp4", "ABC-123.3.mp4")],
)
def test_scan_movies__mix_data(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "DEF-456"
    assert len(movies[0].files) == 1
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "movie.mp4"


# 文件夹以番号命名，文件夹内同时有带番号的影片和广告
@pytest.mark.parametrize(
    "files",
    [
        {
            "ABC-123/ABC-123.mp4": DEFAULT_SIZE,
            "ABC-123/广告1.mp4": 1024,
            "ABC-123/广告2.mp4": 243269631,
        }
    ],
)
def test_scan_movies__1_video_with_ad(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 1


# 文件夹内同时有多部带番号的影片和广告
@pytest.mark.parametrize(
    "files",
    [
        {
            "ABC-123.mp4": DEFAULT_SIZE,
            "DEF-456.mp4": DEFAULT_SIZE,
            "广告1.mp4": 1024,
            "广告2.mp4": 243269631,
        }
    ],
)
def test_scan_movies__n_video_with_ad(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 2
    dvdids = {m.dvdid for m in movies}
    assert dvdids == {"ABC-123", "DEF-456"}
    assert all(len(i.files) == 1 for i in movies)


# 多个分片以 -CDx 编号（无点号分隔）
@pytest.mark.parametrize("files", [("ABC-123-CD1.mp4", "ABC-123-CD2.mp4", "ABC-123-CD3.mp4")])
def test_scan_movies__cdx_dash(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123-CD1.mp4"
    assert basenames[1] == "ABC-123-CD2.mp4"
    assert basenames[2] == "ABC-123-CD3.mp4"


# 多个分片以纯数字 -1/-2 编号（无 CD 字母、无点号分隔）
@pytest.mark.parametrize("files", [("ABC-123-1.mp4", "ABC-123-2.mp4", "ABC-123-3.mp4")])
def test_scan_movies__dash_numbers(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123-1.mp4"
    assert basenames[1] == "ABC-123-2.mp4"
    assert basenames[2] == "ABC-123-3.mp4"


# 多个分片以大小写混合的字母编号
@pytest.mark.parametrize("files", [("ABC-123-a.mp4", "ABC-123-B.mp4", "ABC-123-C.mp4")])
def test_scan_movies__mixed_case_letters(prepare_files):
    movies = Scanner(load_config()).scan(prepare_files).movies
    assert len(movies) == 1
    assert movies[0].dvdid == "ABC-123"
    assert len(movies[0].files) == 3
    basenames = [os.path.basename(i) for i in movies[0].files]
    assert basenames[0] == "ABC-123-a.mp4"
    assert basenames[1] == "ABC-123-B.mp4"
    assert basenames[2] == "ABC-123-C.mp4"


@pytest.mark.parametrize("last", ["118ipx00658-CD2 .mp4", "118ipx00658-CD2 1080p.mp4"])
def test_small_cid_part_with_trailing_space_or_quality_is_never_skipped(tmp_path, last):
    main, tail = tmp_path / "118ipx00658-CD1.mp4", tmp_path / last
    touch_file_size(main, DEFAULT_SIZE)
    tail.write_bytes(b"tail")
    scan = Scanner(load_config()).scan(tmp_path)
    assert not scan.skipped
    if "1080p" in last:
        assert scan.duplicates == {"118ipx00658": [str(main), str(tail)]}
    else:
        (movie,) = scan.movies
        assert movie.files == [str(main), str(tail)] and movie.cid == "118ipx00658"


@pytest.mark.parametrize("first", ["CD-01", "CD1"])
@pytest.mark.parametrize("name", ["ABC-123", "合集.ABC-123"])
def test_hyphenated_small_disc_keeps_parent_number(tmp_path, first, name):
    folder = tmp_path / name
    folder.mkdir()
    main, tail = folder / f"{first}.mp4", folder / "CD-02.mp4"
    touch_file_size(main, DEFAULT_SIZE)
    tail.write_bytes(b"tail")
    scan = Scanner(load_config()).scan(tmp_path)
    assert not scan.skipped
    if first == "CD1":
        assert scan.duplicates == {"ABC-123": [str(main), str(tail)]}
    else:
        (movie,) = scan.movies
        assert movie.files == [str(main), str(tail)] and movie.dvdid == "ABC-123"


@pytest.mark.parametrize("name", ["ABC-123-CD2.mp4", "ABC-123-2.mp4", "ABC-123.B.mp4"])
def test_unassigned_small_disc_is_protected_but_ad_is_not(tmp_path, name):
    tail = tmp_path / name
    tail.write_bytes(b"tail")
    (tmp_path / "广告1.mp4").write_bytes(b"ad")
    scan = Scanner(load_config()).scan(tmp_path)
    assert scan.protected_files == [str(tail)]


@pytest.mark.parametrize("digits", [1, 2])
def test_alpha_stem_disc_keeps_explicit_folder_number(tmp_path, digits):
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    for i in (1, 2):
        touch_file_size(folder / f"feature-CD{i:0{digits}d}.mp4", DEFAULT_SIZE)
    (movie,) = Scanner(load_config()).scan(tmp_path).movies
    assert movie.dvdid == "ABC-123" and not movie.cid and len(movie.files) == 2


@pytest.mark.parametrize("cid,dvdid", [("123_0456", ""), ("118ipx00658", "IPX-658")])
def test_exact_cid_never_uses_disc_number_or_folder_for_auxiliary_dvd_id(tmp_path, cid, dvdid):
    folder = tmp_path / "XYZ-456"
    folder.mkdir()
    for i in (1, 2):
        touch_file_size(folder / f"{cid}-CD0{i}.mp4", DEFAULT_SIZE)
    (movie,) = Scanner(load_config()).scan(tmp_path).movies
    assert movie.cid == cid and movie.dvdid == dvdid
