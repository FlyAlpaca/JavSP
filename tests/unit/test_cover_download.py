from javsp.concurrency import BatchResources
from javsp.config import load_config

"""离线验证封面并发下载、高清优先和临时文件隔离。"""

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from javsp.publish import media


@pytest.fixture
def cover_config(monkeypatch):
    cfg = SimpleNamespace(network=SimpleNamespace(proxy_server=None, proxy_free={}, retry=2))
    return cfg


def save_image(path, color):
    Image.new("RGB", (12, 8), color).save(path, format="PNG")
    return {"elapsed": 1, "rate": 100}


def test_dmm_cover_falls_back_in_resolution_order(tmp_path, monkeypatch, cover_config):
    original = "https://pics.dmm.co.jp/mono/movie/adult/jur752/jur752ps.jpg"
    high, ordinary, thumbnail, _ = media.dmm_cover_candidates([original], [original])
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        if url == high:
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError(response=response)
        if url == ordinary:
            Path(path).write_bytes(b"invalid")
            return {}
        return save_image(path, "blue")

    monkeypatch.setattr(media, "download", download)
    result = media.download_cover([original], str(tmp_path / "fanart.jpg"), [original], cfg=cover_config)
    assert result[0] == thumbnail
    assert calls == [high, ordinary, thumbnail]


def test_dmm_cover_stops_at_highest_valid_image(tmp_path, monkeypatch, cover_config):
    original = "https://pics.dmm.co.jp/mono/movie/adult/ipzz732/ipzz732ps.jpg"
    high = media.dmm_cover_candidates([original], [original])[0]
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        return save_image(path, "green")

    monkeypatch.setattr(media, "download", download)
    assert media.download_cover([original], str(tmp_path / "fanart.jpg"), [original], cfg=cover_config)[0] == high
    assert calls == [high]


@pytest.mark.parametrize("highres", [True, False])
@pytest.mark.parametrize("shared_pool", [False, True])
def test_fast_cover_waits_for_slow_request_and_loser_cannot_overwrite(tmp_path, monkeypatch, cover_config, highres, shared_pool):
    resources = BatchResources(load_config()) if shared_pool else None
    slow_started = threading.Event()
    release_slow = threading.Event()
    workers = []
    paths = []
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        paths.append(path)
        workers.append(threading.current_thread())
        if url == "slow.jpg":
            slow_started.set()
            assert release_slow.wait(5)
            return save_image(path, "red")
        assert slow_started.wait(5)
        return save_image(path, "blue")

    monkeypatch.setattr(media, "download", download)
    target = tmp_path / "fanart.jpg"
    results = []
    candidates = ["slow.jpg", "fast.png"]
    caller = threading.Thread(
        target=lambda: results.append(
            media.download_cover(
                ["ordinary.jpg"] if highres else candidates,
                str(target),
                candidates if highres else None,
            cfg=cover_config, resources=resources)
        )
    )
    caller.start()
    try:
        assert slow_started.wait(5)
        # 等待胜出图片发布，调用仍须回收在途请求。
        import time

        deadline = time.monotonic() + 5
        while not (tmp_path / "fanart.png").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (tmp_path / "fanart.png").exists()
        assert caller.is_alive()
    finally:
        release_slow.set()
        caller.join(5)
        if resources:
            resources.close()
    assert not caller.is_alive()
    result = results[0]
    assert result == ("fast.png", str(tmp_path / "fanart.png"))
    assert "ordinary.jpg" not in calls
    assert len(set(paths)) == 2
    assert all(not worker.is_alive() for worker in workers)
    with Image.open(result[1]) as image:
        assert image.getpixel((0, 0)) == (0, 0, 255)
    assert not target.exists()
    assert not list(tmp_path.glob(".javsp-cover-*"))


