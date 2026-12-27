"""R18.dev 转储的原子导入与本地只读查询。"""

import gzip
import hashlib
import io
import logging
import os
import re
import sqlite3
import stat
import tempfile
import xml.etree.ElementTree as ET
import zlib
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote, urlparse

import pendulum
import requests

from javsp.cache_lock import CacheLockError, cache_lock
from javsp.datatype import MovieInfo
from javsp.download import DownloadError, DownloadSpec, clear_parts, download_file
from javsp.scan.avid import cid_candidates, dvd_id_candidates

logger = logging.getLogger(__name__)
BUCKET_URL = "https://r18dotdev.s3.eu-west-1.wasabisys.com/"
_DUMP_PREFIX = "dumps/r18dotdev_dump_"
_DUMP_NAME = re.compile(r"dumps/r18dotdev_dump_(\d{4}-\d{2}-\d{2})\.sql\.gz")
_XML_NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
SOURCE = "r18dev"
_REQUIRED_COLUMNS = {
    "derived_video": {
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
    },
    "derived_actress": {"id", "name_kanji", "name_romaji", "image_url"},
    "derived_video_actress": {"content_id", "actress_id", "ordinality"},
    "derived_category": {"id", "name_ja", "name_en"},
    "derived_video_category": {"content_id", "category_id"},
    "derived_director": {"id", "name_kanji", "name_romaji"},
    "derived_video_director": {"content_id", "director_id"},
    "derived_maker": {"id", "name_ja", "name_en"},
    "derived_label": {"id", "name_ja", "name_en"},
    "derived_series": {"id", "name_ja", "name_en"},
}
TABLES = set(_REQUIRED_COLUMNS)
ENTITY_TABLES = (
    "derived_actress",
    "derived_category",
    "derived_director",
    "derived_maker",
    "derived_label",
    "derived_series",
)
_COPY = re.compile(r"^COPY public\.(\w+) \(([^)]+)\) FROM stdin;$")
_ESCAPE = re.compile(r"\\([\\nrtbfv])")
_ESCAPES = {"\\": "\\", "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v"}
_CID_PARTS = re.compile(r"([0-9]+|h_[0-9]+)?([a-z]+)([0-9]{1,5})", re.ASCII)
_DVD_EXPRESSION = "UPPER(REPLACE(REPLACE(dvd_id, '-', ''), ' ', ''))"


def _build_cid_prefixes(db):
    """从转储实际 CID 构建系列前缀表；只接受无版本后缀的普通数字编号。"""
    db.execute(
        "CREATE TABLE video_cid_prefix (series TEXT NOT NULL, prefix TEXT NOT NULL, PRIMARY KEY (series, prefix))"
    )
    cursor = db.execute("SELECT content_id FROM derived_video WHERE content_id IS NOT NULL")
    while rows := cursor.fetchmany(1000):
        prefixes = set()
        for (cid,) in rows:
            match = _CID_PARTS.fullmatch(cid)
            if match and match[1]:
                prefixes.add((match[2], match[1]))
        db.executemany("INSERT OR IGNORE INTO video_cid_prefix VALUES (?, ?)", sorted(prefixes))


@dataclass(frozen=True)
class DumpObject:
    url: str
    dump_date: date
    etag: str
    size: int


def _date_from_url(url: str) -> date | None:
    match = re.search(r"(?:^|/)r18dotdev_dump_(\d{4}-\d{2}-\d{2})\.sql\.gz$", urlparse(url).path)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _latest_dump(session, options: dict) -> DumpObject:
    latest = None
    token = None
    seen_tokens = set()
    while True:
        params = {"list-type": "2", "prefix": _DUMP_PREFIX, "max-keys": "1000"}
        if token is not None:
            params["continuation-token"] = token
        with session.get(BUCKET_URL, params=params, timeout=(10, 60), **options) as response:
            response.raise_for_status()
            root = ET.fromstring(response.content)
        if root.tag != f"{{{_XML_NS['s']}}}ListBucketResult":
            raise ValueError("Wasabi 对象列表格式异常")
        for item in root.findall("s:Contents", _XML_NS):
            key = item.findtext("s:Key", default="", namespaces=_XML_NS)
            match = _DUMP_NAME.fullmatch(key)
            if match is None:
                continue
            try:
                dump_date = date.fromisoformat(match.group(1))
                size = int(item.findtext("s:Size", default="", namespaces=_XML_NS))
            except ValueError:
                continue
            etag = item.findtext("s:ETag", default="", namespaces=_XML_NS)
            if size <= 0 or not re.fullmatch(r'"[A-Za-z0-9-]+"', etag):
                continue
            candidate = DumpObject(BUCKET_URL + quote(key, safe="/"), dump_date, etag, size)
            if latest is None or candidate.dump_date > latest.dump_date:
                latest = candidate
        if root.findtext("s:IsTruncated", default="false", namespaces=_XML_NS) != "true":
            break
        token = root.findtext("s:NextContinuationToken", namespaces=_XML_NS)
        if not token or token in seen_tokens:
            raise ValueError("Wasabi 对象列表分页标记异常")
        seen_tokens.add(token)
    if latest is None:
        raise ValueError("Wasabi 对象列表中没有有效的 R18.dev 转储")
    return latest


