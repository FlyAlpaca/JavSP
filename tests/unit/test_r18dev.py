"""R18.dev 本地转储、更新与查询的离线验证。"""

import gzip
import hashlib
import os
import re
import sqlite3
import threading
import xml.etree.ElementTree as ET
import zlib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from javsp.config import Cfg, load_config
from javsp.crawl import r18dev
from javsp.crawl.dispatcher import CrawlerExecutor
from javsp.crawl.r18dev import TABLES, lookup, prepare_database
from javsp.datatype import Movie
from javsp.metadata.actors import ActorMapping
from javsp.metadata.summarizer import MetadataMerger
from javsp.publish.nfo import write_nfo
from javsp.publish.planner import OutputPlanner
from javsp.runtime import RuntimeContext
from javsp.scan.file import Scanner

SCHEMA = {
    "derived_video": [
        "content_id",
        "dvd_id",
        "title_ja",
        "title_en",
        "comment_ja",
        "comment_en",
        "runtime_mins",
        "release_date",
        "sample_url",
        "maker_id",
        "label_id",
        "series_id",
        "jacket_full_url",
        "jacket_thumb_url",
        "gallery_full_first",
        "gallery_full_last",
    ],
    "derived_actress": ["id", "name_kanji", "name_romaji", "image_url"],
    "derived_video_actress": ["content_id", "actress_id", "ordinality"],
    "derived_category": ["id", "name_ja", "name_en"],
    "derived_video_category": ["content_id", "category_id"],
    "derived_director": ["id", "name_kanji", "name_romaji"],
    "derived_video_director": ["content_id", "director_id"],
    "derived_maker": ["id", "name_ja", "name_en"],
    "derived_label": ["id", "name_ja", "name_en"],
    "derived_series": ["id", "name_ja", "name_en"],
}


def test_relative_actress_image_uses_actjpgs_directory():
    assert r18dev._actress_url("satuki_mei3.jpg") == "https://pics.dmm.co.jp/mono/actjpgs/satuki_mei3.jpg"
    assert r18dev._actress_url("null") is None
    assert r18dev._actress_url("https://example.test/actor.jpg") == "https://example.test/actor.jpg"


def dump(title="本地标题", *, duplicate=False, broken=False, blank_preview=False, videos=()):
    rows = {table: [] for table in TABLES}
    video = [
        "abc00123",
        "ABC-123",
        title,
        r"\N",
        "本地简介",
        r"\N",
        "90",
        "2026-01-01",
        r"\N" if blank_preview else "https://example.test/preview.mp4",
        "1",
        "1",
        "1",
        "digital/video/abc/abcpl",
        r"\N",
        "digital/video/abc/abcjp-1",
        "digital/video/abc/abcjp-2",
    ]
    rows["derived_video"].append(video)
    if duplicate:
        rows["derived_video"].append(["abc00124", *video[1:]])
    rows["derived_video"].extend([cid, dvdid if dvdid is not None else r"\N", name, *video[3:]] for cid, dvdid, name in videos)
    rows["derived_actress"].append(["1", "女優", r"\N", "https://example.test/actor.jpg"])
    rows["derived_video_actress"].append(["abc00123", "1", "1"])
    rows["derived_category"].append(["1", "分類", r"\N"])
    rows["derived_video_category"].append(["abc00123", "1"])
    rows["derived_director"].append(["1", "監督", r"\N"])
    rows["derived_video_director"].append(["abc00123", "1"])
    for table in ("derived_maker", "derived_label", "derived_series"):
        rows[table].append(["1", "名称", r"\N"])
    lines = []
    for table, columns in SCHEMA.items():
        lines.append(f"COPY public.{table} ({', '.join(columns)}) FROM stdin;\n")
        lines.extend("\t".join(row) + "\n" for row in rows[table])
        lines.append("\\.\n")
    if broken:
        lines.pop()
    return gzip.compress("".join(lines).encode())


_server_state = None