def test_highres_failures_complete_before_ordinary_fallback(tmp_path, monkeypatch, cover_config):
    failures = set()
    calls = []
    lock = threading.Lock()

    def download(url, path, **kwargs):
        calls.append(url)
        if url.startswith("hd"):
            Path(path).write_bytes(b"invalid image")
            with lock:
                failures.add(url)
            if url == "hd404.jpg":
                response = requests.Response()
                response.status_code = 404
                raise requests.HTTPError(response=response)
            return {}
        assert failures == {"hd404.jpg", "hd-invalid.jpg"}
        return save_image(path, "green")

    monkeypatch.setattr(media, "download", download)
    target = str(tmp_path / "fanart.jpg")
    assert media.download_cover(["ordinary.jpg"], target, ["hd404.jpg", "hd-invalid.jpg"], cfg=cover_config) == (
        "ordinary.jpg",
        str(tmp_path / "fanart.png"),
    )
    assert calls.count("hd404.jpg") == 1
    assert not list(tmp_path.glob(".javsp-cover-*"))


def test_all_failed_preserves_existing_cover_and_reports_retries(tmp_path, monkeypatch, cover_config, caplog):
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        Path(path).write_bytes(b"partial download")
        raise requests.Timeout("timeout")

    monkeypatch.setattr(media, "download", download)
    target = tmp_path / "fanart.jpg"
    target.write_bytes(b"existing cover")
    result, reason = media.download_cover(["broken.jpg", "broken.jpg"], str(target), movie_id="ABC-123", cfg=cover_config)
    assert result is None
    assert "broken.jpg" in reason and "Timeout" in reason and "尝试2次" in reason
    assert calls == ["broken.jpg", "broken.jpg"]
    assert target.read_bytes() == b"existing cover"
    assert not list(tmp_path.glob(".javsp-cover-*"))
    assert not caplog.records  # 错误通过返回值交给流水线记录，下载层不重复打印。


def test_ordinary_http_error_retries(tmp_path, monkeypatch, cover_config):
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise requests.HTTPError("temporary error")
        return save_image(path, "blue")

    monkeypatch.setattr(media, "download", download)
    target = str(tmp_path / "fanart.jpg")
    assert media.download_cover(["cover.jpg"], target, cfg=cover_config) == ("cover.jpg", str(tmp_path / "fanart.png"))
    assert len(calls) == 2
    assert not list(tmp_path.glob(".javsp-cover-*"))


def test_parallel_downloads_are_limited_to_three(tmp_path, monkeypatch, cover_config):
    three_started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    workers = set()
    active = 0
    max_active = 0
    results = []

    def download(url, path, **kwargs):
        nonlocal active, max_active
        with lock:
            workers.add(threading.current_thread())
            active += 1
            max_active = max(max_active, active)
            if active == 3:
                three_started.set()
        try:
            assert release.wait(5)
            return save_image(path, "blue")
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(media, "download", download)
    target = str(tmp_path / "fanart.jpg")
    caller = threading.Thread(
        target=lambda: results.append(
            media.download_cover([f"cover-{i}.jpg" for i in range(8)], target, cfg=cover_config),
        )
    )
    caller.start()
    try:
        assert three_started.wait(5)
        assert max_active == 3
    finally:
        release.set()
        caller.join(5)
        assert not caller.is_alive()
        for worker in list(workers):
            worker.join(5)
            assert not worker.is_alive()
    assert results and results[0][0] is not None
    assert max_active == 3
    assert not list(tmp_path.glob(".javsp-cover-*"))


def test_no_cover_addresses(tmp_path, cover_config):
    assert media.download_cover([], str(tmp_path / "fanart.jpg"), cfg=cover_config) == (None, "无可用封面地址")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("highres", [True, False])
@pytest.mark.parametrize("image_format,extension", [("JPEG", ".jpg"), ("PNG", ".png"), ("WEBP", ".webp"), ("GIF", ".gif")])
@pytest.mark.parametrize("url", ["https://example.test/cover.jpg?size=large", "https://example.test/image?id=123"])
def test_cover_extension_matches_content(tmp_path, monkeypatch, cover_config, highres, image_format, extension, url):
    original = []

    def download(url, path, **kwargs):
        Image.new("RGB", (12, 8), "blue").save(path, format=image_format)
        original.append(Path(path).read_bytes())
        return {"elapsed": 1, "rate": 100}

    monkeypatch.setattr(media, "download", download)
    target = str(tmp_path / "fanart.jpg")
    result = media.download_cover([] if highres else [url], target, [url] if highres else None, cfg=cover_config)
    expected = tmp_path / ("fanart" + extension)
    assert result == (url, str(expected))
    assert expected.read_bytes() == original[0]
    with Image.open(expected) as image:
        assert image.format == image_format
    assert sorted(path.name for path in tmp_path.iterdir()) == [expected.name]