def _local_version(path: Path) -> tuple[date | None, str | None, int | None, datetime | None]:
    with closing(_connect(path)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(dump_meta)")}
        fields = [field for field in ("source_url", "dump_date", "etag", "size", "imported_at") if field in columns]
        row = dict(zip(fields, db.execute(f"SELECT {', '.join(fields)} FROM dump_meta").fetchone(), strict=True))
    try:
        local_date = date.fromisoformat(row["dump_date"]) if row.get("dump_date") else _date_from_url(row["source_url"])
    except ValueError:
        local_date = None
    if "imported_at" in columns:
        try:
            imported_at = datetime.fromisoformat(row["imported_at"])
            if imported_at.tzinfo is None:
                imported_at = None
        except (TypeError, ValueError):
            imported_at = None
    else:
        # 旧库没有导入时间，以数据库文件时间作为升级时的近似值。
        imported_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return local_date, row.get("etag"), row.get("size"), imported_at


def _decode(value):
    if value == r"\N":
        return None
    return _ESCAPE.sub(lambda match: _ESCAPES[match.group(1)], value)


def _connect(path):
    return sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True)


def _check_columns(db):
    """新导入与缓存复用遵循同一套查询字段要求；旧库允许没有 CID 前缀表。"""
    for table, names in _REQUIRED_COLUMNS.items():
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if not names.issubset(present):
            raise ValueError(f"R18.dev 转储表 {table} 缺少所需字段: {', '.join(sorted(names - present))}")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_cid_prefix'").fetchone():
        db.execute("SELECT series, prefix FROM video_cid_prefix LIMIT 0")


def _valid(path):
    if not path.is_file():
        return False
    try:
        with closing(_connect(path)) as db:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                return False
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not TABLES.issubset(tables) or "dump_meta" not in tables:
                return False
            _check_columns(db)
            return (
                db.execute("SELECT 1 FROM derived_video LIMIT 1").fetchone() is not None
                and db.execute("SELECT source_url FROM dump_meta").fetchone() is not None
            )
    except (sqlite3.Error, OSError, ValueError) as error:
        logger.warning("R18.dev 数据库校验失败 %s: %s", path, error)
        return False


def _import_dump(stream, path, source: DumpObject):
    """只识别 pg_dump 的 COPY 数据块，不执行转储中的 SQL。"""
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute(
            "CREATE TABLE dump_meta (source_url TEXT NOT NULL, dump_date TEXT NOT NULL, "
            "etag TEXT NOT NULL, size INTEGER NOT NULL, imported_at TEXT NOT NULL)"
        )
        current = None
        columns = []
        pending = []
        insert_sql = ""
        seen = set()

        def flush():
            if pending:
                db.executemany(insert_sql, pending)
                pending.clear()

        for line in stream:
            line = line.rstrip("\r\n")
            if current is not None:
                if line == r"\.":
                    flush()
                    current = None
                    continue
                if not insert_sql:
                    continue
                values = line.split("\t")
                if len(values) != len(columns):
                    raise ValueError(f"R18.dev 转储表 {current} 列数不匹配")
                pending.append(tuple(_decode(value) for value in values))
                if len(pending) >= 1000:
                    flush()
                continue
            match = _COPY.match(line)
            if not match:
                continue
            current, names = match.groups()
            columns = [name.strip() for name in names.split(",")]
            insert_sql = ""
            if current in TABLES:
                if current in seen or not all(re.fullmatch(r"[a-z_]+", name) for name in columns):
                    raise ValueError(f"R18.dev 转储表 {current} 格式异常")
                seen.add(current)
                db.execute(f"CREATE TABLE {current} ({', '.join(name + ' TEXT' for name in columns)})")
                insert_sql = f"INSERT INTO {current} VALUES ({', '.join('?' for _ in columns)})"
        if current is not None or seen != TABLES:
            raise ValueError("R18.dev 转储不完整或表结构已变化")
        _check_columns(db)
        if db.execute("SELECT COUNT(*) FROM derived_video").fetchone()[0] == 0:
            raise ValueError("R18.dev 转储没有影片数据")
        db.execute("CREATE INDEX video_dvd ON derived_video (UPPER(REPLACE(REPLACE(dvd_id, '-', ''), ' ', '')))")
        db.execute("CREATE INDEX video_cid ON derived_video (content_id)")
        _build_cid_prefixes(db)
        for table in ("derived_video_actress", "derived_video_category", "derived_video_director"):
            db.execute(f"CREATE INDEX {table}_cid ON {table} (content_id)")
        # 关联名称及制作信息按实体 id 查询；这些表在转储中没有主键。
        for table in ENTITY_TABLES:
            db.execute(f"CREATE INDEX {table}_id ON {table} (id)")
        db.execute(
            "INSERT INTO dump_meta VALUES (?, ?, ?, ?, ?)",
            (source.url, source.dump_date.isoformat(), source.etag, source.size, datetime.now(UTC).isoformat()),
        )
        db.commit()
    finally:
        db.close()