@pytest.fixture(autouse=True)
def wasabi_server(monkeypatch):
    global _server_state
    state = SimpleNamespace(
        objects={},
        requests=[],
        page_size=1000,
        list_error=False,
        ignore_range=False,
        probe_ignored=False,
        bad_range=False,
        fail_once=False,
        change_after_probe=False,
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/":
                if state.list_error:
                    self.send_error(503)
                    return
                params = parse_qs(parsed.query)
                keys = sorted(key for key in state.objects if key.startswith(params.get("prefix", [""])[0]))
                token = params.get("continuation-token", [None])[0]
                if token:
                    keys = [key for key in keys if key > token]
                page = keys[: state.page_size]
                ns = "http://s3.amazonaws.com/doc/2006-03-01/"
                root = ET.Element(f"{{{ns}}}ListBucketResult")
                ET.SubElement(root, f"{{{ns}}}IsTruncated").text = "true" if len(keys) > len(page) else "false"
                if len(keys) > len(page):
                    ET.SubElement(root, f"{{{ns}}}NextContinuationToken").text = page[-1]
                for key in page:
                    body = state.objects[key]
                    entry = ET.SubElement(root, f"{{{ns}}}Contents")
                    ET.SubElement(entry, f"{{{ns}}}Key").text = key
                    ET.SubElement(entry, f"{{{ns}}}Size").text = str(len(body))
                    ET.SubElement(entry, f"{{{ns}}}ETag").text = '"' + hashlib.sha256(body).hexdigest() + '"'
                payload = ET.tostring(root)
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            key = parsed.path.lstrip("/")
            if key not in state.objects:
                self.send_error(404)
                return
            body = state.objects[key]
            etag = '"' + hashlib.sha256(body).hexdigest() + '"'
            requested = self.headers.get("Range")
            state.requests.append((key, requested, self.headers.get("If-Match")))
            if self.headers.get("If-Match") != etag:
                self.send_response(412)
                self.end_headers()
                return
            if requested and getattr(state, "reject_range", False):
                self.send_error(416)
                return
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", requested or "")
            if match and not state.ignore_range and not (state.probe_ignored and requested == "bytes=0-0"):
                start, end = map(int, match.groups())
                payload = body[start : end + 1]
                self.send_response(206)
                range_start = 0 if state.bad_range and requested != "bytes=0-0" else start
                self.send_header("Content-Range", f"bytes {range_start}-{end}/{len(body)}")
            else:
                payload = body
                self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("ETag", etag)
            self.end_headers()
            if state.change_after_probe and requested == "bytes=0-0":
                state.change_after_probe = False
                state.objects[key] = body + b"changed"
            if state.fail_once and requested != "bytes=0-0":
                state.fail_once = False
                self.wfile.write(payload[: max(1, len(payload) // 2)])
                self.wfile.flush()
                self.close_connection = True
            else:
                self.wfile.write(payload)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    state.base = f"http://127.0.0.1:{server.server_port}/"
    monkeypatch.setattr(r18dev, "BUCKET_URL", state.base)
    _server_state = state
    yield state
    _server_state = None
    server.shutdown()
    thread.join()
    server.server_close()


class Session(requests.Session):
    def __init__(self, source_url, body):
        super().__init__()
        self.url = source_url
        self.calls = 0
        _server_state.objects = {urlparse(source_url).path.lstrip("/"): body}

    def get(self, *args, **kwargs):
        self.calls += 1
        return super().get(*args, **kwargs)


def test_database_download_progress(tmp_path, caplog):
    caplog.set_level("INFO", logger="javsp.crawl.r18dev")
    body = dump()
    prepare_database(tmp_path / "r18dev.sqlite", session=Session(url("2026-10-06"), body))
    assert "下载 R18.dev 数据库: 100%" in caplog.text


def url(date):
    return f"{_server_state.base}dumps/r18dotdev_dump_{date}.sql.gz"


def expire_database(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE dump_meta SET imported_at = ?",
            ((datetime.now(UTC) - timedelta(days=32)).isoformat(),),
        )


@pytest.mark.parametrize("interval,start,due", [
    ("weekly", "2026-12-28", "2027-01-04"),
    ("monthly", "2024-01-31", "2024-02-29"),
    ("quarterly", "2026-11-30", "2027-02-28"),
    ("yearly", "2024-02-29", "2025-02-28"),
])
def test_calendar_update_interval(interval, start, due):
    imported_at = datetime.fromisoformat(start + "T13:15:00+00:00")
    assert r18dev._next_update(imported_at, interval) == datetime.fromisoformat(due + "T13:15:00+00:00")


def test_recent_database_skips_remote_check(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump("旧版")))
    newer = Session(url("2026-10-13"), dump("新版"))
    assert prepare_database(path, session=newer) == path
    assert newer.calls == 0
    assert lookup(path, Movie("ABC-123")).title == "旧版"

    expire_database(path)
    assert prepare_database(path, session=newer) == path
    assert newer.calls > 0
    assert lookup(path, Movie("ABC-123")).title == "新版"


def test_existing_database_uses_file_time_for_first_monthly_check(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump("旧版")))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE dump_meta DROP COLUMN imported_at")
    newer = Session(url("2026-10-13"), dump("新版"))
    assert prepare_database(path, session=newer) == path
    assert newer.calls == 0
    old_time = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    os.utime(path, (old_time, old_time))
    assert prepare_database(path, session=newer) == path
    assert newer.calls == 0
    assert prepare_database(path, session=newer, update_interval="weekly") == path
    assert newer.calls > 0
    assert lookup(path, Movie("ABC-123")).title == "新版"


def test_download_update_and_keep_old_on_failure(tmp_path):
    path = tmp_path / "config/r18dev.sqlite"
    first = Session(url("2026-10-06"), dump())
    assert prepare_database(path, session=first) == path
    assert lookup(path, Movie("abc123")).title == "本地标题"
    assert lookup(path, Movie(cid="abc00123")).title == "本地标题"
    assert lookup(path, Movie("ABC-123")).actress_pics["女優"] == "https://example.test/actor.jpg"
    expire_database(path)
    assert prepare_database(path, session=Session(first.url, b"invalid")) == path
    assert lookup(path, Movie("ABC-123")).title == "本地标题"
    second = Session(url("2026-10-13"), dump("更新标题"))
    assert prepare_database(path, session=second) == path
    assert lookup(path, Movie("ABC-123")).title == "更新标题"
    expire_database(path)
    assert prepare_database(path, session=Session(url("2026-10-20"), dump(broken=True))) == path
    assert lookup(path, Movie("ABC-123")).title == "更新标题"
    assert not path.with_name(path.name + ".tmp").exists()


def test_bad_deflate_clears_broken_parts_and_preserves_old_database(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    previous_tmp = tmp_path / "r18dev.sqlite.tmp"
    previous_tmp.write_bytes(b"another import")
    damaged = bytearray(dump())
    damaged[10] = 7  # 保留 gzip 文件头，令第一个 DEFLATE 块类型无效。
    with pytest.raises(RuntimeError, match="数据库不可用") as failed:
        prepare_database(path, session=Session(url("2026-10-13"), damaged))
    assert isinstance(failed.value.__cause__, zlib.error)
    assert not path.exists()
    assert not list(tmp_path.glob("*.part*"))

    prepare_database(path, session=Session(url("2026-10-06"), dump("原内容")))
    expire_database(path)
    before = path.read_bytes()
    assert prepare_database(path, session=Session(url("2026-10-13"), damaged)) == path
    assert path.read_bytes() == before
    assert lookup(path, Movie("ABC-123")).title == "原内容"
    assert not list(tmp_path.glob("*.part*"))
    assert not list(tmp_path.glob("*.assembling"))
    assert not list(tmp_path.glob(".javsp-*.tmp"))
    assert previous_tmp.read_bytes() == b"another import"


def test_database_lock_failure_reuses_only_valid_cache(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    (tmp_path / ".javsp-r18dev.sqlite.lock").mkdir()
    remote = Session(url("2026-10-13"), dump("新版"))
    with pytest.raises(RuntimeError, match="无法锁定缓存"):
        prepare_database(path, session=remote)

    published = tmp_path / "previous.sqlite"
    prepare_database(published, session=Session(url("2026-10-06"), dump("旧版")))
    expire_database(published)
    published.replace(path)
    assert prepare_database(path, session=remote) == path
    assert lookup(path, Movie("ABC-123")).title == "旧版"
    assert not remote.calls


def test_dvd_id_falls_back_to_unpadded_then_padded_cid(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO derived_video (content_id, dvd_id, title_ja) VALUES (?, ?, ?)",
            [
                ("ipzz798", None, "未补零版"),
                ("ipzz00798", None, "补零版"),
                ("snos00355", None, "只有补零版"),
                ("guard123", "OTHER-123", "其他番号"),
            ],
        )

    ipzz = lookup(path, Movie("IPZZ-798"))
    assert ipzz.cid == "ipzz798" and ipzz.dvdid == "IPZZ-798" and ipzz.title == "未补零版"
    snos = lookup(path, Movie("SNOS-355"))
    assert snos.cid == "snos00355" and snos.dvdid == "SNOS-355" and snos.title == "只有补零版"
    assert lookup(path, Movie("GUARD-123")) is None

    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO derived_video (content_id, dvd_id, title_ja) VALUES (?, ?, ?)",
            ("ipzz-other", "IPZZ-798", "番号匹配版"),
        )
    assert lookup(path, Movie("IPZZ-798")).title == "番号匹配版"


@pytest.mark.parametrize("avid", ["URE-13", "URE-013", "ure00013", "URE-0013", "URE_013"])
def test_dvd_padding_variants_resolve_authoritative_id(tmp_path, avid):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO derived_video (content_id, dvd_id, title_ja) VALUES (?, ?, ?)",
            ("ure00013", "URE-013", "三位番号"),
        )
    info = lookup(path, Movie(avid))
    assert info.dvdid == "URE-013"
    assert info.cid == "ure00013"


@pytest.mark.parametrize("reverse", [False, True])
def test_dvd_multiple_matches_select_smallest_cid_and_preserve_exact_priority(tmp_path, reverse):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    records = [
        ("other1", "URE-013", "三位版"),
        ("z-variant", "URE-0013", "四位版"),
        ("a-variant", "URE-0013", "最小CID版"),
        ("ure13", None, "CID版"),
    ]
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO derived_video (content_id, dvd_id, title_ja) VALUES (?, ?, ?)",
            list(reversed(records)) if reverse else records,
        )
    assert lookup(path, Movie("URE-13")).cid == "a-variant"
    assert lookup(path, Movie("URE-013")).title == "三位版"
    assert lookup(path, Movie("URE-0013")).title == "最小CID版"


def test_cid_padding_fallback_preserves_priority_and_rejects_conflicts(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO derived_video (content_id, dvd_id, title_ja) VALUES (?, ?, ?)",
            [
                ("ure013", None, "三位CID"),
                ("test0013", None, "四位CID"),
                ("guard013", "OTHER-013", "冲突"),
                ("prefer013", None, "三位CID"),
                ("prefer00013", None, "五位CID"),
            ],
        )
    assert lookup(path, Movie("URE-13")).cid == "ure013"
    assert lookup(path, Movie("TEST-13")).cid == "test0013"
    assert lookup(path, Movie("GUARD-13")) is None
    assert lookup(path, Movie("PREFER-013")).cid == "prefer00013"
    # 指定 CID 具有独立身份，不能因其数字相同而匹配另一个 CID。
    assert lookup(path, Movie(cid="ure00013")) is None
    assert lookup(path, Movie(cid="ure013")).cid == "ure013"


def test_special_ids_do_not_use_generic_padding_fallback(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO derived_video (content_id, dvd_id, title_ja) VALUES (?, ?, ?)",
            ("heyzo00001", None, "不能猜测"),
        )
    assert lookup(path, Movie("HEYZO-0001")) is None


@pytest.mark.parametrize("reverse", [False, True])
def test_exact_dvd_duplicate_selection_is_independent_of_dump_order(tmp_path, reverse):
    videos = [("ipx00658", "IPX-658", "无厂商前缀"), ("118ipx00658", "IPX-658", "字典序最小CID")]
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump(videos=videos[::-1] if reverse else videos)))
    assert lookup(path, Movie("IPX-658")).cid == "118ipx00658"
    assert lookup(path, Movie("IPX-658")).title == "字典序最小CID"
    assert lookup(path, Movie(cid="ipx00658")).title == "无厂商前缀"