def test_interrupted_shutdown_drains_inflight_request(tmp_path, monkeypatch, cover_config):
    started, release, interrupted = threading.Event(), threading.Event(), threading.Event()
    errors, workers = [], []
    def download(url, path, **kwargs):
        workers.append(threading.current_thread())
        if url == "slow":
            started.set()
            assert release.wait(5)
        else:
            assert started.wait(5)
        return save_image(path, "blue")
    monkeypatch.setattr(media, "download", download)
    shutdown = media.ThreadPoolExecutor.shutdown
    def cancel_shutdown(executor, wait=True, *, cancel_futures=False):
        if wait and not interrupted.is_set():
            interrupted.set()
            raise KeyboardInterrupt()
        return shutdown(executor, wait=wait, cancel_futures=cancel_futures)
    monkeypatch.setattr(media.ThreadPoolExecutor, "shutdown", cancel_shutdown)
    def crawl():
        try:
            media.download_cover(["slow", "fast"], str(tmp_path / "fanart.jpg"), cfg=load_config())
        except BaseException as error:
            errors.append(error)
    caller = threading.Thread(target=crawl)
    caller.start()
    try:
        assert started.wait(5) and interrupted.wait(5)
        assert caller.is_alive()
    finally:
        release.set()
        caller.join(5)
    assert not caller.is_alive()
    assert errors and isinstance(errors[0], KeyboardInterrupt)
    assert all(not worker.is_alive() for worker in workers)
    assert not list(tmp_path.glob(".javsp-cover-*"))


@pytest.mark.parametrize("attempts,expected", [(0, 1), (1, 1), (3, 3)])
def test_cover_attempt_count_includes_first_request(tmp_path, monkeypatch, cover_config, attempts, expected):
    calls = []

    def fail(url, *args, **kwargs):
        calls.append(url)
        raise requests.Timeout("test timeout")

    cover_config.network.retry = attempts
    monkeypatch.setattr(media, "download", fail)
    url, reason = media.download_cover(["cover"], str(tmp_path / "image.jpg"), cfg=cover_config)
    assert url is None and f"尝试{expected}次" in reason and "Timeout" in reason
    assert calls == ["cover"] * expected
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("highres", [True, False])
def test_dmm_with_only_thumbnail_tries_large_candidates_if_enabled(tmp_path, monkeypatch, cover_config, highres):
    thumb = "https://pics.dmm.co.jp/digital/video/abc123/abc123ps.jpg"
    high, large, _, _ = media.dmm_cover_candidates([thumb], [])
    calls = []

    def fetch(url, path, **kwargs):
        calls.append(url)
        if url == high:
            raise requests.HTTPError("unavailable")
        return save_image(path, "red")

    monkeypatch.setattr(media, "download", fetch)
    found, _ = media.download_cover([thumb], str(tmp_path / "image.jpg"), [] if highres else None, cfg=cover_config)
    assert calls == ([high, large] if highres else [thumb])
    assert found == calls[-1]


@pytest.mark.parametrize("attempts", [0, 1, 3])
@pytest.mark.parametrize("error", [requests.Timeout, requests.HTTPError])
def test_same_full_cover_address_shares_attempts_across_groups(tmp_path, monkeypatch, cover_config, attempts, error):
    calls = []
    url = "https://example.test/only-full.jpg"

    def fail(address, *args, **kwargs):
        calls.append(address)
        raise error("unavailable")

    cover_config.network.retry = attempts
    monkeypatch.setattr(media, "download", fail)
    found, _ = media.download_cover([url], str(tmp_path / "image.jpg"), [url], cfg=cover_config)
    assert found is None
    assert calls == [url] * max(1, attempts)
    assert not list(tmp_path.iterdir())
