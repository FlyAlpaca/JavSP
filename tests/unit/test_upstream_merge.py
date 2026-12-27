"""验证上游合并后的配置兼容性、分类过滤和目录异常处理。"""

import os

import pytest
from lxml import etree

from javsp import config
from javsp.datatype import MovieInfo
from javsp.publish import nfo
from javsp.scan import file


def test_config_subdirectory_and_root_fallback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root_config = tmp_path / "config.yml"
    root_config.write_text("scanner: {}", encoding="utf-8")
    assert config._find_user_config() == str(root_config)
    nested_config = tmp_path / "config" / "config.yml"
    nested_config.parent.mkdir()
    nested_config.write_text("scanner: {}", encoding="utf-8")
    assert config._find_user_config() == str(nested_config)


def test_partial_user_config_keeps_defaults(tmp_path, monkeypatch):
    user_config = tmp_path / "config.yml"
    user_config.write_text("scanner:\n  minimum_size: 100MiB\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    sources = config.get_config_source([])
    # 本轮只合并已校验的内容，之后的修改在下一次加载时生效。
    user_config.write_text("scanner:\n  minimum_size: 200MiB\n", encoding="utf-8")
    cfg = config.Cfg(config_sources=sources)
    assert cfg.scanner.minimum_size == 100 * 2**20
    assert cfg.scanner.input_directory.as_posix() == "/media"
    assert config.load_config([]).scanner.minimum_size == 200 * 2**20


def test_scan_unreadable_child_stops(tmp_path, monkeypatch):
    inaccessible = tmp_path / "inaccessible"
    inaccessible.mkdir()
    movie_file = tmp_path / "ABC-123.mp4"
    with movie_file.open("wb") as stream:
        stream.truncate(512 * 2**20)
    original_scandir = os.scandir

    def scandir(path):
        if os.fspath(path) == str(inaccessible):
            raise PermissionError("denied")
        return original_scandir(path)

    monkeypatch.setattr(file.os, "scandir", scandir)
    with pytest.raises(PermissionError, match="denied"):
        file.Scanner(config.load_config()).scan(str(tmp_path))
    assert movie_file.exists()


def test_nfo_site_categories_are_tags(tmp_path, monkeypatch):
    base = config.load_config()
    nfo_cfg = base.summarizer.nfo.model_copy(update={"custom_genres_fields": ["自定义"], "custom_tags_fields": ["附加"]})
    cfg = base.model_copy(update={"summarizer": base.summarizer.model_copy(update={"nfo": nfo_cfg})})
    info = MovieInfo("ABC-123", title="测试", genre=["原始"], genre_norm=["归一化", "归一化"])
    target = tmp_path / "movie.nfo"
    nfo.write_nfo(info, target, cfg=cfg)
    xml = etree.parse(str(target))
    assert xml.xpath("/movie/genre/text()") == ["自定义"]
    assert xml.xpath("/movie/tag/text()") == ["归一化", "附加"]
