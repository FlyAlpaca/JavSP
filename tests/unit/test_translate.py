"""本地模型准备、请求和元数据翻译的离线测试。"""

import hashlib
import logging
import multiprocessing
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from javsp.cache_lock import cache_lock
from javsp.config import Translator, load_config
from javsp.datatype import MovieInfo
from javsp.download import DownloadError, DownloadProgress, DownloadSpec, ObjectChanged, download_file, parts
from javsp.translate import (
    MODELS,
    LocalTranslator,
    ModelSpec,
    TranslateError,
    _prompt,
    ensure_model,
    translate_movie_info,
)


def test_default_and_removed_config():
    cfg = load_config()
    assert cfg.translator.model == "hy_mt2_7b_q4_k_m"
    assert cfg.translator.runtime.ctx_size == 8192
    assert cfg.translator.generation.top_p == 0.6
    assert Translator(model="hy_mt2_1_8b_q4_k_m").model == "hy_mt2_1_8b_q4_k_m"
    for removed in ({"engine": None}, {"engine": {"type": "bing"}}, {"fields": {"title": False}}):
        with pytest.raises(ValueError, match="旧翻译配置已移除"):
            Translator.model_validate(removed)


@pytest.fixture
def small_model(monkeypatch):
    content = b"GGUF-test-model" * 100
    spec = ModelSpec("tencent/test", "revision", "test.gguf", len(content), hashlib.sha256(content).hexdigest())
    monkeypatch.setitem(MODELS, "hy_mt2_7b_q4_k_m", spec)
    return spec, content


def test_cached_model_needs_no_network(tmp_path, small_model):
    spec, content = small_model
    path = tmp_path / spec.filename
    path.write_bytes(content)
    session = MagicMock()
    assert ensure_model(Translator(model_dir=tmp_path), session) == path
    session.get.assert_not_called()


def _wait_for_model(directory, spec, started, ready):
    MODELS["hy_mt2_7b_q4_k_m"] = spec
    with cache_lock(directory / "other.gguf"):
        started.set()
    path = ensure_model(Translator(model_dir=directory, auto_download=False))
    assert path == directory / spec.filename
    ready.set()


def test_concurrent_model_start_waits_for_publish_and_rechecks_after_interrupt(tmp_path, small_model):
    spec, content = small_model
    path = tmp_path / spec.filename
    ctx = multiprocessing.get_context("spawn")
    started, ready = ctx.Event(), ctx.Event()
    waiter = ctx.Process(target=_wait_for_model, args=(tmp_path, spec, started, ready))
    try:
        with pytest.raises(KeyboardInterrupt), cache_lock(path):
            waiter.start()
            assert started.wait(10)  # 不同模型不争抢同一把锁。
            assert not ready.wait(0.2)
            path.write_bytes(content)
            raise KeyboardInterrupt
        waiter.join(10)
        assert waiter.exitcode == 0 and ready.is_set()
    finally:
        if waiter.is_alive():
            waiter.terminate()
            waiter.join(5)


def test_model_lock_failure_reuses_only_valid_cache(tmp_path, small_model):
    spec, content = small_model
    (tmp_path / f".javsp-{spec.filename}.lock").mkdir()
    cfg = Translator(model_dir=tmp_path)
    session = MagicMock()
    path = tmp_path / spec.filename
    path.write_bytes(b"X" * len(content))
    with pytest.raises(TranslateError, match="无有效缓存"):
        ensure_model(cfg, session)
    path.write_bytes(content)
    assert ensure_model(cfg, session) == path
    session.get.assert_not_called()


