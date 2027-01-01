"""包检查同时验证必需资源和禁止携带的数据。"""

import tomllib
from pathlib import PurePosixPath
from zipfile import ZipFile

import pytest

from tools.check_dist import ROOT, check_archive, forbidden


def test_distribution_rejects_database(tmp_path):
    wheel = tmp_path / 'test.whl'
    with ZipFile(wheel, 'w') as archive:
        archive.writestr('config_default.yml', '')
        for folder in ('image',):
            for path in (ROOT / folder).iterdir():
                if path.is_file():
                    archive.writestr(path.relative_to(ROOT).as_posix(), '')
        archive.writestr('r18dev.sqlite', 'user data')
    with pytest.raises(ValueError, match='r18dev.sqlite'):
        check_archive(wheel)


def test_distribution_requires_bundled_actor_resources(tmp_path):
    wheel = tmp_path / 'test.whl'
    with ZipFile(wheel, 'w') as archive:
        archive.writestr('config_default.yml', '')
        for path in (ROOT / 'image').iterdir():
            if path.is_file():
                archive.writestr(path.relative_to(ROOT).as_posix(), '')
    with pytest.raises(ValueError, match='kanji-variants.tsv'):
        check_archive(wheel)


@pytest.mark.parametrize("filename", [
    "cache.part-v2-1098", "cache.part0", "cache.part3", "cache.single.part",
    "download.ABC.assembling", "r18dev.sqlite.tmp", "r18dev.sqlite.tmp-journal",
    ".javsp-r18dev.sqlite-abc.tmp", ".javsp-model.lock", ".actor-mapping-abc",
    "actor-mapping.xml", "actor-mapping.json", "config.yml", "recovery.json",
])
def test_build_excludes_nested_runtime_data(filename):
    path = PurePosixPath("image", "nested", filename)
    assert forbidden(path.as_posix())
    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]
    assert any(path.match(pattern) for pattern in build["exclude"])
    docker = (ROOT / ".dockerignore").read_text().splitlines()
    assert any(path.match(pattern) for pattern in docker if pattern.startswith("**/"))


@pytest.mark.parametrize("filename", ["config_default.yml", "image/unc_mark.png", "javsp/metadata/data/actor-supplement.xml"])
def test_runtime_resources_are_allowed(filename):
    assert not forbidden(filename)


@pytest.mark.parametrize("filename", ["download.part-v2-3", "dump.xyz.assembling"])
def test_distribution_rejects_temporary_downloads_even_with_all_resources(tmp_path, filename):
    wheel = tmp_path / "test.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("config_default.yml", "")
        for folder in ("image", "javsp/metadata/data", "javsp/panel/static"):
            for path in (ROOT / folder).iterdir():
                if path.is_file():
                    archive.writestr(path.relative_to(ROOT).as_posix(), "")
        archive.writestr(f"javsp/data/{filename}", "temporary")
    with pytest.raises(ValueError) as error:
        check_archive(wheel)
    assert filename in str(error.value)
    assert "缺少资源 []" in str(error.value)


@pytest.mark.parametrize("resource", ["index.html", "fields.js", "app.js", "style.css", "icons.svg", "logo.svg"])
def test_panel_assets_required_in_distribution(resource, tmp_path):
    wheel = tmp_path / "panel.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("config_default.yml", "")
        for folder in ("image", "javsp/metadata/data", "javsp/panel/static"):
            for path in (ROOT / folder).iterdir():
                if path.is_file() and path.name != resource:
                    archive.writestr(path.relative_to(ROOT).as_posix(), "")
    with pytest.raises(ValueError, match=resource):
        check_archive(wheel)
    assert forbidden("javsp/web/legacy.py")
    assert forbidden("config/.javsp-panel-auth")
    assert forbidden("config/.javsp-panel-history/config.yml/123456789.yml")
