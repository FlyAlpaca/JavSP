"""管理页面不接触真实配置、代理凭据及媒体。"""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
import yaml

from javsp.config import load_config, validate_config_data
from javsp.panel.config_store import ConfigStore, Conflict, revision
from javsp.panel.preview import SettingsError
from javsp.panel.settings import ENGINE, LABELS, PROXY, schema, timing, values


@pytest.fixture(autouse=True)
def model_mount(tmp_path, monkeypatch):
    monkeypatch.setenv("JAVSP_TRANSLATOR__MODEL_DIR", str(tmp_path / "models"))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yml"
    path.write_text(f'# 备注\nscanner:\n  input_directory: "{tmp_path}" # 目录\n'
                    'network:\n  proxy_server: http://u:secret@host.invalid:1234\n', encoding="utf-8")
    return ConfigStore([])


def test_all_fields_registered():
    def leaves(data, prefix=""):
        for k, v in data.items():
            if isinstance(v, dict):
                yield from leaves(v, prefix + k + ".")
            else:
                yield prefix + k
    assert set(leaves(validate_config_data({}).model_dump())) == LABELS.keys()
    assert Counter(map(timing, LABELS)) == {
        "立即生效": 2, "下次扫描": 10, "下一批次": 38, "下次准备资源": 13, "重启整理服务": 2, "重启容器": 1,
    }
    assert schema()["defaults"]["scanner.minimum_size"] == 232 * 1024**2