def _ensure_entity_indexes(path):
    """为旧库补建实体索引和 CID 前缀表；失败时仍保留可用旧库。"""
    try:
        with sqlite3.connect(path) as db:
            present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            missing = [table for table in ENTITY_TABLES if f"{table}_id" not in present]
            prefixes_present = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_cid_prefix'").fetchone()
            if not missing and prefixes_present:
                return
            db.execute("BEGIN")
            for table in missing:
                db.execute(f"CREATE INDEX {table}_id ON {table} (id)")
            if not prefixes_present:
                _build_cid_prefixes(db)
        logger.debug("R18.dev 本地数据库查询索引已更新")
    except (OSError, sqlite3.Error) as error:
        logger.warning("R18.dev 本地数据库查询索引更新失败，继续使用原数据库: %s", error)


def _next_update(imported_at: datetime, interval: str) -> datetime:
    start = pendulum.instance(imported_at)
    if interval == "weekly":
        return start.add(weeks=1)
    return start.add(months={"monthly": 1, "quarterly": 3, "yearly": 12}[interval])


def prepare_database(path: Path, *, session=None, proxy=None, update_interval: str = "monthly") -> Path:
    """本地库未到更新周期时跳过远端检查；失败时使用有效旧库，无有效库则终止。"""
    path = Path(path)
    try:
        with cache_lock(path):
            return _prepare_database(path, session, proxy, update_interval)
    except CacheLockError as error:
        if _valid(path):
            logger.warning("R18.dev 数据库无法加锁，继续使用有效旧库: %s", error)
            return path
        raise RuntimeError(f"R18.dev 数据库不可用，无法开始整理: {error}") from error


def _cleanup_resource(label, action, *args, **kwargs):
    """清理故障逐项告警，保留已经完成的发布、旧库回退或原始异常。"""
    try:
        action(*args, **kwargs)
    except OSError as error:
        logger.warning("R18.dev 数据库清理失败（%s）: %s", label, error)