def test_disc_markers_keep_exact_cid_when_dvd_has_multiple_versions(tmp_path):
    videos = [("118ipx00658", "IPX-658", "默认版本"), ("ipx00658r", "IPX-658", "指定版本")]
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump(videos=videos)))
    for part in ("CD01", "CD02"):
        (tmp_path / f"ipx00658r-{part}.mp4").write_bytes(b"video")
    cfg = load_config([])
    cfg = cfg.model_copy(update={"scanner": cfg.scanner.model_copy(update={"minimum_size": 0})})
    (movie,) = Scanner(cfg).scan(tmp_path).movies
    assert movie.cid == "ipx00658r" and len(movie.files) == 2
    assert lookup(path, movie).title == "指定版本"
    assert lookup(path, Movie("IPX-658")).title == "默认版本"


def test_actor_order_uses_numeric_ordinality_and_stable_ties(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    rows = [("10", "10"), ("11", None), ("4", "2"), ("3", "02"), ("12", "unknown")]
    with closing(sqlite3.connect(path)) as db, db:
        for actor, position in rows:
            db.execute("INSERT INTO derived_actress (id, name_kanji) VALUES (?, ?)", (actor, f"演员{actor}"))
            db.execute("INSERT INTO derived_video_actress VALUES ('abc00123', ?, ?)", (actor, position))
    assert lookup(path, Movie("ABC-123")).actress == ["女優", "演员4", "演员3", "演员10", "演员11", "演员12"]


def test_imported_prefixes_enable_indexed_batch_cid_lookup(tmp_path, monkeypatch):
    videos = [
        ("1start00538", None, "SOD"),
        ("1start538", None, "SOD三位CID"),
        ("118ipx00658", None, "IPX"),
        ("h_086fsdss00615", None, "FSDSS"),
        ("h_086fsdss00615r", None, "不同版本"),
        ("1guard00123", "OTHER-123", "冲突"),
    ]
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump(videos=videos)))
    with closing(sqlite3.connect(path)) as db, db:
        prefixes = db.execute("SELECT series, prefix FROM video_cid_prefix ORDER BY series, prefix").fetchall()
        assert prefixes == [("fsdss", "h_086"), ("guard", "1"), ("ipx", "118"), ("start", "1")]
    statements = []
    connect = r18dev._connect

    def traced_connect(filename):
        connection = connect(filename)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(r18dev, "_connect", traced_connect)
    before = path.read_bytes()
    assert lookup(path, Movie("START-538")).cid == "1start00538"
    candidate_queries = [sql for sql in statements if sql.startswith("WITH candidates")]
    assert len(candidate_queries) == 1
    with closing(sqlite3.connect(path)) as db, db:
        plan = db.execute("EXPLAIN QUERY PLAN " + candidate_queries[0]).fetchall()
        assert any("USING INDEX video_cid" in row[3] for row in plan)
        assert not any("SCAN v" in row[3] for row in plan)
    assert lookup(path, Movie("IPX-658")).cid == "118ipx00658"
    assert lookup(path, Movie("FSDSS-615")).cid == "h_086fsdss00615"
    assert lookup(path, Movie("GUARD-123")) is None
    assert lookup(path, Movie(cid="1start538")).title == "SOD三位CID"
    assert lookup(path, Movie(cid="1start000538")) is None
    assert path.read_bytes() == before


