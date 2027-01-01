"""用本地 HTTP、空挂载和真实子进程验证控制面板，不下载数据或模型。"""

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import uvicorn

from javsp.panel.auth import Auth
from javsp.panel.config_store import ConfigStore
from javsp.panel.preview import SettingsError
from javsp.panel.server import create_app
from javsp.panel.supervisor import Supervisor


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "media").mkdir()
    (tmp_path / "models").mkdir()
    monkeypatch.setenv("JAVSP_TRANSLATOR__MODEL_DIR", str(tmp_path / "models"))
    monkeypatch.setenv("JAVSP_SCANNER__INPUT_DIRECTORY", str(tmp_path / "media"))
    store = ConfigStore([])
    return Supervisor(store, store.port())


@pytest.fixture
def client(manager):
    app = create_app(manager)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, access_log=False, ws="none", log_config=None)
    server = app.state.server = uvicorn.Server(config)
    with config.bind_socket() as sock, requests.Session() as http:
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/"
        http.trust_env = False
        http.headers["X-JavSP"] = "1"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while thread.is_alive() and not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started

            def request(name, data=None, **options):
                return http.request("GET" if data is None else "POST", url + name, json=data, timeout=8, **options)
            yield request
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive() and not manager.process


def pair(request):
    path = Path("config/.javsp-panel-pair")
    assert path.stat().st_mode & 0o077 == 0
    result = request("login", {"pairing": path.read_text(), "password": "password-for-temp-only"})
    assert result.status_code == 200
    assert "HttpOnly" in result.headers["Set-Cookie"]
    assert not path.exists()
    return request("settings").json()


def test_assets_are_available_before_login_and_do_not_serve_user_files(client):
    page = client("../")
    assert page.ok and 'name="viewport"' in page.text and "/assets/app.js" in page.text
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    for name in ("app.js", "style.css", "icons.svg", "logo.svg", "fields.js"):
        asset = client("../assets/" + name)
        assert asset.ok and asset.content
        assert asset.headers["X-Content-Type-Options"] == "nosniff"
    for name in ("config.yml", ".javsp-panel-pair", "server.py", "%2e%2e%2fconfig%2fconfig.yml"):
        assert client("../assets/" + name).status_code == 404


def test_pairing_code_logged_once_per_unpaired_start(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="javsp.panel.auth")
    first_code = Auth(tmp_path).pairing.read_text()
    assert caplog.text.count(first_code) == 1

    caplog.clear()
    auth = Auth(tmp_path)
    code = auth.pairing.read_text()
    assert code != first_code
    password = "password-for-temp-only"
    with pytest.raises(SettingsError, match="初始化码无效"):
        auth.login(password, first_code)
    session = auth.login(password, code)
    assert caplog.text.count(code) == 1
    assert first_code not in caplog.text
    assert password not in caplog.text and session not in caplog.text

    caplog.clear()
    paired = Auth(tmp_path)
    assert not paired.first and not paired.pairing.exists()
    assert "初始化码" not in caplog.text and code not in caplog.text


def test_pairing_sessions_and_csrf(client):
    assert client("session").json() == {"authenticated": False, "first": True}
    for name in ("history", "settings", "status"):
        assert client(name).status_code == 401
    assert client("save", {}).status_code == 401
    assert client("login", {"password": "wrong-password"}).status_code == 422
    pair(client)
    assert client("activity", {}, headers={"Origin": "https://invalid.example"}).status_code == 422
    assert client("save", {}, headers={"X-JavSP": ""}).status_code == 422
    assert client("status").headers["Cache-Control"] == "no-store"
    assert client("logout", {}).ok
    assert client("settings").status_code == 401
    assert client("login", {"password": "wrong-password"}).status_code == 422
    assert client("login", {"password": "password-for-temp-only"}).ok
    assert client("session").json() == {"authenticated": True, "first": False}
    assert not Auth(Path("config")).logged_in(None)