def _prepare_database(path, session, proxy, update_interval):
    usable = _valid(path)
    if not path.exists():
        logger.info("未找到 R18.dev 本地数据库，将首次下载: %s", path)
    elif not usable:
        logger.warning("R18.dev 本地数据库无效，将重新下载: %s", path)
    if usable:
        try:
            old_date, old_etag, old_size, imported_at = _local_version(path)
        except (OSError, sqlite3.Error, TypeError, ValueError) as error:
            logger.warning("R18.dev 本地数据库版本信息读取失败，将检查远端: %s", error)
            old_date, old_etag, old_size, imported_at = None, None, None, None
        _ensure_entity_indexes(path)
        now = datetime.now(UTC)
        if old_etag and old_size and imported_at is not None and imported_at <= now:
            due = _next_update(imported_at, update_interval)
            if now < due:
                logger.info("R18.dev 本地数据库未到更新周期，跳过远端检查，下次检查时间: %s", due.isoformat())
                return path
    client = session or requests.Session()
    options = {"proxies": {"http": str(proxy), "https": str(proxy)}} if proxy is not None else {}
    staging = None
    temporary = None
    archive = None
    download = None
    try:
        source = _latest_dump(client, options)
        if usable:
            if old_date and (
                old_date > source.dump_date
                or (old_date == source.dump_date and old_etag == source.etag and old_size == source.size)
            ):
                logger.debug("R18.dev 本地数据库已是最新版本: %s", old_date)
                return path
        # 保留默认库的续传文件名；同目录中其他库使用各自的分片。
        key = f"{source.url}\0{source.size}\0{source.etag}"
        if path.name != "r18dev.sqlite":
            key += f"\0{path.name}"
        identity = hashlib.sha256(key.encode()).hexdigest()[:24]
        download = DownloadSpec(source.url, source.size, path.parent / f".r18dev-{source.dump_date}-{identity}", source.etag)
        logger.info("正在下载并导入 R18.dev 数据库: %s", source.url)
        archive = download_file(download, client=client, options=options, label="下载 R18.dev 数据库", logger=logger)
        # SQLite 在独占目录中新建库，沿用首次建库时的默认权限及进程 umask。
        staging = Path(tempfile.mkdtemp(dir=path.parent, prefix=f".javsp-{path.name}-", suffix=".tmp"))
        temporary = staging / "database.sqlite.tmp"
        with gzip.open(archive, "rb") as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8") as stream:
                _import_dump(stream, temporary, source)
        if not _valid(temporary):
            raise ValueError("R18.dev 本地数据库校验失败")
        if os.name == "posix":
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISREG(mode):
                    temporary.chmod(mode & 0o777)
        temporary.replace(path)
        temporary = None
        _cleanup_resource("下载分片", clear_parts, download)
        logger.info("R18.dev 本地数据库已更新: %s", path)
        return path
    except (
        OSError,
        EOFError,
        zlib.error,
        UnicodeError,
        sqlite3.Error,
        ValueError,
        ET.ParseError,
        requests.RequestException,
        DownloadError,
    ) as error:
        if download is not None and (archive is not None or isinstance(error, DownloadError)):
            _cleanup_resource("下载分片", clear_parts, download)
        logger.warning("R18.dev 数据库更新失败: %s", error)
        if usable:
            return path
        raise RuntimeError("R18.dev 数据库不可用，无法开始整理") from error
    finally:
        if session is None:
            _cleanup_resource("请求会话", client.close)
        if archive is not None:
            _cleanup_resource(archive, archive.unlink, missing_ok=True)
        if temporary is not None:
            _cleanup_resource(temporary, temporary.unlink, missing_ok=True)
        if staging is not None:
            _cleanup_resource(staging, staging.rmdir)


def _url(value):
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return value
    value = value.lstrip("/")
    if not re.search(r"\.(?:jpe?g|png|webp)$", value, re.I):
        value += ".jpg"
    return "https://pics.dmm.co.jp/" + value


def _actress_url(value):
    if not value or value.lower() == "null":
        return None
    if value.startswith(("http://", "https://")) or "/" in value:
        return _url(value)
    return _url("mono/actjpgs/" + value)


def _gallery(first, last):
    if not first:
        return None
    if not last or first == last:
        return [_url(first)]
    start = re.match(r"^(.*-)(\d+)$", first)
    end = re.match(r"^(.*-)(\d+)$", last)
    if not start or not end or start.group(1) != end.group(1):
        return [_url(first)]
    low, high = int(start.group(2)), int(end.group(2))
    if high < low or high - low > 100:
        return [_url(first)]
    return [_url(f"{start.group(1)}{index}") for index in range(low, high + 1)]


def _name(db, table, relation, entity, content_id, fields):
    query = f"SELECT {fields} FROM {relation} AS r JOIN {table} AS e ON e.id = r.{entity}_id WHERE r.content_id = ?"
    if relation == "derived_video_actress":
        # 转储列按 TEXT 保存，按数字排位，缺失或非数字排在最后，同序按原始行顺序。
        query += (
            " ORDER BY CASE WHEN r.ordinality <> '' AND r.ordinality NOT GLOB '*[^0-9]*'"
            " THEN CAST(r.ordinality AS INTEGER) END NULLS LAST, r.rowid"
        )
    return db.execute(query, (content_id,)).fetchall()