def test_legacy_prefix_table_is_built_once_without_download(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    source_url = url("2026-10-06")
    prepare_database(path, session=Session(source_url, dump(videos=[("1start00538", None, "SOD")])))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE video_cid_prefix")
    assert lookup(path, Movie("ABC-123")).title == "本地标题"
    assert lookup(path, Movie("START-538")) is None
    session = Session(source_url, b"not a dump")
    assert prepare_database(path, session=session) == path
    assert session.calls == 0
    assert lookup(path, Movie("START-538")).cid == "1start00538"
    # 已有表不在每次启动扫描影片表重建。
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO video_cid_prefix VALUES ('marker', '1')")
    prepare_database(path, session=session)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT 1 FROM video_cid_prefix WHERE series = 'marker'").fetchone()


def test_failed_prefix_migration_rolls_back_and_preserves_old_lookup(tmp_path, monkeypatch):
    path = tmp_path / "r18dev.sqlite"
    source_url = url("2026-10-06")
    prepare_database(path, session=Session(source_url, dump()))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE video_cid_prefix")
    build = r18dev._build_cid_prefixes

    def fail(db):
        build(db)
        raise sqlite3.OperationalError("injected migration failure")

    monkeypatch.setattr(r18dev, "_build_cid_prefixes", fail)
    assert prepare_database(path, session=Session(source_url, b"not a dump")) == path
    assert lookup(path, Movie("ABC-123")).cid == "abc00123"
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'video_cid_prefix'").fetchone() is None


def test_list_pagination_and_newest_valid_date(tmp_path, wasabi_server):
    path = tmp_path / "r18dev.sqlite"
    session = Session(url("2026-10-06"), dump("最新标题"))
    wasabi_server.objects[urlparse(url("2026-09-29")).path.lstrip("/")] = dump("旧标题")
    wasabi_server.objects["dumps/r18dotdev_dump_2026-99-99.sql.gz"] = dump("无效日期")
    wasabi_server.objects["dumps/r18dotdev_dump_2026-10-20.sql.gz"] = b""
    wasabi_server.page_size = 1
    assert prepare_database(path, session=session) == path
    assert lookup(path, Movie("ABC-123")).title == "最新标题"
    assert session.calls >= 3


def test_same_date_etag_change_and_no_downgrade(tmp_path, wasabi_server):
    path = tmp_path / "r18dev.sqlite"
    source_url = url("2026-10-06")
    first = Session(source_url, dump("初版"))
    prepare_database(path, session=first)
    expire_database(path)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT dump_date, etag, size FROM dump_meta").fetchone()[0] == "2026-10-06"
    unchanged = Session(source_url, dump("初版"))
    before = len(wasabi_server.requests)
    prepare_database(path, session=unchanged)
    assert len(wasabi_server.requests) == before
    assert unchanged.calls == 1
    changed = Session(source_url, dump("修订版"))
    prepare_database(path, session=changed)
    assert lookup(path, Movie("ABC-123")).title == "修订版"
    expire_database(path)
    older = Session(url("2026-09-29"), dump("旧日期"))
    prepare_database(path, session=older)
    assert older.calls == 1
    assert lookup(path, Movie("ABC-123")).title == "修订版"


def test_legacy_database_reimports_same_date_once(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    source_url = url("2026-10-06")
    prepare_database(path, session=Session(source_url, dump("旧版")))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE dump_meta RENAME TO old_dump_meta")
        db.execute("CREATE TABLE dump_meta (source_url TEXT NOT NULL)")
        db.execute("INSERT INTO dump_meta SELECT source_url FROM old_dump_meta")
        db.execute("DROP TABLE old_dump_meta")
    upgraded = Session(source_url, dump("同日新内容"))
    prepare_database(path, session=upgraded)
    assert upgraded.calls > 1
    assert lookup(path, Movie("ABC-123")).title == "同日新内容"
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT dump_date, etag, size FROM dump_meta").fetchone()[0] == "2026-10-06"


def test_database_resumes_partial_segment(tmp_path, wasabi_server, monkeypatch):
    path = tmp_path / "r18dev.sqlite"
    session = Session(url("2026-10-06"), dump())
    monkeypatch.setattr("javsp.download.CHUNK_SIZE", 16)
    monkeypatch.setattr("javsp.download.PART_SIZE", 256)
    wasabi_server.fail_once = True
    with pytest.raises(RuntimeError, match="数据库不可用"):
        prepare_database(path, session=session)
    assert any(part.stat().st_size for part in tmp_path.glob("*.part*"))
    before = len(wasabi_server.requests)
    prepare_database(path, session=session)
    starts = set(range(0, len(dump()), 256))
    assert any(
        request and request != "bytes=0-0" and int(request[6:].split("-")[0]) not in starts
        for _, request, _ in wasabi_server.requests[before:]
    )
    assert not list(tmp_path.glob("*.part*"))


def test_database_single_connection_resume(tmp_path, wasabi_server, monkeypatch):
    path = tmp_path / "r18dev.sqlite"
    session = Session(url("2026-10-06"), dump())
    monkeypatch.setattr("javsp.download.CHUNK_SIZE", 16)
    wasabi_server.probe_ignored = True
    wasabi_server.fail_once = True
    with pytest.raises(RuntimeError, match="数据库不可用"):
        prepare_database(path, session=session)
    before = len(wasabi_server.requests)
    prepare_database(path, session=session)
    assert any(request and request != "bytes=0-0" for _, request, _ in wasabi_server.requests[before:])
    assert not list(tmp_path.glob("*.part*"))


@pytest.mark.parametrize("mode", ["ignore_range", "bad_range", "reject_range"])
def test_database_range_fallback(tmp_path, wasabi_server, mode, monkeypatch):
    monkeypatch.setattr("javsp.download.PART_SIZE", 256)
    session = Session(url("2026-10-06"), dump())
    setattr(wasabi_server, mode, True)
    path = tmp_path / "r18dev.sqlite"
    assert prepare_database(path, session=session) == path
    assert any(request is None for _, request, _ in wasabi_server.requests)


def test_object_changes_during_download_preserves_old(tmp_path, wasabi_server):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump("旧版")))
    session = Session(url("2026-10-13"), dump("新版"))
    wasabi_server.change_after_probe = True
    expire_database(path)
    assert prepare_database(path, session=session) == path
    assert lookup(path, Movie("ABC-123")).title == "旧版"
    assert not list(tmp_path.glob("*.part*"))