def test_first_run_preview_save_conflict_restore_never_runs(client):
    data = pair(client)
    assert client("action", {"command": "start", "revision": "new"}).status_code == 422
    assert data["first"] and not Path("config/config.yml").exists()
    form = {"revision": data["revision"], "changes": {"summarizer.nfo.title_pattern": "{num}（{year}）",
                                                    "network.proxy_server": "http://a:private@proxy.invalid:9090"}}
    preview = client("preview", form)
    assert preview.json()["preview"]["title"] == "ABC-123（2025）" and "private" not in preview.text
    assert not Path("config/config.yml").exists()
    first = client("save", form)
    assert first.ok and first.json()["status"]["state"] == "ready"
    assert "private" not in first.text
    assert client("save", form).status_code == 409
    assert client("action", {"command": "start", "revision": "new"}).status_code == 409
    assert client("action", {"command": "start"}).status_code == 409
    rev = first.json()["settings"]["revision"]
    assert client("save", {"revision": rev, "changes": {"web.paused": True}}).status_code == 422
    assert client("save", {"revision": rev, "changes": {"web.port": 18080}}).json()["field"] == "web.port"
    answer = client("save", {"revision": rev, "changes": {"web.port": 8089}})
    assert answer.json()["status"]["pending"] == ["web.port"]
    assert answer.json()["status"]["desired"]["web.port"] == 8089 and "private" not in answer.text
    history = client("history")
    assert "private" not in history.text
    item = history.json()["items"][0]
    restored = client("save", {"revision": answer.json()["settings"]["revision"], "restore": item["name"]})
    assert restored.json()["settings"]["values"]["web.port"] == 28657
    assert "web.port" not in restored.json()["status"]["pending"]
    assert not client("status").json()["running"]


def wait_state(client, state):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        status = client("status").json()
        if status["state"] == state:
            return status
        time.sleep(0.05)
    pytest.fail(f'{state} 未到达，当前状态 {status["state"]} {status["error"]}')


@pytest.mark.skipif(sys.platform != "linux", reason="inotify")
def test_real_service_lifecycle_and_temporary_pause(client):
    data = pair(client)
    form = {"revision": data["revision"], "changes": {"service.mode": "service", "service.scan_interval": 0}}
    saved = client("save", form).json()["settings"]
    path = Path("config/config.yml")
    original = path.read_bytes()

    def action(command):
        return client("action", {"revision": saved["revision"], "command": command})

    assert action("start").ok
    assert action("start").status_code == 422
    wait_state(client, "idle")
    assert client("action", {"command": "scan", "revision": "stale"}).status_code == 409
    assert action("scan").ok
    assert wait_state(client, "idle")["current"]["service.scan_interval"] == 0
    assert action("pause").ok
    assert wait_state(client, "paused")["seconds"] is None
    assert path.read_bytes() == original and not client("history").json()["items"]
    assert action("scan").status_code == 422
    assert action("continue").ok
    wait_state(client, "idle")
    saved = client("save", {"revision": saved["revision"], "changes": {
        "other.debug": True, "service.scan_interval": 60, "translator.generation.top_k": 17,
    }}).json()["settings"]
    deadline = time.monotonic() + 5
    while client("status").json()["pending"] and time.monotonic() < deadline:
        time.sleep(0.05)
    status = client("status").json()
    assert not status["pending"] and status["current"]["translator.generation.top_k"] == 17
    assert action("restart").ok
    assert wait_state(client, "idle")["current"]["service.scan_interval"] == 60


def test_recovery_marker_blocks_actions_and_survives_new_supervisor(client, manager):
    pair(client)
    marker = Path("config/.javsp-service.paused")
    marker.touch()
    assert client("status").json()["state"] == "blocked"
    assert client("action", {"command": "start", "revision": "new"}).status_code == 422
    assert client("health").status_code == 503
    fresh = Supervisor(manager.store, manager.port)
    fresh.boot()
    assert fresh.status()["state"] == "blocked" and marker.is_file()


@pytest.mark.parametrize("code", [0, 1])
def test_countdown_uses_batch_end_and_actions_not_polling(manager, code):
    manager.boot()
    now = 100
    manager.clock = lambda: now
    manager.current = manager.saved
    manager.finished = code
    manager.process = SimpleNamespace(is_alive=lambda: False, exitcode=code, close=lambda: None, join=lambda: None)
    manager.connection = SimpleNamespace(closed=True)
    assert manager.status()["seconds"] == 600
    now += 590
    for _ in range(5):
        assert manager.status()["seconds"] == 10
    manager.touch()
    assert manager.status()["seconds"] == 600
    assert manager.exit_code == code
    manager.action("pause")
    now += 1000
    assert manager.status()["state"] == "paused" and manager.deadline is None
    assert "paused" not in json.dumps(manager.store.describe())
    fresh = Supervisor(manager.store, manager.port)
    fresh.boot()
    assert fresh.state == "setup"


def test_status_keeps_only_the_latest_failure_details(manager):
    for count in range(55):
        manager._message({"kind": "result", "task": "1", "success": False, "movie": f"ABC-{count}", "reason": "failed"})
    assert manager.status()["failed"] == 55
    assert [item["movie"] for item in manager.status()["failures"]] == [f"ABC-{count}" for count in range(5, 55)]