def test_first_setup_is_read_only_until_explicit_save(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = ConfigStore([])
    assert store.describe()["first"] and not store.path.exists()
    changes = {"scanner.input_directory": str(tmp_path), "summarizer.path.basename_pattern": "{num}-{year}"}
    sample = store.prepare("new", changes, [])[3]
    assert "ABC-123-2025.mp4" in sample["files"]
    assert sample["tags"] == ["旅行", "有码"]
    assert not list(tmp_path.iterdir())
    cfg = store.save("new", changes, [])
    assert cfg._config_path == store.path
    assert values(cfg) == values(load_config([]))
    assert not store.describe()["first"]


def test_edits_retain_comments_types_and_mask_secrets(store):
    page = store.describe()
    assert page["values"][PROXY] is True
    assert "secret" not in json.dumps(page)
    changes = {"scanner.filename_extensions": ["MKV", ".mp4", "mkv"], "summarizer.default.actor": "no"}
    with pytest.raises(SettingsError):
        store.save(page["revision"], changes, [])
    changes.pop("summarizer.default.actor")
    changes.update({"summarizer.default.title": "yes", ENGINE: "slimeface", "network.timeout": "PT2.5S"})
    cfg = store.save(page["revision"], changes, [])
    text = store.path.read_text(encoding="utf-8")
    assert "# 备注" in text and "# 目录" in text
    assert "secret" in text and "concurrency" not in text
    assert cfg.scanner.filename_extensions == [".mkv", ".mp4"]
    assert cfg.summarizer.default.title == "yes"
    assert cfg.network.timeout.total_seconds() == 2.5
    assert cfg.summarizer.cover.crop.engine.name == "slimeface"
    assert values(cfg) == values(load_config([]))
    cfg = store.save(store.describe()["revision"], {PROXY: None}, [ENGINE])
    assert not cfg.summarizer.cover.crop.engine and not cfg.network.proxy_server
    assert "secret" not in json.dumps(store.history())
    assert store.history()[0]["values"][PROXY] is True


def test_config_file_and_runtime_overrides_stay_separate(store, monkeypatch):
    monkeypatch.setenv("JAVSP_NETWORK__RETRY", "73")
    other = ConfigStore(["-c", str(store.path), "--oservice.mode", "service"])
    page = other.describe()
    assert page["locks"]["service.mode"] == "命令行参数"
    assert page["locks"]["network.retry"] == "环境变量"
    for key in page["locks"]:
        with pytest.raises(SettingsError):
            other.save(page["revision"], {}, [key])
    cfg = other.save(page["revision"], {"other.debug": True}, [])
    assert cfg.service.mode == "service" and cfg.network.retry == 73
    assert "retry" not in store.path.read_text() and "service" not in store.path.read_text()


def test_edit_rejects_implicit_change_through_yaml_alias(store):
    raw = store.path.read_bytes() + b"summarizer:\n  cover: &cover {basename_pattern: cover}\n  nfo: *cover\n"
    store.path.write_bytes(raw)
    with pytest.raises(SettingsError, match="重新读取的配置与修改内容不一致"):
        store.save(revision(raw), {"summarizer.nfo.basename_pattern": "metadata"}, [])
    assert store.path.read_bytes() == raw
    assert not store.history()


@pytest.mark.parametrize("change", [
    {"scanner.ignored_id_pattern": ["["]}, {"scanner.ignored_folder_name_pattern": ["("]},
    {"summarizer.cover.crop.on_id_pattern": ["?"]}, {"network.timeout": "PT0S"},
    {"web.port": 18080}, {"web.paused": True}, {"summarizer.path.basename_pattern": "../bad"},
    {"summarizer.censor_options_representation": ["1"]}, {"summarizer.nfo.title_pattern": "{typo}"},
    {"summarizer.nfo.custom_genres_fields": ["{title.__class__}"]}, {"scanner.input_directory": "/no-such-javsp-mount"},
    {"summarizer.nfo.title_pattern": "{title:999999999}"}, {"summarizer.fanart.basename_pattern": "poster"},
    {"network.proxy_server": "ftp://u:secret@proxy.invalid"}, {"concurrency.movies": 0},
])
def test_bad_input_never_replaces(store, change):
    before = store.read_file()
    with pytest.raises(SettingsError) as err:
        store.save(revision(before), change, [])
    assert "secret" not in str(err.value)
    assert store.read_file() == before and not store.history()


def test_backup_rotation_and_restore(store):
    for i in range(12):
        store.save(revision(store.read_file()), {"concurrency.movies": i + 1}, [])
    history = store.history()
    assert len(history) == 10
    assert history[0]["changes"] == ["concurrency.movies"]
    assert history[0]["after"]["concurrency.movies"] == 12
    store.save(revision(store.read_file()), {}, [], restore=history[0]["name"])
    assert load_config([]).concurrency.movies == 11
    assert all(path.stat().st_mode & 0o077 == 0 for path in store._backups())
    with pytest.raises(SettingsError):
        store.save(revision(store.read_file()), {}, [], restore="../config.yml")


def test_broken_yaml_needs_explicit_repair_and_keeps_bytes(store):
    raw = b"network: [secret"
    store.path.write_bytes(raw)
    assert "secret" not in json.dumps(store.describe())
    changes = {"scanner.input_directory": str(store.path.parent)}
    with pytest.raises(SettingsError):
        store.save(revision(raw), changes, [])
    store.save(revision(raw), changes, [], repair=True)
    assert store.history()[0]["invalid"]
    assert store._backups()[0].read_bytes() == raw


def test_full_docker_template_compatible(store):
    template = Path(__file__).resolve().parents[2] / "config_default.yml"
    store.path.write_bytes(template.read_bytes())
    store.save(revision(store.read_file()), {"scanner.input_directory": str(store.path.parent)}, [])
    original = yaml.safe_load(template.read_text(encoding="utf-8"))
    original["scanner"]["input_directory"] = str(store.path.parent)
    assert yaml.safe_load(store.read_file()) == original


def test_conflict_and_failed_publish_preserve_file(store, monkeypatch):
    old = revision(store.read_file())
    before = store.read_file() + b"# other\n"
    store.path.write_bytes(before)
    with pytest.raises(Conflict):
        store.save(old, {"concurrency.movies": 2}, [])
    real = os.replace

    def fail(source, target):
        if target == store.path:
            raise PermissionError
        return real(source, target)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(PermissionError):
        store.save(revision(before), {"concurrency.movies": 2}, [])
    assert store.read_file() == before
    assert not list(store.path.parent.glob(".javsp-panel-????????"))


def test_independent_output_requires_explicit_absolute_directory_and_relative_template(store):
    token = store.describe()["revision"]
    key = "summarizer.path.output_directory"
    template = "summarizer.path.output_folder_pattern"
    with pytest.raises(SettingsError, match="绝对路径") as error:
        store.prepare(token, {key: "library"}, [])
    assert error.value.key == key
    absolute = str(store.path.parent / "library/{num}")
    sample = store.prepare(token, {template: absolute}, [])[3]
    assert sample["directory"] == str(store.path.parent / "library/ABC-123")
    with pytest.raises(SettingsError, match="相对模板") as error:
        store.prepare(token, {key: str(store.path.parent), template: absolute}, [])
    assert error.value.key == template