def test_listing_failure_preserves_old(tmp_path, wasabi_server):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    session = Session(url("2026-10-13"), dump("新版"))
    wasabi_server.list_error = True
    expire_database(path)
    assert prepare_database(path, session=session) == path
    assert lookup(path, Movie("ABC-123")).title == "本地标题"


def test_existing_database_gets_indexed_entity_lookups(tmp_path):
    path = tmp_path / "config/r18dev.sqlite"
    source_url = url("2026-10-06")
    prepare_database(path, session=Session(source_url, dump()))
    with closing(sqlite3.connect(path)) as db, db:
        for table in (
            "derived_actress",
            "derived_category",
            "derived_director",
            "derived_maker",
            "derived_label",
            "derived_series",
        ):
            db.execute(f"DROP INDEX {table}_id")
        plan = db.execute("EXPLAIN QUERY PLAN SELECT name_ja FROM derived_maker WHERE id = ?", ("1",)).fetchall()
        assert any("SCAN derived_maker" in row[3] for row in plan)

    prepare_database(path, session=Session(source_url, b"not a dump"))
    with closing(sqlite3.connect(path)) as db, db:
        plan = db.execute("EXPLAIN QUERY PLAN SELECT name_ja FROM derived_maker WHERE id = ?", ("1",)).fetchall()
        assert any("USING INDEX derived_maker_id" in row[3] for row in plan)
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT e.name_kanji FROM derived_video_actress AS r "
            "JOIN derived_actress AS e ON e.id = r.actress_id WHERE r.content_id = ?",
            ("abc00123",),
        ).fetchall()
        assert any("USING INDEX derived_actress_id" in row[3] for row in plan)
    assert lookup(path, Movie("ABC-123")).actress == ["女優"]