def test_config_error_can_be_fixed_without_running(manager):
    Path("config").mkdir()
    path = Path("config/config.yml")
    path.write_text("bad: [")
    manager.boot()
    assert manager.state == "error" and manager.exit_code == 1
    assert manager.deadline is None and manager.process is None
    with pytest.raises(SettingsError):
        manager.action("start")
    assert path.read_text() == "bad: ["


def test_port_and_directory_changes_check_bounds(manager, monkeypatch):
    monkeypatch.delenv("JAVSP_SCANNER__INPUT_DIRECTORY")
    media = Path.cwd() / "media"
    path = Path("config/config.yml")
    path.parent.mkdir()
    path.write_text(f"scanner: {{input_directory: {media}}}\n"
                    "summarizer: {path: {output_folder_pattern: 'old/{num}'}}")
    manager.initial = manager.store.config(manager.store.read_file())
    (media / "old").mkdir()
    rev = manager.store.describe()["revision"]
    for key, value in [("scanner.input_directory", os.path.abspath("/")),
                       ("summarizer.path.output_folder_pattern", "other/{num}"),
                       ("summarizer.path.output_folder_pattern", "/etc/{num}")]:
        with pytest.raises(SettingsError):
            manager.store.save(rev, {key: value}, [], guard=manager.guard)


def test_usable_port_and_error_repair_keep_custom_mounts(manager):
    Path("config").mkdir()
    path = Path("config/config.yml")
    path.write_text("web: {port: 19832}\nservice: {mode: typo}")
    assert manager.store.port() == 19832
    manager.boot()
    assert manager.state == "error"
    token = manager.store.describe()["revision"]
    cfg = manager.store.save(token, {"service.mode": "service"}, [], repair=True, guard=manager.guard)
    manager.apply(cfg)
    assert manager.state == "ready" and manager.process is None
    assert manager.store.history()[0]["invalid"]


def test_panel_bind_port_matches_normalized_environment_and_cli(monkeypatch, manager):
    monkeypatch.setenv("JAVSP_web__port", "19832")
    for arguments, port in (([], 19832), (["--oweb.port", "19833"], 19833)):
        store = ConfigStore(arguments)
        assert store.port() == store.config(None).web.port == port
    manager.store.path.parent.mkdir()
    manager.store.path.write_text("invalid: [")
    assert ConfigStore([]).port() == 19832


def test_root_publishes_pairing_and_config_for_mount_owner(manager, monkeypatch):
    directory = Path("config")
    directory.mkdir()
    original = directory.stat()
    ownership = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: ownership.append((os.fstat(fd).st_mode & 0o777, uid, gid)))
    auth = Auth(directory)
    manager.store.save("new", {}, [])
    assert auth.pairing.is_file() and manager.store.path.is_file()
    assert ownership == [(0o600, original.st_uid, original.st_gid)] * 2


def test_repair_displays_deployment_overrides_and_can_fix_malformed_template(manager):
    path = Path("config/config.yml")
    path.parent.mkdir()
    path.write_text("invalid: [")
    page = manager.store.describe()
    assert page["error"] and page["locks"]["scanner.input_directory"] == "环境变量"
    assert page["values"]["scanner.input_directory"] == str(Path.cwd() / "media")
    path.write_text('summarizer: {path: {output_folder_pattern: "old/{num"}}')
    manager.boot()
    assert manager.state == "error"
    token = manager.store.describe()["revision"]
    key = "summarizer.path.output_folder_pattern"
    fixed = manager.store.save(token, {key: "fixed/{num}"}, [], guard=manager.guard)
    manager.apply(fixed)
    assert manager.state == "ready" and manager.store.history()[0]["values"][key] == "old/{num"


def test_running_output_is_protected_even_before_first_commit(manager):
    key = "summarizer.path.output_folder_pattern"
    ignored = "scanner.ignored_folder_name_pattern"
    manager.initial = manager.store.config(None)
    manager.current = manager.store.config(b"summarizer: {path: {output_folder_pattern: 'running/{num}'}}")
    manager.saved = manager.store.config(b"summarizer: {path: {output_folder_pattern: 'saved/{num}'}}")
    manager.process = object()
    root = manager.current.scanner.input_directory
    assert not (root / "running").exists()
    changes = {key: "new/{num}"}
    with pytest.raises(SettingsError, match="原输出目录仍在扫描范围内"):
        manager.store.save("new", changes, [], guard=manager.guard)
    assert manager.store.read_file() is None
    manager.store.save("new", {**changes, ignored: ["^running$"]}, [], guard=manager.guard)