@pytest.fixture
def model_server(small_model, monkeypatch):
    spec, content = small_model
    monkeypatch.setattr("javsp.download.PART_SIZE", 256)
    state = SimpleNamespace(
        requests=[], ignore_range=False, probe_ignored=False, bad_range=False, fail_once=False, corrupted=False
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested = self.headers.get("Range")
            state.requests.append(requested)
            if requested and getattr(state, "reject", None) == ("probe" if requested == "bytes=0-0" else "range"):
                self.send_error(416)
                return
            data = b"X" * len(content) if state.corrupted else content
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", requested or "")
            if match and not state.ignore_range and not (state.probe_ignored and requested == "bytes=0-0"):
                start, end = map(int, match.groups())
                if state.bad_range and requested != "bytes=0-0":
                    self.send_response(206)
                    # 首片从 0 开始，固定返回 0 会误报为合法范围，空响应先结束时其他线程可能还未发出请求。
                    self.send_header("Content-Range", f"bytes {start + 1}-{end}/{len(data)}")
                    self.end_headers()
                    return
                chunk = data[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                chunk = data
                self.send_response(200)
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            if state.fail_once and requested != "bytes=0-0":
                state.fail_once = False
                self.wfile.write(chunk[: len(chunk) // 2])
                self.wfile.flush()
                self.close_connection = True
            else:
                self.wfile.write(chunk)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    monkeypatch.setattr(ModelSpec, "url", property(lambda self: f"http://127.0.0.1:{server.server_port}/model"))
    yield state
    server.shutdown()
    thread.join()
    server.server_close()


def test_download_replaces_invalid_cache_atomically(tmp_path, small_model, model_server, caplog):
    caplog.set_level("INFO", logger="javsp.translate")
    spec, content = small_model
    path = tmp_path / spec.filename
    path.write_bytes(b"damaged")
    assert ensure_model(Translator(model_dir=tmp_path)) == path
    assert path.read_bytes() == content
    assert list(tmp_path.glob("*.part")) == []
    assert len([item for item in model_server.requests if item != "bytes=0-0"]) == (spec.size + 255) // 256
    assert "下载翻译模型: 0%" in caplog.text
    assert "下载翻译模型: 100%" in caplog.text


def test_model_download_uses_configured_proxy(tmp_path, small_model, monkeypatch):
    _, content = small_model
    response = MagicMock(status_code=200, headers={})
    response.iter_content.return_value = [content]
    session = MagicMock()
    session.get.return_value.__enter__.return_value = response
    network = SimpleNamespace(proxy_server="http://proxy:7890")

    ensure_model(Translator(model_dir=tmp_path), session, proxy=network.proxy_server)

    assert session.get.call_args_list[0].kwargs["proxies"] == {
        "http": "http://proxy:7890",
        "https": "http://proxy:7890",
    }


def test_segment_connections_receive_proxy(tmp_path, small_model, model_server, monkeypatch):
    import requests.sessions

    _, content = small_model
    network = SimpleNamespace(proxy_server="http://proxy:7890")
    original_get = requests.sessions.Session.get
    seen = []

    def get_without_proxy(client, url, **kwargs):
        seen.append(kwargs.pop("proxies", None))
        return original_get(client, url, **kwargs)

    monkeypatch.setattr(requests.sessions.Session, "get", get_without_proxy)
    ensure_model(Translator(model_dir=tmp_path), proxy=network.proxy_server)
    assert len(seen) == 1 + (len(content) + 255) // 256  # 范围探测和固定大小的小片
    assert all(item == {"http": "http://proxy:7890", "https": "http://proxy:7890"} for item in seen)


@pytest.mark.parametrize("outcome", ["ok", "fallback", "failure", "cancel"])
def test_segment_sessions_are_reused_per_worker_and_closed(tmp_path, small_model, model_server, monkeypatch, outcome):
    spec, content = small_model
    model_server.bad_range = outcome == "fallback"
    model_server.fail_once = outcome == "failure"
    sessions = []

    class WorkerSession(requests.Session):
        def __init__(self):
            super().__init__()
            self.owner = threading.current_thread()
            self.calls = self.closes = 0
            sessions.append(self)

        def get(self, *args, **kwargs):
            assert threading.current_thread() is self.owner
            assert not self.closes
            self.calls += 1
            if outcome == "cancel":
                raise KeyboardInterrupt
            return super().get(*args, **kwargs)

        def close(self):
            self.closes += 1
            super().close()

    cfg = Translator(model_dir=tmp_path)
    with requests.Session() as caller:
        monkeypatch.setattr(requests, "Session", WorkerSession)
        if outcome in ("ok", "fallback"):
            assert ensure_model(cfg, caller).read_bytes() == content
        else:
            with pytest.raises(KeyboardInterrupt if outcome == "cancel" else TranslateError):
                ensure_model(cfg, caller)
            assert not (tmp_path / spec.filename).exists()

    assert 0 < len(sessions) <= 4
    assert all(session.closes == 1 for session in sessions)
    if outcome == "ok":
        assert any(session.calls > 1 for session in sessions)
    if outcome == "fallback":
        assert model_server.requests[-1] is None


def test_failed_download_preserves_existing_file(tmp_path, small_model):
    spec, _ = small_model
    path = tmp_path / spec.filename
    path.write_bytes(b"old")
    session = MagicMock()
    session.get.side_effect = requests.ConnectionError("offline")
    with pytest.raises(TranslateError, match="模型下载失败"):
        ensure_model(Translator(model_dir=tmp_path), session)
    assert path.read_bytes() == b"old"
    assert list(tmp_path.glob("*.part")) == []


def test_resume_partial_segment(tmp_path, small_model, model_server, monkeypatch):
    spec, content = small_model
    monkeypatch.setattr("javsp.download.CHUNK_SIZE", 32)
    model_server.fail_once = True
    with pytest.raises(TranslateError, match="模型下载失败"):
        ensure_model(Translator(model_dir=tmp_path))
    parts = list(tmp_path.glob("*.part*"))
    assert parts and any(part.stat().st_size for part in parts)
    previous = len(model_server.requests)
    assert ensure_model(Translator(model_dir=tmp_path)).read_bytes() == content
    segment_start = set(range(0, spec.size, 256))
    assert any(
        request and int(request.removeprefix("bytes=").split("-")[0]) not in segment_start
        for request in model_server.requests[previous:]
        if request != "bytes=0-0"
    )
    assert not list(tmp_path.glob("*.part*"))


@pytest.mark.parametrize("mode", ["ignore_range", "bad_range"])
def test_range_fallback(tmp_path, small_model, model_server, mode):
    _, content = small_model
    setattr(model_server, mode, True)
    assert ensure_model(Translator(model_dir=tmp_path)).read_bytes() == content
    assert None in model_server.requests


def test_single_connection_resume(tmp_path, small_model, model_server, monkeypatch):
    _, content = small_model
    monkeypatch.setattr("javsp.download.CHUNK_SIZE", 32)
    model_server.probe_ignored = True
    model_server.fail_once = True
    with pytest.raises(TranslateError, match="模型下载失败"):
        ensure_model(Translator(model_dir=tmp_path))
    previous = len(model_server.requests)
    assert ensure_model(Translator(model_dir=tmp_path)).read_bytes() == content
    assert any(request and request != "bytes=0-0" for request in model_server.requests[previous:])


def test_checksum_failure_preserves_existing_cache(tmp_path, small_model, model_server):
    spec, _ = small_model
    old = tmp_path / spec.filename
    old.write_bytes(b"old")
    model_server.corrupted = True
    with pytest.raises(TranslateError, match="校验失败"):
        ensure_model(Translator(model_dir=tmp_path))
    assert old.read_bytes() == b"old"
    assert not list(tmp_path.glob("*.part*"))


@pytest.mark.parametrize("suffix", [".part-v2-0", ".single.part"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_resume_never_appends_to_linked_files(tmp_path, small_model, model_server, suffix, kind):
    spec, content = small_model
    original = tmp_path / "other"
    original.write_bytes(content[:32])
    part = Path(f"{spec.download_spec(tmp_path).prefix}{suffix}")
    if kind == "symlink":
        part.symlink_to(original)
    else:
        part.hardlink_to(original)
    with pytest.raises(TranslateError, match="链接"):
        ensure_model(Translator(model_dir=tmp_path))
    assert original.read_bytes() == content[:32]
    assert part.samefile(original) and not (tmp_path / spec.filename).exists()


def test_full_response_cannot_truncate_link_created_during_request(tmp_path):
    original = tmp_path / "original"
    original.write_bytes(b"keep")
    part = tmp_path / "object.single.part"
    spec = DownloadSpec("https://example.test/file", 5, tmp_path / "object")
    response = MagicMock(status_code=200, headers={})
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"fresh"]
    client = MagicMock()

    def request(*args, **kwargs):
        if client.get.call_count == 2:
            part.hardlink_to(original)
        return response

    client.get.side_effect = request
    with pytest.raises(DownloadError, match="链接"):
        download_file(spec, client=client, options={}, label="测试", logger=logging.getLogger(__name__))
    assert original.read_bytes() == b"keep"


def test_oversized_segment_is_discarded(tmp_path, small_model, model_server):
    spec, content = small_model
    start, end, part = parts(spec.download_spec(tmp_path))[0]
    part.write_bytes(b"X" * (end - start + 2))
    assert ensure_model(Translator(model_dir=tmp_path)).read_bytes() == content
    assert f"bytes={start}-{end}" in model_server.requests


def test_terminal_progress_uses_single_tqdm_bar(monkeypatch):
    bar = MagicMock()
    constructor = MagicMock(return_value=bar)
    monkeypatch.setattr("javsp.download.tqdm", constructor)
    monkeypatch.setattr("javsp.download.sys.stdout.isatty", lambda: True)
    with DownloadProgress(100, 25, "下载翻译模型", logging.getLogger("javsp.translate")) as progress:
        progress.update(20)
    assert constructor.call_args.kwargs["initial"] == 25
    assert constructor.call_args.kwargs["disable"] is False
    assert constructor.call_args.kwargs["file"] is sys.stdout
    assert constructor.call_args.kwargs["unit_scale"] is True
    assert constructor.call_args.kwargs["unit_divisor"] == 1024
    bar.update.assert_called_once_with(20)
    bar.close.assert_called_once()


def test_progress_logs_when_stdout_is_redirected(monkeypatch, caplog):
    bar = MagicMock()
    constructor = MagicMock(return_value=bar)
    monkeypatch.setattr("javsp.download.tqdm", constructor)
    monkeypatch.setattr("javsp.download.sys.stdout.isatty", lambda: False)
    monkeypatch.setattr("javsp.download.sys.stderr.isatty", lambda: True)
    caplog.set_level("INFO", logger="javsp.crawl.r18dev")

    with DownloadProgress(1024, 0, "下载 R18.dev 数据库", logging.getLogger("javsp.crawl.r18dev")) as progress:
        progress.update(1023)
        progress.update(1)

    assert constructor.call_args.kwargs["disable"] is True
    assert caplog.messages == [
        "下载 R18.dev 数据库: 0% (0 B / 1.00 KiB)",
        "下载 R18.dev 数据库: 99% (1023 B / 1.00 KiB)",
        "下载 R18.dev 数据库: 100% (1.00 KiB / 1.00 KiB)",
    ]


def test_resumed_download_scales_current_and_total_independently(monkeypatch, caplog):
    monkeypatch.setattr("javsp.download.sys.stdout.isatty", lambda: False)
    caplog.set_level("INFO", logger="javsp.translate")
    initial = 512 * 1024
    total = 1024**3
    with DownloadProgress(total, initial, "下载翻译模型", logging.getLogger("javsp.translate")) as progress:
        progress.update(total // 4 - initial)
        progress.update(3 * total // 4)

    assert caplog.messages == [
        "下载翻译模型: 0% (512.00 KiB / 1.00 GiB)",
        "下载翻译模型: 25% (256.00 MiB / 1.00 GiB)",
        "下载翻译模型: 100% (1.00 GiB / 1.00 GiB)",
    ]


def test_missing_model_offline_fails(tmp_path, small_model):
    with pytest.raises(TranslateError, match="模型缺失或校验失败"):
        ensure_model(Translator(model_dir=tmp_path, auto_download=False))


def test_runtime_starts_local_server_and_closes(tmp_path, small_model, monkeypatch):
    spec, content = small_model
    (tmp_path / spec.filename).write_bytes(content)
    process = MagicMock()
    process.poll.return_value = None
    monkeypatch.setattr("javsp.translate.subprocess.Popen", lambda command, **kwargs: process)
    session = MagicMock()
    session.get.return_value.ok = True
    session.get.return_value.json.return_value = {"status": "ok"}
    with LocalTranslator(Translator(model_dir=tmp_path), binary="llama-server", session=session) as runtime:
        assert runtime.base_url == "http://127.0.0.1:18080"
    process.terminate.assert_called_once()
    process.wait.assert_called_once()


def test_japanese_only_and_atomic_metadata_update():
    translator = SimpleNamespace(translate=MagicMock(side_effect=["中文标题", "中文简介"]))
    info = MovieInfo("ABC-123", title="日本語タイトル ABC-123", plot="日本語の紹介。")
    translate_movie_info(info, translator)
    assert (info.title, info.ori_title) == ("中文标题", "日本語タイトル ABC-123")
    assert (info.plot, info.ori_plot) == ("中文简介", "日本語の紹介。")
    assert [call.args[1] for call in translator.translate.call_args_list] == ["title", "plot"]

    translator.translate.reset_mock()
    info = MovieInfo("ABC-124", title="中文・标题", plot="English plot")
    translate_movie_info(info, translator)
    translator.translate.assert_not_called()
    assert info.ori_title is None and info.ori_plot is None


def test_translation_error_does_not_partially_update():
    translator = SimpleNamespace(translate=MagicMock(side_effect=["中文标题", TranslateError("timeout")]))
    info = MovieInfo("ABC-123", title="日本語タイトル", plot="日本語の紹介")
    with pytest.raises(TranslateError):
        translate_movie_info(info, translator)
    assert info.title == "日本語タイトル" and info.ori_title is None


def test_long_plot_is_chunked_and_keeps_order():
    translator = SimpleNamespace(translate=MagicMock(side_effect=lambda text, _: text.replace("あ", "中")))
    info = MovieInfo("ABC-123", plot="あ。" * 500)
    translate_movie_info(info, translator)
    assert info.plot == "中。" * 500
    assert translator.translate.call_count == 2


def test_field_prompts_and_invalid_output():
    assert "影片标题" in _prompt("日本語", "title")
    assert "不补写" in _prompt("日本語", "plot")
    session = MagicMock()
    session.post.return_value.json.return_value = {"choices": [{"message": {"content": "译文"}, "finish_reason": "stop"}]}
    runtime = LocalTranslator(Translator(), binary="llama-server", session=session)
    assert runtime.translate("日本語", "title") == "译文"
    payload = session.post.call_args.kwargs["json"]
    assert payload["messages"] == [{"role": "user", "content": _prompt("日本語", "title")}]
    assert payload["top_k"] == 20 and payload["repeat_penalty"] == 1.05
    session.post.return_value.json.return_value["choices"][0]["finish_reason"] = "length"
    with pytest.raises(TranslateError, match="截断"):
        runtime.translate("日本語", "title")


@pytest.mark.parametrize("phase", ["probe", "segment", "resume"])
def test_model_retries_full_get_on_http_416(tmp_path, small_model, model_server, caplog, phase):
    spec, content = small_model
    model_server.reject = "probe" if phase == "probe" else "range"
    if phase == "resume":
        model_server.probe_ignored = True
        (tmp_path / f".{spec.filename}.{spec.sha256}.single.part").write_bytes(content[:64])
    assert ensure_model(Translator(model_dir=tmp_path)).read_bytes() == content
    assert model_server.requests[-1] is None
    if phase == "resume":
        assert f"bytes=64-{len(content) - 1}" in model_server.requests
    assert "416" in caplog.text
    assert not list(tmp_path.glob("*.part*"))


@pytest.mark.parametrize("single_offset", [0, 512])
def test_fallback_or_resume_avoids_third_copy(tmp_path, small_model, model_server, single_offset):
    spec, content = small_model
    download = DownloadSpec(spec.url, spec.size, tmp_path / "mock-model", part_size=256)
    for start, end, part in parts(download)[:-1]:
        part.write_bytes(content[start:end + 1])
    if single_offset:
        (tmp_path / "mock-model.single.part").write_bytes(content[:single_offset])
    else:
        model_server.ignore_range = True
    with requests.Session() as client:
        result = download_file(download, client=client, options={}, label="模型", logger=logging.getLogger(__name__))
    assert result.read_bytes() == content
    assert sum(path.stat().st_size for path in tmp_path.iterdir()) <= spec.size * 2
    if single_offset:
        assert f"bytes={single_offset}-{len(content) - 1}" in model_server.requests


@pytest.mark.skipif(os.name != "posix", reason="本地 POSIX 文件系统 flock")
def test_shared_cache_lock_stays_exclusive_with_read_only_access(tmp_path, monkeypatch):
    import fcntl

    path = tmp_path / "shared.gguf"
    lock = tmp_path / ".javsp-shared.gguf.lock"
    lock.touch()
    original_open = Path.open

    def read_only(file, mode="r", *args, **kwargs):
        if file == lock and mode != "rb":
            raise PermissionError("其他用户创建的锁文件仅可读")
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_only)
    with lock.open("rb") as observer:
        with cache_lock(path):
            with pytest.raises(BlockingIOError):
                fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("status,etag", [(412, None), (416, '"new"'), (200, '"new"')])
def test_range_fallback_still_rejects_a_changed_object(tmp_path, status, etag):
    spec = DownloadSpec("https://example.test/file", 5, tmp_path / "object", '"old"')
    client = MagicMock()
    responses = []
    for code, version in [(416, None), (status, etag)]:
        response = MagicMock(status_code=code, headers={"ETag": version} if version else {})
        response.__enter__.return_value = response
        responses.append(response)
    # 416 本身携带冲突版本时直接终止，其余情形在回退的 GET 中检查。
    client.get.side_effect = responses[1:] if status == 416 else responses
    with pytest.raises(ObjectChanged):
        download_file(spec, client=client, options={}, label="测试", logger=logging.getLogger(__name__))
    assert client.get.call_count == (1 if status == 416 else 2)
    assert all(call.kwargs["headers"]["If-Match"] == '"old"' for call in client.get.call_args_list)
    assert not list(tmp_path.glob("*.assembling"))