def test_first_download_failure_and_multiple_dvd_matches(tmp_path):
    path = tmp_path / "config/r18dev.sqlite"
    bad = Session(url("2026-10-06"), b"bad gzip")
    with pytest.raises(RuntimeError, match="数据库不可用"):
        prepare_database(path, session=bad)
    prepare_database(path, session=Session(url("2026-10-06"), dump(duplicate=True)))
    assert lookup(path, Movie("ABC-123")).cid == "abc00123"
    assert lookup(path, Movie(cid="abc00123")) is not None


def test_local_gap_and_source_tracking_without_network(tmp_path, monkeypatch):
    path = tmp_path / "config/r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump(blank_preview=True)))
    cfg = load_config([])
    runtime = RuntimeContext.create(cfg)
    runtime.database_path = path
    monkeypatch.setattr(requests.sessions.Session, "request", lambda *a, **kw: pytest.fail("本地查询不应联网"))
    movie = Movie("ABC-123")
    result = CrawlerExecutor(cfg, runtime=runtime).crawl(movie)
    merged = MetadataMerger(cfg, aliases=ActorMapping()).merge(movie, result)
    assert list(result.data) == ["r18dev"]
    assert merged.title == "本地标题" and merged.genre == ["分類"]
    assert merged.preview_video is None and merged.score is None
    assert merged.field_sources["cover"] == merged.field_sources["genre"] == "r18dev"
    assert movie.info is None


