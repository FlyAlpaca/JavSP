"""配置文件失败应保留上下文，不能静默回退默认值。"""

import pytest

from javsp.config import ConfigLoadError, _user_config_source, load_config


def test_empty_config_uses_defaults(tmp_path):
    path = tmp_path / 'config.yml'
    path.write_text('', encoding='utf-8')
    assert _user_config_source(path) is None


@pytest.mark.parametrize('content', ['scanner: [', '- scalar', 'false'])
def test_invalid_config_stops(tmp_path, content):
    path = tmp_path / 'config.yml'
    path.write_text(content, encoding='utf-8')
    with pytest.raises(ConfigLoadError):
        _user_config_source(path)


def test_missing_explicit_config_preserves_cause(tmp_path):
    with pytest.raises(ConfigLoadError) as error:
        _user_config_source(tmp_path / 'missing.yml')
    assert isinstance(error.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize('source', ['file', 'environment', 'cli'])
def test_removed_options_are_ignored_with_safe_migration_notice(tmp_path, monkeypatch, caplog, source):
    path = tmp_path / 'config.yml'
    path.write_text('{}', encoding='utf-8')
    argv = ['-c', str(path)]
    removed = {
        'crawler.online_enabled': 'true',
        'crawler.normalize_actress_name': 'false',
        'crawler.required_keys': 'private-value',
        'crawler.respect_site_avid': 'false',
        'r18dev.enabled': 'false',
        'network.proxy_free': 'private-value',
        'concurrency.crawlers': 'invalid-value',
    }
    if source == 'file':
        path.write_text(
            'crawler:\n  online_enabled: true\n  normalize_actress_name: false\n'
            '  required_keys: private-value\n  respect_site_avid: false\n'
            'r18dev:\n  enabled: false\nnetwork:\n  proxy_free: private-value\n'
            'concurrency:\n  crawlers: invalid-value\n', encoding='utf-8',
        )
    elif source == 'environment':
        for key, value in removed.items():
            monkeypatch.setenv('JAVSP_' + key.replace('.', '__').upper(), value)
    else:
        for key, value in removed.items():
            argv.extend(['--o' + key, value])
    cfg = load_config(argv)
    assert not hasattr(cfg, 'crawler')
    assert not hasattr(cfg.r18dev, 'enabled')
    assert not hasattr(cfg.network, 'proxy_free')
    assert not hasattr(cfg.concurrency, 'crawlers')
    assert cfg.r18dev.update_interval == "monthly"
    assert cfg.r18dev.required_keys == ['cover', 'title']
    assert cfg.r18dev.normalize_actress_name and cfg.r18dev.respect_source_id
    for key in ('crawler', 'r18dev.enabled', 'network.proxy_free', 'concurrency.crawlers'):
        assert key in caplog.text
    assert 'private-value' not in caplog.text and 'invalid-value' not in caplog.text
    assert 'r18dev.respect_source_id' in caplog.text


def test_local_rule_precedence_and_independent_loads(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    path.write_text(
        'r18dev:\n  required_keys: [title]\n  normalize_actress_name: false\n  respect_source_id: false\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('JAVSP_R18DEV__RESPECT_SOURCE_ID', 'true')
    first = load_config(['-c', str(path), '--or18dev.respect_source_id', 'false'])
    second = load_config(['-c', str(path)])
    assert not first.r18dev.respect_source_id and second.r18dev.respect_source_id
    assert first.r18dev.required_keys == ['title'] and not first.r18dev.normalize_actress_name
    monkeypatch.delenv('JAVSP_R18DEV__RESPECT_SOURCE_ID')
    assert not load_config(['-c', str(path)]).r18dev.respect_source_id
    assert first is not second


def test_database_update_interval_precedence(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text("r18dev:\n  update_interval: weekly\n", encoding="utf-8")
    args = ["-c", str(path)]
    assert load_config(args).r18dev.update_interval == "weekly"
    monkeypatch.setenv("JAVSP_R18DEV__UPDATE_INTERVAL", "quarterly")
    assert load_config(args).r18dev.update_interval == "quarterly"
    assert load_config([*args, "--or18dev.update_interval", "yearly"]).r18dev.update_interval == "yearly"


@pytest.mark.parametrize('key,value', [('required_keys', '[not_a_field]'), ('normalize_actress_name', 'invalid'),
                                       ('respect_source_id', 'invalid'), ('update_interval', 'daily')])
def test_invalid_local_rules_are_rejected(tmp_path, key, value):
    path = tmp_path / 'config.yml'
    path.write_text(f'r18dev:\n  {key}: {value}\n', encoding='utf-8')
    with pytest.raises(ValueError):
        load_config(['-c', str(path)])


@pytest.mark.parametrize("argv", [
    ["--dry-run"], ["--preview"], ["--osummarizer.move_file", "false"],
    ["--osummarizer.move_files"], ["--o", "true"], ["--osummarizer..move_files", "false"],
    ["--oscanner", "true", "--oscanner.minimum_size", "50MiB"],
    ["--oscanner.input_directory", ""], ["--oscanner.input_directory", "  "],
])
def test_unsafe_arguments_stop_before_startup(argv):
    with pytest.raises(ValueError):
        load_config(argv)


@pytest.mark.parametrize("value", ["[]", "['']", "['.']", "['*.mp4']", "['mp4,mkv']", "['.mp4', 'a/b']"])
def test_reject_invalid_video_extensions(tmp_path, value):
    path = tmp_path / "config.yml"
    path.write_text(f"scanner:\n  filename_extensions: {value}\n")
    with pytest.raises(ValueError, match="filename_extensions"):
        load_config(["-c", str(path)])


def test_normalize_video_extensions(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("scanner:\n  filename_extensions: [' .MP4 ', MKV, .mp4, 3gp]\n")
    assert load_config(["-c", str(path)]).scanner.filename_extensions == [".mp4", ".mkv", ".3gp"]


def test_unknown_user_and_environment_keys_stop(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text("summarizer:\n  move_file: false\n")
    with pytest.raises(ValueError, match="move_file"):
        load_config(["-c", str(path)])
    monkeypatch.setenv("JAVSP_SUMMARIZER__MOVE_FILE", "false")
    with pytest.raises(ValueError, match="move_file"):
        load_config([])
    monkeypatch.delenv("JAVSP_SUMMARIZER__MOVE_FILE")
    monkeypatch.setenv("JAVSP_SCANNER__INPUT_DIRECTORY", "")
    with pytest.raises(ValueError, match="input_directory"):
        load_config([])


def test_service_settings_precedence(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text("{}", encoding="utf-8")
    args = ["-c", str(path)]
    assert load_config(args).service.model_dump() == {"mode": "batch", "scan_interval": 3600}
    path.write_text("service: {mode: service, scan_interval: 90}", encoding="utf-8")
    assert load_config(args).service.mode == "service"
    assert load_config(args).service.scan_interval == 90
    monkeypatch.setenv("JAVSP_SERVICE__MODE", "batch")
    monkeypatch.setenv("JAVSP_SERVICE__SCAN_INTERVAL", "0")
    assert load_config(args).service.model_dump() == {"mode": "batch", "scan_interval": 0}
    assert load_config([*args, "--oservice.mode", "service", "--oservice.scan_interval", "120"]).service.scan_interval == 120


@pytest.mark.parametrize("field,value", [
    ("mode", "watch"), ("scan_interval", "-1"), ("scan_interval", "1.5"),
    ("stable_time", "30"), ("multi_cd_wait", "300"), ("idle_timeout", "600"),
])
def test_service_rejects_invalid_or_fixed_options(field, value):
    with pytest.raises(ValueError):
        load_config(["--oservice." + field, value])


def test_only_web_port_supported(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text("web: {port: 8080}", encoding="utf-8")
    args = ["-c", str(path)]
    assert load_config([]).web.port == 28657
    assert load_config(args).web.port == 8080
    monkeypatch.setenv("JAVSP_WEB__PORT", "8888")
    assert load_config(args).web.port == 8888
    assert load_config([*args, "--oweb.port", "9999"]).web.port == 9999
    for key in ["paused", "enabled", "idle_timeout"]:
        with pytest.raises(ValueError, match=key):
            load_config([*args, "--oweb." + key, "true"])


@pytest.mark.parametrize("port", ["0", "65536", "18080", "1.5", "true"])
def test_invalid_web_port(tmp_path, port):
    path = tmp_path / "config.yml"
    path.write_text(f"web: {{port: {port}}}", encoding="utf-8")
    with pytest.raises(ValueError, match="port"):
        load_config(["-c", str(path)])


def test_output_directory_follows_input_unless_overridden(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text("{}")
    args = ["-c", str(path)]
    assert load_config(args).summarizer.path.output_directory is None
    path.write_text(f"summarizer: {{path: {{output_directory: '{tmp_path / 'file'}'}}}}")
    assert load_config(args).summarizer.path.output_directory == tmp_path / "file"
    monkeypatch.setenv("JAVSP_SUMMARIZER__PATH__OUTPUT_DIRECTORY", str(tmp_path / "env"))
    assert load_config(args).summarizer.path.output_directory == tmp_path / "env"
    option = "--osummarizer.path.output_directory"
    assert load_config([*args, option, str(tmp_path / "cli")]).summarizer.path.output_directory == tmp_path / "cli"
    assert load_config([*args, option, ""]).summarizer.path.output_directory is None


@pytest.mark.parametrize("directory, pattern", [
    ("relative", "{num}"), ("/", "{num}"), ("/output/../config", "{num}"),
    ("/output", "/elsewhere/{num}"), ("/output", "../{num}"),
])
def test_invalid_output_directory_or_template(directory, pattern):
    with pytest.raises(ValueError, match="输出目录"):
        load_config(["--osummarizer.path.output_directory", directory, "--osummarizer.path.output_folder_pattern", pattern])