def test_output_path_safety_even_on_first_run_and_when_changing_root(manager, monkeypatch):
    media = Path.cwd() / "media"
    inside = media / "output" / "actor"
    inside.mkdir(parents=True)
    path = Path("config/config.yml")
    path.parent.mkdir()
    path.write_text(f"scanner: {{input_directory: {media}}}\n"
                    "summarizer: {path: {output_folder_pattern: 'output/{num}'}}")
    monkeypatch.delenv("JAVSP_SCANNER__INPUT_DIRECTORY")
    store = ConfigStore([])
    manager.initial = store.config(store.read_file())
    token = store.describe()["revision"]
    for changes in (
        {"summarizer.path.output_folder_pattern": "/{year}/{num}"},
        {"scanner.input_directory": str(inside)},
    ):
        with pytest.raises(SettingsError):
            store.save(token, changes, [], guard=manager.guard)
    assert store.describe()["revision"] == token
    for directory in ("models", "config"):
        path.write_text(f"scanner: {{input_directory: {media}}}\n"
                        f"summarizer: {{path: {{output_folder_pattern: '{Path.cwd() / directory}/{{num}}'}}}}")
        manager.initial = store.config(store.read_file())
        with pytest.raises(SettingsError, match="输出目录"):
            manager.guard(manager.initial)


def test_restart_requires_unchanged_confirmed_configuration(manager):
    path = Path("config/config.yml")
    path.parent.mkdir()
    path.write_text("service: {mode: service}")
    manager.initial = manager.current = manager.saved = manager.store.config(path.read_bytes())
    manager.connection = SimpleNamespace(closed=False, poll=lambda: False, send=lambda message: None, close=lambda: None)
    manager.process = SimpleNamespace(is_alive=lambda: True, exitcode=0, close=lambda: None, join=lambda: None)
    manager.action("restart", manager.store.describe()["revision"])
    assert manager.intent == "restarting"
    path.write_text("service: {mode: batch}")
    manager.finished = 0
    manager.process.is_alive = lambda: False
    manager.tick()
    assert manager.process is None and manager.state == "error" and "配置已修改" in manager.error


def test_scan_requires_idle_service_and_rejects_second_request(manager, monkeypatch):
    manager.store.path.parent.mkdir(exist_ok=True)
    cfg = manager.store.save("new", {"service.mode": "service"}, [])
    token = manager.store.describe()["revision"]
    manager.current = manager.saved = cfg
    manager.process = object()
    monkeypatch.setattr(manager, "tick", lambda: None)
    sent = []
    monkeypatch.setattr(manager, "_send", sent.append)
    for state in ("running", "preparing", "paused"):
        manager.state = state
        with pytest.raises(SettingsError):
            manager.action("scan", token)
    manager.state = "idle"
    manager.action("scan", token)
    assert manager.status()["state"] == "scanning"
    with pytest.raises(SettingsError):
        manager.action("scan", token)
    assert sent == ["scan"]
    manager._message({"kind": "scanned", "error": "扫描失败"})
    assert manager.status()["state"] == "idle" and manager.status()["error"] == "扫描失败"
    manager._message({"kind": "scanned", "error": ""})
    assert not manager.status()["error"]


def test_output_mount_validation_preview_and_previous_library(manager):
    manager.initial = manager.store.config(None)
    root = manager.initial.scanner.input_directory
    library = root / "library"
    library.mkdir()
    key = "summarizer.path.output_directory"
    store = manager.store
    for path in (root / "missing", Path.cwd() / "models", Path.cwd(), Path.cwd() / "other"):
        if path.name == "other":
            path.mkdir()
        with pytest.raises(SettingsError, match="输出目录"):
            store.save("new", {key: str(path)}, [], guard=manager.guard)
        assert store.read_file() is None
    changes = {key: str(library)}
    sample = store.prepare("new", changes, [])[3]
    assert Path(sample["directory"]).is_relative_to(library / "#整理完成")
    assert not list(library.iterdir())
    manager.saved = store.save("new", changes, [], guard=manager.guard)
    token = store.describe()["revision"]
    with pytest.raises(SettingsError, match="原输出目录"):
        store.save(token, {}, [key], guard=manager.guard)
    cfg = store.save(token, {"scanner.ignored_folder_name_pattern": ["^library$"]}, [key], guard=manager.guard)
    assert cfg.summarizer.path.output_directory is None