def test_local_hit_and_miss_never_request_network(tmp_path, monkeypatch):
    path = tmp_path / "config/r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump()))
    cfg = load_config([])
    runtime = RuntimeContext.create(cfg)
    runtime.database_path = path
    monkeypatch.setattr(requests.sessions.Session, "request", lambda *a, **kw: pytest.fail("本地查询不应联网"))
    executor = CrawlerExecutor(cfg, runtime=runtime)
    assert list(executor.crawl(Movie("ABC-123")).data) == ["r18dev"]
    result = executor.crawl(Movie("ABC-999"))
    with pytest.raises(ValueError, match="未获取到影片数据.*ABC-999") as error:
        result.require_data()
    assert "r18dev: 本地数据库未找到匹配的影片记录" in str(error.value)


def test_fixed_database_path_survives_working_directory_change(tmp_path, monkeypatch):
    runtime = RuntimeContext.create(load_config())
    expected = runtime.database_cache_path
    assert expected.name == "r18dev.sqlite" and expected.parent.name == "config"
    assert expected.is_absolute()
    other = tmp_path / "media"
    other.mkdir()
    monkeypatch.chdir(other)
    assert runtime.database_cache_path == expected
    assert "path" not in type(runtime.cfg.r18dev).model_fields


def test_old_source_switches_cannot_disable_database(caplog):
    data = load_config([]).model_dump()
    data["r18dev"]["enabled"] = False
    data["crawler"] = {"online_enabled": True}
    cfg = Cfg.model_validate(data)
    assert not hasattr(cfg.r18dev, "enabled") and not hasattr(cfg, "crawler")
    assert "r18dev.enabled" in caplog.text and "crawler" in caplog.text


def test_query_error_and_missing_runtime_are_failures(tmp_path):
    cfg = load_config([])
    result = CrawlerExecutor(cfg).crawl(Movie("ABC-123"))
    assert not result.data and "未初始化" in result.failures[0][1]
    broken = tmp_path / "broken.sqlite"
    broken.write_bytes(b"not sqlite")
    runtime = RuntimeContext.create(cfg)
    runtime.database_path = broken
    result = CrawlerExecutor(cfg, runtime=runtime).crawl(Movie("ABC-123"))
    assert not result.data and result.failures[0][0] == "r18dev"
    with pytest.raises(ValueError):
        result.require_data()


@pytest.mark.parametrize("table,column", [
    ("derived_video", "title_ja"),
    ("derived_video_actress", "ordinality"),
    ("derived_maker", "name_en"),
    ("video_cid_prefix", "prefix"),
])
def test_missing_lookup_column_disables_cache_until_repaired(tmp_path, wasabi_server, table, column):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump("旧版")))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO missing")
    before = path.read_bytes()
    remote = Session(url("2026-10-13"), dump("修复版"))
    wasabi_server.list_error = True
    with pytest.raises(RuntimeError, match="数据库不可用"):
        prepare_database(path, session=remote)
    assert path.read_bytes() == before
    wasabi_server.list_error = False
    assert prepare_database(path, session=remote) == path
    assert lookup(path, Movie("ABC-123")).title == "修复版"


def test_lock_failure_rejects_cached_database_with_missing_lookup_column(tmp_path):
    path = tmp_path / "r18dev.sqlite"
    (tmp_path / ".javsp-r18dev.sqlite.lock").mkdir()
    source = tmp_path / "previous.sqlite"
    prepare_database(source, session=Session(url("2026-10-06"), dump()))
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("ALTER TABLE derived_video DROP COLUMN title_ja")
    source.replace(path)
    remote = Session(url("2026-10-13"), dump())
    with pytest.raises(RuntimeError, match="无法锁定缓存"):
        prepare_database(path, session=remote)
    assert not remote.calls