def _lookup_dvd(db, dvdid):
    """精确 DVD 优先，同等级按 CID 升序取一条；CID 回退不得跨番号。"""
    candidates = dvd_id_candidates(dvdid)
    row = db.execute(
        f"SELECT * FROM derived_video WHERE {_DVD_EXPRESSION} = ? ORDER BY content_id, rowid LIMIT 1", (candidates[0],)
    ).fetchone()
    if row is not None:
        return row
    placeholders = ", ".join("?" for _ in candidates)
    if len(candidates) > 1:
        row = db.execute(
            f"SELECT * FROM derived_video WHERE {_DVD_EXPRESSION} IN ({placeholders}) "
            "ORDER BY content_id, rowid LIMIT 1", candidates
        ).fetchone()
        if row is not None:
            return row
    cids = cid_candidates(dvdid)
    if not cids:
        return None
    # 旧库在启动时补建；直接只读查询旧库时仍可使用原有无厂商前缀候选。
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_cid_prefix'").fetchone():
        series = re.match(r"[a-z]+", cids[0])[0]
        prefixes = tuple(row[0] for row in db.execute(
            "SELECT prefix FROM video_cid_prefix WHERE series = ? ORDER BY prefix", (series,)
        ))
        cids = cid_candidates(dvdid, prefixes=prefixes)
    # 候选合并查询，每个 CID 走既有索引；优先级显式携带，不依赖返回/插入顺序。
    values = ", ".join("(?, ?)" for _ in cids)
    parameters = tuple(value for priority, cid in enumerate(cids) for value in (cid, priority))
    return db.execute(
        f"WITH candidates(cid, priority) AS (VALUES {values}) "
        "SELECT v.* FROM candidates AS c JOIN derived_video AS v ON v.content_id = c.cid "
        f"WHERE (dvd_id IS NULL OR dvd_id = '' OR {_DVD_EXPRESSION} IN ({placeholders})) "
        "ORDER BY c.priority, v.content_id, v.rowid LIMIT 1",
        (*parameters, *candidates),
    ).fetchone()


def lookup(path: Path, movie):
    """精确 CID 或 DVD 优先；DVD 多条命中按 CID 升序选取一条。"""
    with closing(_connect(Path(path))) as db:
        db.row_factory = sqlite3.Row
        if movie.cid and (movie.data_src == "cid" or not movie.dvdid):
            row = db.execute(
                "SELECT * FROM derived_video WHERE content_id = ? ORDER BY rowid LIMIT 1", (movie.cid,)
            ).fetchone()
        elif movie.dvdid:
            row = _lookup_dvd(db, movie.dvdid)
        else:
            return None
        if row is None:
            return None
        cid = row["content_id"]
        actress_rows = _name(
            db, "derived_actress", "derived_video_actress", "actress", cid, "e.name_kanji, e.name_romaji, e.image_url"
        )
        category_rows = _name(db, "derived_category", "derived_video_category", "category", cid, "e.name_ja, e.name_en")
        director_rows = _name(db, "derived_director", "derived_video_director", "director", cid, "e.name_kanji, e.name_romaji")

        def entity(table, key):
            if not row[key]:
                return None
            item = db.execute(f"SELECT name_ja, name_en FROM {table} WHERE id = ?", (row[key],)).fetchone()
            return (item[0] or item[1]) if item else None

        actresses = [(item[0] or item[1]) for item in actress_rows if item[0] or item[1]]
        info = MovieInfo(movie)
        info.dvdid = row["dvd_id"] or info.dvdid
        info.cid = cid
        info.title = row["title_ja"] or row["title_en"]
        info.plot = row["comment_ja"] or row["comment_en"]
        info.cover = _url(row["jacket_thumb_url"] or row["jacket_full_url"])
        info.big_cover = _url(row["jacket_full_url"])
        info.genre = [(item[0] or item[1]) for item in category_rows if item[0] or item[1]] or None
        info.actress = actresses or None
        pictures = {}
        for item in actress_rows:
            name, url = item[0] or item[1], _actress_url(item[2])
            if name and url:
                pictures[name] = url
        info.actress_pics = pictures or None
        info.director = next((item[0] or item[1] for item in director_rows if item[0] or item[1]), None)
        info.duration = str(row["runtime_mins"]) if row["runtime_mins"] else None
        info.publish_date = row["release_date"]
        info.preview_video = row["sample_url"]
        info.preview_pics = _gallery(row["gallery_full_first"], row["gallery_full_last"])
        info.producer = entity("derived_maker", "maker_id")
        info.publisher = entity("derived_label", "label_id")
        info.serial = entity("derived_series", "series_id")
        return info