@pytest.mark.parametrize("case", ["published", "fallback", "initial_failure"])
def test_database_cleanup_errors_do_not_replace_update_outcome(tmp_path, monkeypatch, caplog, case):
    path = tmp_path / "r18dev.sqlite"
    if case == "fallback":
        prepare_database(path, session=Session(url("2026-10-06"), dump("旧版")))
        expire_database(path)
    original_unlink = Path.unlink

    def deny_unlink(file, *args, **kwargs):
        if file.suffix in (".assembling", ".tmp"):
            raise PermissionError(f"无法移除 {file.suffix}")
        return original_unlink(file, *args, **kwargs)

    def deny_parts(_spec):
        raise PermissionError("无法清理分片")

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    monkeypatch.setattr(r18dev, "clear_parts", deny_parts)
    remote = Session(url("2026-10-13"), dump("新版") if case == "published" else b"bad gzip")
    if case == "initial_failure":
        with pytest.raises(RuntimeError, match="数据库不可用") as failure:
            prepare_database(path, session=remote)
        assert isinstance(failure.value.__cause__, gzip.BadGzipFile)
        assert not path.exists()
    else:
        assert prepare_database(path, session=remote) == path
        assert lookup(path, Movie("ABC-123")).title == ("新版" if case == "published" else "旧版")
    assert caplog.text.count("无法清理分片") == 1
    assert "无法移除 .assembling" in caplog.text
    if case == "published":
        assert "数据库更新失败" not in caplog.text
    else:
        assert "无法移除 .tmp" in caplog.text and "数据库更新失败" in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位")
def test_database_publication_keeps_existing_mode_and_respects_sqlite_defaults(tmp_path):
    reference = tmp_path / "reference.sqlite"
    sqlite3.connect(reference).close()
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump("初版")))
    assert path.stat().st_mode & 0o777 == reference.stat().st_mode & 0o777
    path.chmod(0o640)
    expire_database(path)
    prepare_database(path, session=Session(url("2026-10-13"), dump("新版")))
    assert lookup(path, Movie("ABC-123")).title == "新版"
    assert path.stat().st_mode & 0o777 == 0o640
    assert not list(tmp_path.glob(".javsp-*.tmp"))


@pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位")
def test_database_mode_failure_prevents_replacement(tmp_path, monkeypatch, caplog):
    path = tmp_path / "r18dev.sqlite"
    prepare_database(path, session=Session(url("2026-10-06"), dump("旧版")))
    path.chmod(0o640)
    expire_database(path)
    before = path.read_bytes()

    def refuse(*args, **kwargs):
        raise PermissionError("无法继承数据库权限")

    monkeypatch.setattr(Path, "chmod", refuse)
    assert prepare_database(path, session=Session(url("2026-10-13"), dump("新版"))) == path
    assert path.read_bytes() == before
    assert "无法继承数据库权限" in caplog.text
    assert not list(tmp_path.glob(".javsp-*.tmp"))


@pytest.mark.parametrize("dvd, respect", [(None, True), ("ABC-123", False), ("ABC-123", True)])
def test_cid_discs_keep_identity_through_lookup_planning_and_nfo(tmp_path, dvd, respect):
    cid = "123_0456"
    db = tmp_path / "lookup.sqlite"
    prepare_database(db, session=Session(url("2026-10-06"), dump(videos=[(cid, dvd, "指定标题")])))
    for part in ("CD01", "CD02"):
        (tmp_path / f"{cid}-{part}.mp4").write_bytes(b"video")
    cfg = load_config([])
    cfg = cfg.model_copy(update={
        "scanner": cfg.scanner.model_copy(update={"minimum_size": 0}),
        "r18dev": cfg.r18dev.model_copy(update={"respect_source_id": respect}),
    })
    (movie,) = Scanner(cfg).scan(tmp_path).movies
    runtime = RuntimeContext.create(cfg, base_dir=tmp_path)
    runtime.database_path = db
    result = CrawlerExecutor(cfg, runtime=runtime).crawl(movie)
    info = MetadataMerger(cfg, aliases=ActorMapping()).merge(movie, result)
    plan = OutputPlanner(cfg, root=tmp_path).plan(movie, info)
    assert [Path(op.target).name for op in plan.operations] == [f"{cid}-CD1.mp4", f"{cid}-CD2.mp4"]
    nfo = tmp_path / "test.nfo"
    write_nfo(plan.movie.info, nfo, cfg)
    ids = {element.get("type"): element.text for element in ET.parse(nfo).findall("uniqueid")}
    assert ids.get("cid") == cid and ids.get("num") == dvd
